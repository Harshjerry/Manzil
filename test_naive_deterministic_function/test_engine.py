"""Run: python -m pytest -q test_engine.py   (or: python test_engine.py)"""
from datetime import datetime, timedelta, timezone
import decision_engine as de
import live_score as ls

IST = ls.IST
NOW = datetime(2026, 12, 18, 10, 0, tzinfo=IST)
T = lambda h, m=0, day=18: datetime(2026, 12, day, h, m, tzinfo=IST).isoformat()


def trip(gap=60, walk=10, sd=3):
    a = NOW + timedelta(minutes=60)
    return {"leg1_train": "A", "leg2_train": "B", "transfer_station": "BPL",
            "leg1_sched_arrival": de.iso(a), "leg2_departure": de.iso(a + timedelta(minutes=gap)),
            "platform_transfer_min": walk, "platform_variance_min": sd}


def L1(delay, src="live", age=30, **k):
    return {"source": src, "delay_min": delay, "last_seen_at": de.iso(NOW - timedelta(seconds=age)), **k}


def run(delay, gap=60, vis=None, leg2=None, **k):
    w = {"visibility_m": vis} if vis is not None else {}
    return de.evaluate(trip(gap), L1(delay, **k), leg2 or {"source": "none", "delay_min": 0}, w, NOW)


def test_probability_monotone_in_delay():
    ps = [run(d)["catch_probability"] for d in (0, 15, 30, 45, 60, 90)]
    assert ps == sorted(ps, reverse=True) and ps[0] > 0.9 and ps[-1] < 0.3, ps


def test_more_slack_is_safer():
    assert run(20, gap=90)["catch_probability"] > run(20, gap=40)["catch_probability"]


def test_fog_hurts_and_is_smooth():
    clear, fog = run(30, vis=3000), run(30, vis=150)
    assert fog["catch_probability"] < clear["catch_probability"] - 0.2
    a, b = run(30, vis=999)["catch_probability"], run(30, vis=1001)["catch_probability"]
    assert abs(a - b) < 0.01                         # no cliff at 1000 m


def test_stale_feed_widens_and_flags():
    fresh, old = run(10, age=30), run(10, age=1200)
    assert old["catch_probability"] <= fresh["catch_probability"]
    assert old["state"] in (de.STALE, de.AT_RISK, de.MISSED)


def test_observed_arrival_is_exact_and_ignores_fog_and_age():
    early = run(20, src="observed", age=5000, vis=100)       # arrived 20 min late, 60 min gap
    assert early["catch_probability"] > 0.99 and early["state"] == de.SAFE
    late = run(55, src="observed", age=5000, vis=100)        # arrived 55 late: 5 min left < 10 walk
    assert late["catch_probability"] < 0.1


def test_leg2_departed_without_leg1_is_missed():
    r = run(30, leg2={"departed": True, "delay_min": 0.0})
    assert r["state"] == de.MISSED and r["catch_probability"] == 0


def test_leg2_late_helps_but_does_not_certify():
    base = run(50)["catch_probability"]
    late2 = run(50, leg2={"source": "live", "delay_min": 30, "last_seen_at": de.iso(NOW)})["catch_probability"]
    assert base < late2 < 1


def test_overdue_leg1_uses_truncation():
    # scheduled 60 min from now is not overdue; make it overdue: sched arrival 30 min ago, still not seen
    t = trip(60)
    a = NOW - timedelta(minutes=30)
    t["leg1_sched_arrival"], t["leg2_departure"] = de.iso(a), de.iso(a + timedelta(minutes=60))
    r = de.evaluate(t, L1(25), {"source": "none", "delay_min": 0}, {}, NOW)
    assert 0 < r["catch_probability"] < 1 and r["model_a"]["floor"] == 30.0


def test_history_prior_is_capped_below_safe():
    r = de.evaluate(trip(), {"source": "none", "delay_min": 0, "last_seen_at": None},
                    {"source": "none", "delay_min": 0}, {}, NOW)
    assert r["state"] != de.SAFE


def test_trend_matters():
    worse = run(20, trend_min_per_hr=15)["catch_probability"]
    better = run(20, trend_min_per_hr=-10)["catch_probability"]
    assert better > worse


def test_empirical_fit_pulls_estimate():
    emp = {"mu": 55, "se": 6, "sl": 10, "n": 20}
    assert run(10, emp=emp)["catch_probability"] < run(10)["catch_probability"]


def test_history_no_double_count():
    # history-only train: avg 30 -> expected arrival delay close to 30, not reduced by any 'recovery'
    r = de.evaluate(trip(), {"source": "history", "delay_min": 30, "last_seen_at": None,
                             "hist": {"meet": 30.0}}, {"source": "none", "delay_min": 0}, {}, NOW)
    assert 28 <= r["components"]["expected_arrival_delay_min"] <= 45


# ---------------- gate
def test_gate_margin_zero_is_not_falsy():
    st = {"last_alert_state": de.AT_RISK, "last_alert_at": de.iso(NOW - timedelta(hours=1)),
          "last_alert_margin": 0.0, "alert_active": True, "pending_state": de.AT_RISK, "pending_count": 5,
          "bad_streak": 5}
    ok, why, _ = de.gate(de.AT_RISK, -12.0, 30, st, NOW)
    assert ok and why == "margin_dropped"


def test_gate_flapping_still_alerts_and_recovers():
    st, fired = None, []
    for i, s in enumerate([de.STALE, de.AT_RISK, de.STALE, de.AT_RISK, de.SAFE, de.WATCH, de.SAFE, de.SAFE]):
        ok, why, st = de.gate(s, 5.0, 120, st, NOW + timedelta(minutes=20 * i))
        fired.append((s, why) if ok else None)
    assert any(f and f[1] == "escalation" for f in fired) and any(f and f[1] == "recovered" for f in fired)


# ---------------- live_score with a fake RailRadar
def stop(code, sched_arr=None, sched_dep=None, status="upcoming", **k):
    s = {"stationCode": code, "isHalt": True, "status": status, **k}
    if sched_arr: s["scheduledArrival"] = sched_arr
    if sched_dep: s["scheduledDeparture"] = sched_dep
    return s


def fake_world(delay1=20, leg2_status="upcoming", leg2_delay=None, exc2=None, leg1_status="upcoming"):
    arr = T(11, 0)
    l1 = {"trainNumber": "12002", "trainName": "Shatabdi", "train": {"runDays": ["fri", "sat"],
          "source": {"code": "NDLS"}}, "startDate": "2026-12-18", "isLive": True,
          "lastUpdatedAt": NOW.isoformat(), "delayMinutes": delay1, "exceptions": [], "status": "running",
          "route": [stop("NDLS", sched_dep=T(6), status="departed", actualDeparture=T(6, 5), delayDeparture=5,
                         provenance="observed"),
                    stop("JHS", T(8, 30), T(8, 35), "departed", actualDeparture=T(8, 47), delayDeparture=12,
                         actualArrival=T(8, 42), delayArrival=12, provenance="observed"),
                    stop("GWL", T(9, 20), T(9, 22), "departed", actualDeparture=T(9, 40), delayDeparture=18,
                         actualArrival=T(9, 38), delayArrival=18, provenance="observed"),
                    stop("BPL", arr, T(11, 5), leg1_status, platform="1", lat=23.26, lng=77.41)]}
    if leg1_status == "arrived":
        l1["route"][-1].update(actualArrival=T(11, 20), delayArrival=20, provenance="observed")
    l2 = {"trainNumber": "12919", "trainName": "Malwa", "startDate": "2026-12-18", "isLive": True,
          "lastUpdatedAt": NOW.isoformat(), "delayMinutes": leg2_delay or 0, "exceptions": exc2 or [],
          "status": "running",
          "train": {"destination": {"code": "PUNE"}, "runDays": ["fri", "sun"]},
          "route": [stop("BPL", T(11, 55), T(12, 0), leg2_status, platform="1", departureDay=1,
                         delayDeparture=leg2_delay, actualDeparture=T(12, 0) if leg2_status == "departed" else None)]}
    delay = {"summary": {"punctualityPercentage": 30.0},
             "route": [{"stationCode": "GWL", "arrivalDelayMinutes": 15, "departureDelayMinutes": 16},
                       {"stationCode": "BPL", "arrivalDelayMinutes": 22, "departureDelayMinutes": 22}]}
    return l1, l2, delay


OVERLAY = {"delays": [], "reliability": [], "exceptions": []}
BOARD = {"trains": []}
SEEN = {"live_params": [], "between_live": []}


def patch(world, past=None, overlay=None, board=None, between=None):
    l1, l2, delay = world
    OVERLAY.clear(); OVERLAY.update(overlay or {"delays": [], "reliability": [], "exceptions": []})
    BOARD.clear(); BOARD.update(board or {"trains": []})
    SEEN["live_params"].clear()

    def fake_rr(path, key, **p):
        if path.startswith("/stations/") and path.endswith("/live"):
            if not BOARD["trains"]:
                raise ls.ApiError("HTTP 404 NOT_FOUND")
            return BOARD
        if path.endswith("/live"):
            SEEN["live_params"].append(p.get("authoritative"))
            tr = path.split("/")[2]
            if p.get("date") and p["date"] != "2026-12-18":
                if past is not None:
                    try:
                        return past(p["date"], tr)
                    except TypeError:
                        if tr == "12002":
                            return past(p["date"])
                raise ls.ApiError("HTTP 422 TRAIN_NOT_RUNNING")
            return l1 if tr == "12002" else l2
        if path.endswith("/delay"):
            return delay
        if "/between/" in path:
            if between is not None:
                return between
            return {"trains": [{"train": {"number": "12155", "name": "Bpl Exp"},
                                "from": {"departure": "12:30"}, "to": {"arrival": "17:00"}},
                               {"train": {"number": "12919", "name": "Malwa"}, "from": {"departure": "12:00"}}]}
        raise ls.ApiError("unexpected " + path)
    def fake_post(path, key, body):
        assert path == "/journeys/overlay" and body["pairs"], body
        if overlay is None:
            raise ls.ApiError("HTTP 404")
        return OVERLAY
    ls.rr = fake_rr
    ls.rr_post = fake_post
    ls.fetch_visibility = lambda *a, **k: {"visibility_m": 800.0, "approach_min_visibility_m": 600.0, "weather_code": 45}


def score(world, **k):
    patch(world, k.pop("past", None), k.pop("overlay", None), k.pop("board", None), k.pop("between", None))
    return ls.live_connection_score("12002", "12919", "BPL", api_key="x", now=NOW, **k)


def test_live_pipeline_reports_real_numbers():
    r = score(fake_world())
    assert 0 <= r["score"] <= 99 and r["leg1"]["trend_min_per_hr"] is not None
    assert r["pin"] == {"leg1_date": "2026-12-18", "leg2_date": "2026-12-18"}
    assert r["breakdown"]["fog_penalty_min"] > 0


def test_leg2_cancelled_is_missed_with_backups():
    r = score(fake_world(exc2=[{"type": "CANCELLED", "message": "cancelled"}]))
    assert r["verdict"] == de.MISSED and r["score"] == 0 and r["fallbacks"]


def test_pinned_leg1_that_already_arrived_is_not_missed():
    r = score(fake_world(leg1_status="arrived"), leg1_date="2026-12-18", leg2_date="2026-12-18")
    assert r["leg1"]["delay_source"] == "observed" and r["verdict"] != de.MISSED


def test_booked_leg2_already_gone_is_missed_not_swapped():
    r = score(fake_world(leg2_status="departed", delay1=40))
    assert r["verdict"] == de.MISSED and r["leg2"]["departed"] is True


def test_exception_on_leg1_lowers_verdict():
    w = fake_world(delay1=0)
    w[0]["exceptions"] = [{"type": "RESCHEDULED", "message": "x"}]
    r = score(w)
    assert r["verdict"] in (de.WATCH, de.AT_RISK, de.STALE, de.MISSED) and r["confidence"] <= 0.5


def test_pipeline_track_record():
    def past(date, tr):
        i = int(date[-2:]); d = (i * 7) % 30
        if tr == "12002":
            return {"route": [stop("GWL", T(9, 20), T(9, 22), "departed", delayDeparture=d, delayArrival=d),
                              stop("BPL", T(11), T(11, 5), "departed", delayArrival=d + 8, delayDeparture=d + 8)]}
        return {"route": [stop("BPL", T(11, 55), T(12), "departed", delayArrival=0, delayDeparture=0)]}
    r = score(fake_world(), past=past, sample_days=14)
    assert r["base_rate"] and r["base_rate"]["n"] >= 10 and "track record" in ls.pretty(r, "12002", "12919", "BPL")


def test_past_runs_are_used():
    def past(date):
        i = int(date[-2:])
        d = (i * 7) % 30
        return {"route": [stop("GWL", T(9, 20), T(9, 22), "departed", delayDeparture=d, delayArrival=d,
                               actualDeparture=T(9, 22), actualArrival=T(9, 20), provenance="observed"),
                          stop("BPL", T(11), T(11, 5), "departed", delayArrival=d + 8, delayDeparture=d + 8,
                               actualArrival=T(11), actualDeparture=T(11, 5), provenance="observed")]}
    # fix actual stamps so observed_delay uses delay fields
    def past2(date):
        p = past(date)
        for s in p["route"]:
            s.pop("actualDeparture"); s.pop("actualArrival")
        return p
    r = score(fake_world(), past=past2, sample_days=14)
    assert r["history"]["fitted_from_runs"] >= 8, r["history"]


def test_unrealistic_pair_is_rejected():
    patch(fake_world())
    try:
        ls.live_connection_score("12002", "12919", "BPL", api_key="x", now=NOW, max_gap_hr=0.5)
        assert False, "should have raised"
    except ls.ApiError as e:
        assert "not a real connection" in str(e)


def test_history_only_never_safe():
    r = de.evaluate(trip(gap=300), {"source": "history", "delay_min": 5, "last_seen_at": None,
                    "hist": {"meet": 5.0}}, {"source": "none", "delay_min": 0}, {}, NOW)
    assert r["catch_probability"] > 0.9 and r["state"] == de.WATCH


def expect_error(fragment, **kw):
    patch(fake_world())
    try:
        ls.live_connection_score("12002", "12919", "BPL", api_key="x", now=NOW, **kw)
        assert False, "should have raised"
    except ls.ApiError as e:
        assert fragment in str(e), str(e)


def test_pair_wrong_origin_rejected():
    expect_error("does not halt at XYZ before BPL", origin="XYZ")


def test_pair_wrong_dest_rejected_but_lenient_warns():
    expect_error("does not halt at ABC after BPL", dest="ABC")
    r = score(fake_world(), dest="ABC", strict=False)
    assert any("ABC" in w for w in r["warnings"])


def test_run_day_mismatch_rejected():
    w = fake_world(); w[1]["train"]["runDays"] = ["mon"]
    patch(w)
    try:
        ls.live_connection_score("12002", "12919", "BPL", api_key="x", now=NOW)
        assert False
    except ls.ApiError as e:
        assert "runs only on mon" in str(e)


def test_labels_distinguish_live_from_typical():
    r = score(fake_world())
    assert r["leg1"]["live_delay_min"] == 20 and r["pair_check"]["leg1_runs_on"] == ["fri", "sat"]
    w = fake_world(); w[0]["isLive"] = False
    r = score(w)
    assert r["leg1"]["live_delay_min"] is None and r["leg1"]["typical_delay_min"] == 22.0
    assert any("NO live delay" in n for n in r["notes"])
    assert "NO LIVE DELAY" in ls.pretty(r, "12002", "12919", "BPL")


# ---------------- new evidence sources
def ov_rows(arr=22.0, dep=0.0, n=28, ontime=10, mx=70):
    return {"delays": [{"train": "12002", "station": "BPL", "dayOfWeek": 5, "arrivalDelayMinutes": arr,
                        "departureDelayMinutes": dep, "samples": n, "maxDelayMinutes": mx, "ontimeCount": ontime},
                       {"train": "12002", "station": "GWL", "dayOfWeek": 5, "arrivalDelayMinutes": 14,
                        "departureDelayMinutes": 15, "samples": n, "maxDelayMinutes": 50, "ontimeCount": 12},
                       {"train": "12919", "station": "BPL", "dayOfWeek": 5, "arrivalDelayMinutes": 5,
                        "departureDelayMinutes": 12, "samples": n, "maxDelayMinutes": 40, "ontimeCount": 15}],
            "reliability": [{"train": "12002", "cancelRate": 0.03, "divertRate": 0.0, "samples": 90},
                            {"train": "12919", "cancelRate": 0.02, "divertRate": 0.0, "samples": 90}],
            "exceptions": []}


def test_overlay_is_used_and_counts_calls():
    r = score(fake_world(), overlay=ov_rows())
    assert r["history"]["src"] == "overlay" and r["history"]["n"] == 28 and 0 < r["history"]["ontime_rate"] < 1
    assert r["leg2"]["typical_delay_min"] == 12.0
    assert "history" in r["evidence"] and "live delay" in r["evidence"]
    assert abs(sum(r["evidence"].values()) - 1) < 0.03


def test_overlay_missing_falls_back_to_delay_endpoint():
    r = score(fake_world())
    assert r["history"]["src"] == "delay-avg" and r["history"]["meet"] == 22.0


def test_disruption_risk_only_for_runs_not_started():
    w = fake_world(); w[0]["isLive"] = False; w[1]["isLive"] = False
    r = score(w, overlay=ov_rows())
    assert 0.04 < r["engine_inputs"]["trip"]["disrupt_prob"] < 0.06          # 1-(0.97*0.98)
    live = score(fake_world(), overlay=ov_rows())
    assert live["engine_inputs"]["trip"]["disrupt_prob"] == 0.0


def test_overlay_exception_cancels():
    ov = ov_rows(); ov["exceptions"] = [{"train": "12919", "type": "CANCELLED", "message": "x"}]
    r = score(fake_world(), overlay=ov)
    assert r["verdict"] == de.MISSED


def test_reliability_is_shrunk_for_small_samples():
    ov = {"reliability": [{"train": "A", "cancelRate": 0, "divertRate": 1 / 9, "samples": 9},
                          {"train": "B", "cancelRate": 0, "divertRate": 1 / 9, "samples": 900}]}
    small, big = ls.reliability_of(ov, "A"), ls.reliability_of(ov, "B")
    assert 0.015 < small < 0.03 and big > small      # 9 samples ~2% not 11%; 900 samples trusts the rate
    assert ls.reliability_of(ov, "missing") == 0.0


def test_pick_row_weekday_and_weighted_fallback():
    ov = {"delays": [{"train": "1", "station": "X", "dayOfWeek": d, "arrivalDelayMinutes": d * 10,
                      "samples": 10} for d in (1, 2, 3)]}
    assert ls.pick_row(ov, "1", "X", 2)["arrivalDelayMinutes"] == 20            # ISO weekday match
    ov["delays"].append({"train": "1", "station": "X", "dayOfWeek": 0, "arrivalDelayMinutes": 0, "samples": 10})
    assert abs(ls.pick_row(ov, "1", "X", 2)["arrivalDelayMinutes"] - 15) < 1e-9  # ambiguous encoding -> weighted mean


def test_fusion_math():
    mu, se, sl, share = de.fuse([("a", 20, 5, 1.5), ("b", 30, 10, 1.5)])
    assert 20 < mu < 24 and abs(share["a"] + share["b"] - 1) < 0.02 and share["a"] > share["b"]
    sig = (se + sl) / 2
    assert 3.5 < sig < 6.5          # tighter than either alone but inflated for correlated errors


def test_history_widens_when_few_samples():
    few = de.delay_model("arrival", {"source": "history"}, {"meet": 20.0, "n": 2}, NOW, NOW + timedelta(hours=3))
    many = de.delay_model("arrival", {"source": "history"}, {"meet": 20.0, "n": 60}, NOW, NOW + timedelta(hours=3))
    assert few["sl"] > many["sl"]










def test_pair_base_rate_math():
    r1 = [{"BPL": (a, a), "__k__": k} for k, a in enumerate([0, 5, 10, 60, 70, 3], 1)]
    r2 = [{"BPL": (0, d), "__k__": k} for k, d in enumerate([0, 0, 0, 0, 0, 0], 1)]
    out = ls.pair_base_rate(r1, r2, "BPL", gap_min=40, walk=10)       # made when arrival delay <= 30
    assert out["n"] == 6 and out["made"] == 4 and out["p"] == round(5 / 8, 3)


def test_base_rate_pulls_history_only_estimate():
    t = trip(gap=200)
    t["base_rate"] = {"p": 0.2, "n": 30}
    hist = {"source": "history", "delay_min": 5, "last_seen_at": None, "hist": {"meet": 5.0}}
    with_b = de.evaluate(t, hist, {"source": "none", "delay_min": 0}, {}, NOW)["catch_probability"]
    t.pop("base_rate")
    without = de.evaluate(t, hist, {"source": "none", "delay_min": 0}, {}, NOW)["catch_probability"]
    assert with_b < without - 0.3
    live = de.evaluate({**t, "base_rate": {"p": 0.2, "n": 30}}, L1(5), {"source": "none", "delay_min": 0}, {}, NOW)
    assert live["catch_probability"] > 0.9          # live evidence is not dragged by the track record


def test_authoritative_flag_is_sent_when_close():
    score(fake_world(), prev_minutes_to_junction=60)
    assert True in SEEN["live_params"]
    score(fake_world(), prev_minutes_to_junction=600)
    assert True not in SEEN["live_params"]


def test_backups_use_live_delay_and_skip_departed():
    between = {"trains": [
        {"train": {"number": "A1", "name": "Alpha"}, "from": {"departure": "12:30"}, "to": {"arrival": "16:00"},
         "live": {"type": "upcoming", "delayMinutes": 45}},
        {"train": {"number": "B2", "name": "Beta"}, "from": {"departure": "12:40"}, "to": {"arrival": "17:00"},
         "live": {"type": "departed", "delayMinutes": 0}},
        {"train": {"number": "C3", "name": "Gamma"}, "from": {"departure": "12:50"}, "to": {"arrival": "17:30"}}]}
    r = score(fake_world(delay1=70), between=between)
    nos = [f["train_no"] for f in r["fallbacks"]]
    assert "B2" not in nos and "A1" in nos
    a1 = next(f for f in r["fallbacks"] if f["train_no"] == "A1")
    assert a1["live_delay_min"] == 45


# ---------------- cross-station transfers (GWL -> NZM -> NDLS -> JAT)
def test_connecting_train_margin_not_double_subtracted():
    t = trip(gap=120)
    t["arr_station"], t["dep_station"] = "NZM", "NDLS"
    t["transfer_options"] = [{
        "mode": "connecting_train", "source": "railradar", "walk_arr_min": 8.0, "walk_dep_min": 10.0,
        "trains": [{
            "train_no": "64091", "name": "EMU", "departure": T(11, 45), "arrival": T(12, 10),
            "gap_1c": 45.0, "gap_c2": 50.0, "ride_min": 25.0, "delay_min": 0.0, "delay_is_live": True,
            "se_dep": 0.0, "sl_dep": 0.0, "run_se": 1.0, "run_sl": 2.0,
        }],
    }]
    r = de.evaluate(t, L1(20, src="observed"), {"source": "none", "delay_min": 0}, {}, NOW)
    # sched arr 11:00, leg1 arr 11:20 (e_arr=20), train dep 11:45 (gap_1c=45), arr 12:10 (+10 walk=12:20), leg2 dep 13:00 -> margin 40
    assert abs(r["margin_min"] - 40.0) < 0.5, r["margin_min"]
    assert abs(r["walk_min"] - 60.0) < 0.5, r["walk_min"]


def test_mode_tiebreak_prefers_faster_when_both_very_safe():
    A = de.delay_model("arrival", L1(0, src="observed"), {}, NOW, NOW + timedelta(minutes=60))
    B = {"exact": 0.0}
    opts = [
        {"mode": "connecting_train", "source": "railradar", "walk_arr_min": 8.0, "walk_dep_min": 10.0,
         "trains": [{"train_no": "111", "name": "SlowShuttle", "gap_1c": 60.0, "gap_c2": 100.0,
                     "ride_min": 25.0, "delay_min": 0.0, "se_dep": 0.0, "sl_dep": 0.0, "run_se": 1.0, "run_sl": 2.0}]},
        {"mode": "cab", "source": "live_traffic", "drive_min": 18.0, "exit_min": 6.0, "pickup_wait_min": 5.0, "entry_min": 6.0},
    ]
    chosen, _, fb = de.evaluate_transfer_options(A, B, 180.0, opts)
    assert chosen["mode"] == "cab" and fb["mode"] == "connecting_train"


def test_cross_station_nzm_ndls_vande_bharat_flow():
    l1 = {
        "trainNumber": "20171", "trainName": "RKMP NZM Vande Bharat",
        "train": {"runDays": ["fri", "sat"], "source": {"code": "RKMP"}},
        "startDate": "2026-12-18", "isLive": True, "lastUpdatedAt": NOW.isoformat(),
        "delayMinutes": 15, "exceptions": [], "status": "running",
        "route": [
            stop("GWL", T(9, 10), T(9, 12), "departed", actualDeparture=T(9, 25), delayDeparture=15,
                 actualArrival=T(9, 23), delayArrival=13, provenance="observed"),
            stop("NZM", T(11, 30), None, "upcoming", platform="4", lat=28.5889, lng=77.2535),
        ],
    }
    l2 = {
        "trainNumber": "22439", "trainName": "NDLS SVDK Vande Bharat",
        "train": {"runDays": ["fri", "sat"], "destination": {"code": "SVDK"}},
        "startDate": "2026-12-18", "isLive": True, "lastUpdatedAt": NOW.isoformat(),
        "delayMinutes": 0, "exceptions": [], "status": "running",
        "route": [
            stop("NDLS", None, T(13, 0), "upcoming", platform="16", departureDay=1, lat=28.6428, lng=77.2191),
            stop("JAT", T(19, 30), None, "upcoming"),
        ],
    }
    delay_doc = {"summary": {"punctualityPercentage": 70.0},
                 "route": [{"stationCode": "NZM", "arrivalDelayMinutes": 10},
                           {"stationCode": "NDLS", "departureDelayMinutes": 5}]}
    between_nzm_ndls = {"trains": [
        {"train": {"number": "64091", "name": "NZM-NDLS EMU"}, "from": {"departure": "12:05"}, "to": {"arrival": "12:25"},
         "live": {"type": "upcoming", "delayMinutes": 0}},
    ]}
    between_ndls_jat = {"trains": [
        {"train": {"number": "12425", "name": "Jammu Rajdhani"}, "from": {"departure": "20:40"}, "to": {"arrival": "05:00"}},
    ]}
    seen_google = []
    orig_http = ls.http_json

    def fake_rr(path, key, **p):
        if path == "/trains/20171/live":
            return l1
        if path == "/trains/22439/live":
            return l2
        if path.endswith("/delay"):
            return delay_doc
        if "/between/NZM/NDLS" in path:
            return between_nzm_ndls
        if "/between/NDLS/JAT" in path:
            return between_ndls_jat
        raise ls.ApiError("unexpected " + path)

    def fake_http(url, headers=None, timeout=8.0, retries=2, body=None):
        seen_google.append(body)
        if body["travelMode"] == "DRIVE":
            return {"routes": [{"duration": "1320s", "staticDuration": "960s", "distanceMeters": 8400}]}
        return {"routes": [{"duration": "1800s", "distanceMeters": 9200, "legs": [{"steps": [
            {"travelMode": "WALK", "staticDuration": "240s"},
            {"travelMode": "TRANSIT", "staticDuration": "780s",
             "transitDetails": {"transitLine": {"nameShort": "Pink Line", "vehicle": {"type": "SUBWAY"}}}},
            {"travelMode": "TRANSIT", "staticDuration": "420s",
             "transitDetails": {"transitLine": {"nameShort": "Yellow Line", "vehicle": {"type": "SUBWAY"}}}},
            {"travelMode": "WALK", "staticDuration": "180s"},
        ]}]}]}

    try:
        ls.rr = fake_rr
        ls.rr_post = lambda *a, **k: {"delays": [], "reliability": [], "exceptions": []}
        ls.fetch_visibility = lambda *a, **k: {"visibility_m": 2500.0, "approach_min_visibility_m": 2500.0}
        ls.http_json = fake_http
        r = ls.live_connection_score("20171", "22439", "NZM:NDLS", origin="GWL", dest="JAT",
                                     api_key="x", maps_key="gm", geoapify_key="", now=NOW)
    finally:
        ls.http_json = orig_http

    assert not r["same_station"] and 5.0 < r["inter_station_km"] < 10.0
    modes = {o["mode"]: o for o in r["transfer"]["options"]}
    assert set(modes) == {"cab", "metro", "connecting_train"}
    assert modes["cab"]["source"] == "live_traffic" and modes["cab"]["drive_min"] == 22.0
    assert modes["metro"]["source"] == "live_transit" and modes["metro"]["ride_min"] == 20.0
    # Verify metro did NOT double-count 30m total + 20m ride
    assert modes["metro"]["expected_transfer_min"] < 46.0
    assert modes["connecting_train"]["available"] is True and modes["connecting_train"]["train_no"] == "64091"
    # Verify Google Routes received delayed leg1 ETA (~11:45 IST = 06:15 UTC), not scheduled 11:30
    assert any("06:15:00Z" in (b.get("departureTime") or "") for b in seen_google)
    txt = ls.pretty(r, "20171", "22439", "NZM:NDLS")
    assert "NZM -> NDLS" in txt and "cab" in txt and "metro" in txt and "connecting_train" in txt


def test_geoapify_cab_and_metro_flow():
    l1 = {
        "trainNumber": "20171", "trainName": "Vande Bharat",
        "train": {"runDays": ["fri"], "source": {"code": "RKMP"}},
        "startDate": "2026-12-18", "isLive": True, "lastUpdatedAt": NOW.isoformat(),
        "delayMinutes": 10, "exceptions": [], "status": "running",
        "route": [stop("GWL", T(9, 10), T(9, 12), "departed", actualDeparture=T(9, 20), delayDeparture=10, provenance="observed"),
                  stop("NZM", T(11, 30), None, "upcoming", platform="4", lat=28.5889, lng=77.2535)],
    }
    l2 = {
        "trainNumber": "22439", "trainName": "Vande Bharat",
        "train": {"runDays": ["fri"], "destination": {"code": "JAT"}},
        "startDate": "2026-12-18", "isLive": True, "lastUpdatedAt": NOW.isoformat(),
        "delayMinutes": 0, "exceptions": [], "status": "running",
        "route": [stop("NDLS", None, T(13, 20), "upcoming", platform="16", departureDay=1, lat=28.6428, lng=77.2191),
                  stop("JAT", T(19, 30), None, "upcoming")],
    }
    orig_http = ls.http_json

    def fake_rr(path, key, **p):
        if path == "/trains/20171/live": return l1
        if path == "/trains/22439/live": return l2
        if path.endswith("/delay"): return {"route": []}
        if "/between/" in path: return {"trains": []}
        raise ls.ApiError("unexpected " + path)

    def fake_http(url, headers=None, timeout=8.0, retries=2, body=None):
        if "v2/places" in url:
            if "77.2535" in url:
                return {"features": [{"properties": {"name": "Sarai Kale Khan - Nizamuddin", "distance": 367},
                                      "geometry": {"coordinates": [77.2572, 28.5887]}}]}
            return {"features": [{"properties": {"name": "New Delhi", "distance": 364},
                                  "geometry": {"coordinates": [77.2227, 28.6435]}}]}
        if "mode=drive" in url:
            return {"features": [{"properties": {"distance": 10556, "time": 2507.3}}]}
        if "mode=approximated_transit" in url:
            return {"features": [{"properties": {"legs": [{"steps": [
                {"time": 1003, "instruction": {"text": "Take the Pink Line toward Majlis Park. (5 stops)"}},
                {"time": 213, "instruction": {"text": "Walk to INA (Yellow Line)"}},
                {"time": 959, "instruction": {"text": "Take the Yellow Line toward Samaypur Badli. (7 stops)"}},
            ]}]}}]}
        raise ls.ApiError("unexpected " + url)

    try:
        ls.rr = fake_rr
        ls.rr_post = lambda *a, **k: {"delays": [], "reliability": [], "exceptions": []}
        ls.fetch_visibility = lambda *a, **k: {"visibility_m": 2500.0, "approach_min_visibility_m": 2500.0}
        ls.http_json = fake_http
        r = ls.live_connection_score("20171", "22439", "NZM:NDLS", origin="GWL", dest="JAT",
                                     api_key="x", maps_key="", geoapify_key="gk", now=NOW)
    finally:
        ls.http_json = orig_http

    modes = {o["mode"]: o for o in r["transfer"]["options"]}
    assert modes["cab"]["provider"] == "geoapify" and modes["cab"]["source"] == "approximated_traffic"
    assert modes["cab"]["drive_min"] == 41.8 and modes["cab"]["distance_km"] == 10.6
    assert modes["metro"]["provider"] == "geoapify" and modes["metro"]["line"] == "Pink Line -> Yellow Line"
    assert modes["metro"]["interchanges"] == 1 and abs(modes["metro"]["ride_min"] - 32.7) < 0.2


def test_cross_station_distance_threshold_enforced():
    w = fake_world()
    # Move leg2 departure station to AGC (~180 km from BPL)
    w[1]["route"][0]["stationCode"] = "AGC"
    w[1]["route"][0]["lat"] = 27.157
    w[1]["route"][0]["lng"] = 77.989
    patch(w)
    try:
        ls.live_connection_score("12002", "12919", "BPL:AGC", api_key="x", maps_key="", geoapify_key="", now=NOW)
        assert False, "should reject stations >= 25 km apart"
    except ls.ApiError as e:
        assert "threshold is < 25 km" in str(e)


if __name__ == "__main__":
    import sys
    fails = 0
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            try:
                f(); print("ok  ", n)
            except Exception as e:
                fails += 1; print("FAIL", n, repr(e))
    sys.exit(1 if fails else 0)