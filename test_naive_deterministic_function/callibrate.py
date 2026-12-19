#!/usr/bin/env python3
"""Turn logged predictions into measured accuracy, then fit the model constants.

  python live_score.py 12002 12919 BPL --leg1-date D --leg2-date D --log log.jsonl   (run this every few min)
  python calibrate.py label log.jsonl     # after the trains have run: fills in made=true/false (needs API key)
  python calibrate.py report log.jsonl    # Brier score, log-loss, reliability table
  python calibrate.py fit log.jsonl params.json   # then: live_score.py ... --params params.json
"""
import itertools, json, math, sys
from datetime import timedelta
import decision_engine as de
import live_score as ls


def load(path):
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]


def label(path):
    recs, key, cache = load(path), ls.load_key(), {}
    def stop(train, date, st, kind):
        k = (train, date)
        if k not in cache:
            cache[k] = ls.rr(f"/trains/{train}/live", key, date=date, haltsOnly=True)
        s = ls.find_stop(cache[k], st)
        a = (s or {}).get(f"actual{kind}")
        return de.parse_ts(a) if a and (s.get("provenance") == "observed" or ls.status_of(s) == "departed") else None
    n = 0
    for r in recs:
        if r.get("made") is not None:
            continue
        try:
            i = r.get("inputs") or r.get("engine_inputs") or {}
            trip = i.get("trip") or {}
            arr_st = r.get("arr_station") or trip.get("arr_station") or r["station"]
            dep_st = r.get("dep_station") or trip.get("dep_station") or r["station"]
            a = stop(r["leg1"], r["pin"]["leg1_date"], arr_st, "Arrival")
            d = stop(r["leg2"], r["pin"]["leg2_date"], dep_st, "Departure")
        except ls.ApiError:
            continue
        if a and d:
            req_min = r.get("walk_min") or trip.get("platform_transfer_min", 10.0)
            r["made"] = de.minutes_between(a, d) >= req_min
            n += 1
    open(path, "w", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in recs))
    print(f"labelled {n} records")


def predict(r, params=None):
    i = r.get("inputs") or r["engine_inputs"]
    return de.evaluate(i["trip"], i["leg1"], i["leg2"], i["weather"], de.parse_ts(i["now"]),
                       params=params)["catch_probability"]


def losses(recs, params=None):
    ps = [(min(max(predict(r, params), 1e-3), 1 - 1e-3), 1.0 if r["made"] else 0.0) for r in recs]
    brier = sum((p - y) ** 2 for p, y in ps) / len(ps)
    ll = -sum(y * math.log(p) + (1 - y) * math.log(1 - p) for p, y in ps) / len(ps)
    return brier, ll, ps


def report(path):
    recs = [r for r in load(path) if r.get("made") is not None]
    if len(recs) < 20:
        sys.exit(f"only {len(recs)} labelled records; collect more before trusting any number")
    b, ll, ps = losses(recs)
    print(f"n={len(recs)}  Brier={b:.4f} (always-0.5 = 0.25)  log-loss={ll:.4f}  made-rate={sum(y for _, y in ps) / len(ps):.2f}")
    print("predicted   n   actually made")
    for lo in (0.0, 0.2, 0.4, 0.6, 0.8, 0.9):
        hi = {0.0: .2, .2: .4, .4: .6, .6: .8, .8: .9, .9: 1.01}[lo]
        row = [y for p, y in ps if lo <= p < hi]
        if row:
            print(f"{lo:.1f}-{min(hi, 1):.1f}  {len(row):>4}   {sum(row) / len(row):.2f}")


def fit(path, out):
    recs = [r for r in load(path) if r.get("made") is not None]
    if len(recs) < 50:
        sys.exit(f"{len(recs)} labelled records is too few to fit (need ~50+, ideally hundreds)")
    best = None
    for sc, bias, tp, fi in itertools.product((0.6, 0.8, 1.0, 1.25, 1.5, 2.0), (-5, 0, 5, 10),
                                               (0.02, 0.04, 0.08), (0.0, 0.3, 0.6)):
        params = {"sigma_scale": sc, "bias_min": bias, "tail_prob": tp, "fusion_infl": fi}
        ll = losses(recs, params)[1]
        if best is None or ll < best[0]:
            best = (ll, params)
    json.dump(best[1], open(out, "w"), indent=2)
    print("best", best[1], f"log-loss {best[0]:.4f} (default {losses(recs)[1]:.4f})")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"label": lambda: label(sys.argv[2]), "report": lambda: report(sys.argv[2]),
     "fit": lambda: fit(sys.argv[2], sys.argv[3])}.get(cmd, lambda: sys.exit(__doc__))()