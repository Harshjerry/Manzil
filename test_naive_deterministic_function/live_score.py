#!/usr/bin/env python3
"""Fog Mode - LIVE connection scorer (no AWS).  Score = % chance of making the connection.

Evidence (all real data):  RailRadar live status of BOTH trains (+ speed of delay change from the
halts already passed), RailRadar average-delay profile, the train's own actual delays on its last
N runs (--samples), Open-Meteo visibility at the meeting station.

Setup:  .env with RAIL_RADAR_API_KEY=rr_live_xxx
Run:    python live_score.py --suggest BPL
        python live_score.py 12002 12919 BPL --leg1-date 2026-12-17 --samples 14
        python live_score.py 12002 12919 BPL --log log.jsonl --json
Lib:    from live_score import live_connection_score
"""
from __future__ import annotations

import argparse, json, os, random, re, time
import urllib.error, urllib.parse, urllib.request
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path

import decision_engine as de

RR_BASE = "https://api.railradar.in/v1"
OM_BASE = "https://api.open-meteo.com/v1/forecast"
IST = timezone(timedelta(hours=5, minutes=30))
MAX_BACKUP_WINDOW_HR = 12.0
RETRYABLE = {429, 500, 502, 503, 504}
SEEN = {"arrived", "at-station", "departed"}
WMO_FOG = {45: 400.0, 48: 150.0}
KEY_NAMES = ("RAIL_RADAR_API_KEY", "RAILRADAR_API_KEY")


class ApiError(Exception):
    pass


# ================================================================ http
CALLS = {"n": 0}      # RailRadar requests made in this process (watch your plan's quota)


def http_json(url, headers=None, timeout=8.0, retries=2, body=None):
    hdrs = {"Accept": "application/json", "User-Agent": "fog-mode/0.7", **(headers or {})}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers=hdrs, method="GET" if body is None else "POST")
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            msg = ""
            try:
                err = json.loads(e.read().decode("utf-8", errors="replace")).get("error") or {}
                msg = err.get("message") or err.get("code") or ""
            except Exception:
                pass
            last = ApiError(f"HTTP {e.code} {msg}".strip())
            if e.code in RETRYABLE and attempt < retries:
                ra = e.headers.get("Retry-After") if e.headers else None
                time.sleep(min(float(ra), 5.0) if ra and ra.replace(".", "", 1).isdigit()
                           else 0.35 * 2 ** attempt + random.uniform(0, 0.25))
                continue
            raise last
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last = ApiError(f"network error: {e}")
            if attempt < retries:
                time.sleep(0.35 * 2 ** attempt + random.uniform(0, 0.25))
                continue
            raise last
        except Exception as e:
            raise ApiError(f"network error: {e}")
    raise last or ApiError("request failed")


def load_key():
    for n in KEY_NAMES:
        if os.environ.get(n):
            return os.environ[n].strip()
    here = Path(__file__).resolve().parent
    for p in (here / ".env", Path.cwd() / ".env", here.parent / ".env"):
        if p.exists():
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip().removeprefix("export ")
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    v = v.split(" #")[0].strip().strip("'\"")
                    if k.strip() in KEY_NAMES and v:
                        return v
    return ""


def rr(path, key, **params):
    if not key:
        raise ApiError("API key not found: put RAIL_RADAR_API_KEY=your_key in .env")
    CALLS["n"] += 1
    q = {k: ("true" if v is True else "false" if v is False else v) for k, v in params.items() if v is not None}
    body = http_json(f"{RR_BASE}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else ""),
                     {"Authorization": f"Bearer {key}"})
    if not body.get("success", True):
        raise ApiError(str((body.get("error") or {}).get("message", "unknown error")))
    return body["data"]


def rr_post(path, key, payload):
    if not key:
        raise ApiError("API key not found: put RAIL_RADAR_API_KEY=your_key in .env")
    CALLS["n"] += 1
    body = http_json(f"{RR_BASE}{path}", {"Authorization": f"Bearer {key}"}, body=payload)
    if not body.get("success", True):
        raise ApiError(str((body.get("error") or {}).get("message", "unknown error")))
    return body["data"]


# ================================================================ small helpers
def first(d, keys):
    return next((d[k] for k in keys if isinstance(d, dict) and d.get(k) is not None), None)


def safe_float(v, default=None):
    if v is None or isinstance(v, bool):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def clamp(v, lo, hi): return max(lo, min(hi, v))
def status_of(stop): return str((stop or {}).get("status", "")).strip().lower()


def find_stop_with_idx(data, code):
    t = str(code or "").upper()
    for i, s in enumerate(data.get("route") or []):
        if str(s.get("stationCode", "")).upper() == t:
            return i, s
    return None, None


def find_stop(data, code): return find_stop_with_idx(data, code)[1]


def is_valid_halt(stop, need):
    return isinstance(stop, dict) and stop.get("isHalt") is not False and bool(
        stop.get("scheduledArrival" if need == "arrival" else "scheduledDeparture"))


def validate_stop(tag, train, station, stop, need):
    hint = f"Run: python live_score.py --suggest {station}"
    if not stop:
        raise ApiError(f"{tag}: train {train} has no halt at {station} on this run. {hint}")
    if stop.get("isHalt") is False:
        raise ApiError(f"{tag}: train {train} only passes {station} without stopping. {hint}")
    if not is_valid_halt(stop, need):
        raise ApiError(f"{tag}: train {train} has no scheduled {need} at {station} "
                       f"({'STARTS' if need == 'arrival' else 'TERMINATES'} there). {hint}")


def exception_types(d):
    types = set()
    for e in d.get("exceptions") or []:
        types.add(str(e.get("type", "")).upper())
        types |= {str(x.get("type", "")).upper() for x in e.get("multipleExceptions") or []}
    if status_of(d) in ("cancelled", "canceled"):
        types.add("CANCELLED")
    return types


def observed_delay(stop, kind):
    """Delay actually seen at this stop ('arrival'/'departure'), else None."""
    if not stop:
        return None
    cap = kind.capitalize()
    st = status_of(stop)
    seen = st in SEEN if kind == "arrival" else st == "departed"
    actual = stop.get(f"actual{cap}")
    if not seen and not (actual and stop.get("provenance") == "observed"):
        return None
    if actual and stop.get(f"scheduled{cap}"):
        return de.minutes_between(de.parse_ts(stop[f"scheduled{cap}"]), de.parse_ts(actual))
    v = safe_float(stop.get(f"delay{cap}"))
    if v is None and kind == "arrival" and st == "departed":
        v = safe_float(stop.get("delayDeparture"))      # train has gone: departure delay is the best proxy
    return v


def norm_platform(p):
    if p is None:
        return None
    s = re.sub(r"^(?:PLAT(?:FORM)?|PF)\s*", "", str(p).strip().upper())
    return None if not s or s in {"0", "-", "--", "TBA", "TBD", "?", "NA", "N/A", "NONE"} else s


def platform_walk_adjustment(p1, p2):
    """(extra mean walk min, extra walk sigma min, note)"""
    if not p1 or not p2:
        return 2.0, 1.5, "platform unknown (+2m walk, +1.5m uncertainty)"
    if p1 == p2:
        return 0.0, 0.0, None
    m1, m2 = re.match(r"^(\d+)", p1), re.match(r"^(\d+)", p2)
    if m1 and m2 and abs(int(m1.group(1)) - int(m2.group(1))) >= 4:
        return 6.0, 1.0, f"far platform change PF {p1} -> PF {p2} (+6m walk)"
    return 4.0, 0.5, f"platform change PF {p1} -> PF {p2} (+4m walk)"


def fmt_both(ts):
    return "n/a" if not ts else de.parse_ts(ts).astimezone(IST).strftime("%Y-%m-%d %H:%M IST")


# ================================================================ run selection
def fetch_leg1(key, leg1, station, date, now, auth=None):
    """A pinned date is always honoured. Unpinned: prefer a run that has not yet passed the station."""
    p = dict(haltsOnly=True, includeCoordinates=True, authoritative=True if auth else None)
    d = rr(f"/trains/{leg1}/live", key, date=date, **p)
    if date or "CANCELLED" in exception_types(d):
        return d
    stop = find_stop(d, station)
    if is_valid_halt(stop, "arrival") and status_of(stop) != "departed":
        return d
    base = Date.fromisoformat(str(d.get("startDate") or now.astimezone(IST).date())[:10])
    for off in (-1, 1, 2, 3, 4, 5, 6):
        try:
            d2 = rr(f"/trains/{leg1}/live", key, date=(base + timedelta(days=off)).isoformat(), **p)
        except ApiError:
            continue
        s2 = find_stop(d2, station)
        if is_valid_halt(s2, "arrival") and status_of(s2) != "departed":
            return d2
    return d


def fetch_leg2(key, leg2, station, date, leg1_arr, auth=None):
    """The BOOKED connection = first leg-2 run scheduled to leave at/after leg-1's scheduled arrival.
    It is chosen by the timetable only - never by 'now' or status - so a late or already-departed
    leg-2 can never be silently swapped for tomorrow's train."""
    p = dict(haltsOnly=True, authoritative=True if auth else None)
    if date:
        return rr(f"/trains/{leg2}/live", key, date=date, **p)
    probe = rr(f"/trains/{leg2}/live", key, **p)
    stop = find_stop(probe, station)
    validate_stop("leg2", leg2, station, stop, "departure")
    day_off = int(stop.get("departureDay") or 1) - 1
    tod = de.parse_ts(stop["scheduledDeparture"]).astimezone(IST).time()
    for off in range(8):
        dep_day = leg1_arr.astimezone(IST).date() + timedelta(days=off)
        if datetime.combine(dep_day, tod, IST) < leg1_arr:
            continue
        start = (dep_day - timedelta(days=day_off)).isoformat()
        if start == str(probe.get("startDate")):
            return probe
        try:
            return rr(f"/trains/{leg2}/live", key, date=start, **p)
        except ApiError:
            continue                                   # train does not run that day
    raise ApiError(f"no run of train {leg2} at {station} within a week; pass --leg2-date")


# ================================================================ pair sanity
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def check_pair(d1, d2, leg1, leg2, station, i1, i2, s_arr, s_dep, walk, origin, dest, strict=True):
    """Is this a sensible journey? Returns (info, warnings); raises ApiError on a nonsense pair."""
    errs, warns = [], []
    t1, t2 = d1.get("train") or {}, d2.get("train") or {}
    r1, r2 = [str(x).lower() for x in t1.get("runDays") or []], [str(x).lower() for x in t2.get("runDays") or []]
    info = {"leg1_runs_on": r1 or None, "leg2_runs_on": r2 or None}
    if str(leg1) == str(leg2):
        errs.append("leg1 and leg2 are the same train")
    for tag, d, rd in (("leg1", d1, r1), ("leg2", d2, r2)):      # run day = weekday the journey STARTS
        if rd and d.get("startDate"):
            wd = DAYS[Date.fromisoformat(str(d["startDate"])[:10]).weekday()]
            info[f"{tag}_start_weekday"] = wd
            if wd not in rd:
                errs.append(f"{tag} run {d['startDate']} is a {wd}, but that train runs only on {','.join(rd)}")
    route1, route2 = d1.get("route") or [], d2.get("route") or []
    code = lambda s: str(s.get("stationCode", "")).upper()
    before1 = {code(s) for s in route1[:i1]}
    after2 = [code(s) for s in route2[i2 + 1:]]
    if origin and origin.upper() not in before1:
        errs.append(f"leg1 {leg1} does not halt at {origin.upper()} before {station}")
    if dest and dest.upper() not in after2:
        errs.append(f"leg2 {leg2} does not halt at {dest.upper()} after {station} "
                    f"(it goes on to {(t2.get('destination') or {}).get('code') or after2[-1:] or 'its terminus'})")
    src1 = str((t1.get("source") or {}).get("code") or "").upper()
    if src1 and src1 in after2 and not (origin and origin.upper() != src1):
        warns.append(f"leg2 heads back towards {src1}, where leg1 started - check the direction")
    gap = de.minutes_between(s_arr, s_dep)
    info["scheduled_gap_min"] = round(gap)
    if gap < walk:
        warns.append(f"scheduled gap {gap:.0f} min is shorter than the {walk:g} min change time: impossible even if on time")
    if errs:
        if strict:
            raise ApiError("not a sensible pair: " + "; ".join(errs) + " (use --lenient to only warn)")
        warns += errs
    return info, warns


# ================================================================ real-time signals
def last_observed_halt(route, idx):
    """Nearest halt before `idx` the train has already left (where the live delay was last 'pinned')."""
    for i in range(idx - 1, -1, -1):
        s = route[i]
        if s.get("isHalt") is not False and status_of(s) == "departed" and observed_delay(s, "departure") is not None:
            return i, s
    return None, None


def observed_trend(route, idx):
    """Least-squares speed of delay change (min per hour) over the last <=4 halts the train has left."""
    pts = []
    for s in route[:idx]:
        if s.get("isHalt") is not False and status_of(s) == "departed":
            dl = observed_delay(s, "departure")
            ts = s.get("actualDeparture") or s.get("scheduledDeparture")
            if dl is not None and ts:
                pts.append((de.parse_ts(ts).timestamp() / 3600.0, dl))
    pts = pts[-4:]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < 25 / 60:
        return None
    mx, my = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
    var = sum((p[0] - mx) ** 2 for p in pts)
    return None if var < 1e-9 else round(sum((p[0] - mx) * (p[1] - my) for p in pts) / var, 2)


def resolve_leg1(d1, s1, last_known, now, train, max_cache_sec=1800):
    """observed > live (with single-tick glitch guards) > recent cached live > None (caller uses history)."""
    run = d1.get("startDate")
    seen = observed_delay(s1, "arrival")
    nlk = lambda delay, ts, src, zs=0, ss=0: {"train": str(train), "run_start_date": run, "delay_min": delay,
                                              "last_seen_at": ts, "source": src, "zero_streak": zs, "spike_streak": ss}
    if seen is not None:
        ts = d1.get("lastUpdatedAt") or de.iso(now)
        return {"source": "observed", "delay_min": seen, "last_seen_at": ts, "conf_cap": 1.0,
                "notes": [], "next_last_known": nlk(seen, ts, "observed")}

    cache = None
    if last_known and last_known.get("delay_min") is not None and last_known.get("last_seen_at"):
        if str(last_known.get("train", train)) == str(train) and (
                not run or not last_known.get("run_start_date") or last_known["run_start_date"] == run):
            cache = last_known
    age = lambda c: max((now - de.parse_ts(c["last_seen_at"])).total_seconds(), 0.0)

    live = safe_float(d1.get("delayMinutes")) if d1.get("isLive") else None
    if live is not None:
        api_ts, notes, delay, cap, zs, ss = d1.get("lastUpdatedAt"), [], live, 1.0, 0, 0
        if api_ts is None:
            cap = 0.8
            notes.append("live response omitted lastUpdatedAt; treated as stale")
        if cache and age(cache) <= 900:
            prev = float(cache["delay_min"])
            if prev >= 15 and live <= 0:                              # glitch: sudden reset to on-time
                zs = int(cache.get("zero_streak", 0)) + 1
                if zs <= 1:
                    delay, cap = prev, 0.75
                    notes.append(f"single-tick jump to {live:g}m damped (holding {prev:g}m)")
            elif live - prev > 60 and age(cache) <= 600:             # glitch: sudden huge spike
                ss = int(cache.get("spike_streak", 0)) + 1
                if ss <= 1:
                    delay, cap = prev + 0.5 * (live - prev), 0.8
                    notes.append(f"sudden spike {prev:g}m -> {live:g}m damped to {delay:g}m")
            if api_ts is None and abs(live - prev) <= 1.0:
                api_ts = cache["last_seen_at"]
        return {"source": "live", "delay_min": delay, "last_seen_at": api_ts, "conf_cap": cap, "notes": notes,
                "next_last_known": nlk(delay, api_ts or (cache or {}).get("last_seen_at"), "live", zs, ss)}

    if cache and age(cache) <= max_cache_sec:
        return {"source": "cached-live", "delay_min": float(cache["delay_min"]), "last_seen_at": cache["last_seen_at"],
                "conf_cap": 0.8, "notes": ["live feed missing; holding last known delay with wider uncertainty"],
                "next_last_known": cache}
    return None


# ================================================================ past performance
def anchor_info(d, idx, kind, now):
    """Last halt already left, and the fraction of the stretch (that halt -> station) still to run."""
    route = d.get("route") or []
    ai, anchor = last_observed_halt(route, idx) if idx is not None else (None, None)
    if anchor is None:
        return None, None
    code = str(anchor.get("stationCode", "")).upper()
    m_ts = route[idx].get("scheduledArrival") if kind == "arrival" else route[idx].get("scheduledDeparture")
    rem = None
    if m_ts and anchor.get("scheduledDeparture"):
        seg = max(de.minutes_between(de.parse_ts(anchor["scheduledDeparture"]), de.parse_ts(m_ts)), 15.0)
        cur = safe_float(d.get("delayMinutes"), 0.0) or 0.0
        left = max(de.minutes_between(now, de.parse_ts(m_ts) + timedelta(minutes=max(cur, 0))), 0.0)
        rem = round(clamp(left / seg, 0.0, 1.0), 2)
    return code, rem


def build_history(key, train, d, station, idx, kind, now, notes, raw=None, tag=""):
    """FALLBACK: all-days average from /trains/{n}/delay."""
    try:
        h = raw if raw is not None else rr(f"/trains/{train}/delay", key)
    except ApiError as e:
        notes.append(f"{tag} history unavailable ({e})")
        return {}
    rows = {str(r.get("stationCode", "")).upper(): r for r in h.get("route") or []}
    col = ["arrivalDelayMinutes", "delayArrival"] if kind == "arrival" else ["departureDelayMinutes", "delayDeparture"]
    meet = safe_float(first(rows.get(station), col))
    if meet is None:
        notes.append(f"{tag} history has no row for {station}")
        return {}
    punct = safe_float((h.get("summary") or {}).get("punctualityPercentage"))
    out = {"meet": meet, "punctuality_pct": punct, "src": "delay-avg",
           "sigma": max(clamp((100 - punct) * 0.4, 6, 30) if punct is not None else 20.0, 0.6 * meet)}
    code, rem = anchor_info(d, idx, kind, now)
    if code:
        here = safe_float(first(rows.get(code), ["departureDelayMinutes", "delayDeparture"]))
        if here is not None:
            out.update(here=here, anchor=code, rem_frac=rem if rem is not None else 1.0)
    return out


def fetch_overlay(key, pairs, trains, dates):
    """ONE call: day-of-week delay stats (with sample counts), cancel/divert rates, live exceptions."""
    body = {"pairs": [{"train": str(t), "station": st} for t, st in pairs], "trains": [str(t) for t in trains]}
    if dates:
        body["dates"] = sorted({str(x) for x in dates if x})
    return rr_post("/journeys/overlay", key, body)


def pick_row(ov, train, station, dow):
    """Row for (train, station). One row -> use it. Several (per weekday) -> the matching weekday if the
    encoding is ISO (Mon=1..Sun=7), else the sample-weighted mean (never guess a weekday)."""
    rows = [r for r in (ov or {}).get("delays") or []
            if str(r.get("train")) == str(train) and str(r.get("station", "")).upper() == station.upper()]
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    exact = [r for r in rows if r.get("dayOfWeek") == dow]
    if len(exact) == 1 and len({r.get("dayOfWeek") for r in rows}) == len(rows) and max(
            r.get("dayOfWeek") or 0 for r in rows) <= 7 and 0 not in {r.get("dayOfWeek") for r in rows}:
        return exact[0]
    tot = sum(safe_float(r.get("samples"), 1.0) or 1.0 for r in rows)
    wavg = lambda k: sum((safe_float(r.get(k), 0.0) or 0.0) * (safe_float(r.get("samples"), 1.0) or 1.0)
                         for r in rows) / tot
    return {"arrivalDelayMinutes": wavg("arrivalDelayMinutes"), "departureDelayMinutes": wavg("departureDelayMinutes"),
            "samples": tot, "maxDelayMinutes": max(safe_float(r.get("maxDelayMinutes"), 0.0) or 0.0 for r in rows),
            "ontimeCount": sum(safe_float(r.get("ontimeCount"), 0.0) or 0.0 for r in rows)}


def history_from_overlay(ov, train, station, d, idx, kind, dow, now):
    row = pick_row(ov, train, station, dow)
    if not row:
        return {}
    meet = safe_float(row.get("arrivalDelayMinutes" if kind == "arrival" else "departureDelayMinutes"))
    if meet is None:
        return {}
    n = safe_float(row.get("samples"))
    out = {"meet": meet, "src": "overlay", "n": n, "max_delay": safe_float(row.get("maxDelayMinutes")),
           "ontime_rate": clamp(safe_float(row.get("ontimeCount"), 0.0) / n, 0.0, 1.0) if n else None}
    code, rem = anchor_info(d, idx, kind, now)
    if code:
        arow = pick_row(ov, train, code, dow)
        here = safe_float((arow or {}).get("departureDelayMinutes"))
        if here is not None:
            out.update(here=here, anchor=code, rem_frac=rem if rem is not None else 1.0)
    return out


def reliability_of(ov, train, prior=0.01, strength=20.0):
    """Chance a not-yet-started run is cancelled or diverted away from our stop.
    Rates from few samples are noisy, so they are shrunk toward a 1% prior (Beta-binomial, 20 pseudo-days);
    a diversion only sometimes skips our station, so it counts half as much as a cancellation."""
    for r in (ov or {}).get("reliability") or []:
        if str(r.get("train")) == str(train):
            n = max(safe_float(r.get("samples"), 0.0) or 0.0, 0.0)
            shrunk = lambda rate: ((safe_float(rate, 0.0) or 0.0) * n + prior * strength) / (n + strength)
            return clamp(shrunk(r.get("cancelRate")) + 0.5 * shrunk(r.get("divertRate")), 0.0, 0.2)
    return 0.0


def recent_runs(key, train, start_date, days, notes):
    """This train's ACTUAL delays on its last `days` runs (API keeps 30 days): [{code: (arr, dep)}].
    One API call per day - cache the result (it changes once a day)."""
    runs, base = [], Date.fromisoformat(str(start_date)[:10])
    for back in range(1, min(days, 30) + 1):
        try:
            d = rr(f"/trains/{train}/live", key, date=(base - timedelta(days=back)).isoformat(), haltsOnly=True)
        except ApiError as e:
            if "429" in str(e):
                notes.append("rate limited while fetching past runs; using what was collected")
                break
            continue
        row = {}
        for s in d.get("route") or []:
            if s.get("isHalt") is False:
                continue
            a, dp = observed_delay(s, "arrival"), observed_delay(s, "departure")
            if a is not None or dp is not None:
                row[str(s.get("stationCode", "")).upper()] = (a, dp)
        if row:
            row["__k__"] = back
            runs.append(row)
    return runs


def pair_base_rate(runs1, runs2, station, gap_min, walk):
    """How often did THIS connection actually work on recent days? (Laplace-smoothed; real outcomes.)"""
    m2 = {r["__k__"]: r for r in runs2 or []}
    n = made = 0
    for r1 in runs1 or []:
        r2 = m2.get(r1["__k__"])
        if not r2 or station not in r1 or station not in r2:
            continue
        a, b = r1[station][0], r2[station][1]
        if a is None or b is None:
            continue
        n += 1
        made += (gap_min + b - a) >= walk
    return {"p": round((made + 1) / (n + 2), 3), "n": n, "made": made}


def empirical_fit(runs, anchor, station, x_now):
    """Fit arrival-delay-at-station ~ departure-delay-at-anchor on past runs (shrunk slope)."""
    pairs = [(r[anchor][1], r[station][0]) for r in runs
             if anchor in r and station in r and r[anchor][1] is not None and r[station][0] is not None]
    n = len(pairs)
    if n < 8 or x_now is None:
        return None
    mx, my = sum(p[0] for p in pairs) / n, sum(p[1] for p in pairs) / n
    var = sum((p[0] - mx) ** 2 for p in pairs)
    b_raw = sum((p[0] - mx) * (p[1] - my) for p in pairs) / var if var > 1e-6 else 0.8
    b = clamp((n * b_raw + 5 * 0.8) / (n + 5), 0.0, 1.2)
    a = my - b * mx
    res = sorted(y - (a + b * x) for x, y in pairs)
    q = lambda f: res[min(int(f * n), n - 1)]
    infl = (1 + 1 / n) ** 0.5
    return {"mu": max(a + b * x_now + q(0.5), 0.0), "se": max(-q(0.16), 2.0) * infl, "sl": max(q(0.84), 3.0) * infl, "n": n}


# ================================================================ weather
def station_coords(key, station, stop, notes, override=None):
    if override and None not in override:
        return override
    lat, lon = first(stop or {}, ["lat", "latitude"]), first(stop or {}, ["lng", "lon", "longitude"])
    if lat is not None and lon is not None:
        return lat, lon
    try:
        st = rr(f"/stations/{station}/trains", key)["station"]
        return st["lat"], st["lng"]
    except Exception as e:
        notes.append(f"no coordinates for {station} ({e}); weather skipped")
        return None, None


def fetch_weather_hourly(lat, lon):
    q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "hourly": "visibility,weather_code",
                                "past_days": 1, "forecast_days": 3, "timezone": "UTC"})
    return http_json(f"{OM_BASE}?{q}")["hourly"]


def fetch_visibility(lat, lon, when, *, now, hourly_data=None):
    """Worst visibility in the hour around arrival, plus worst over the approach; WMO fog code as fallback."""
    try:
        h = hourly_data if hourly_data is not None else fetch_weather_hourly(lat, lon)
        w, n = when.astimezone(timezone.utc), now.astimezone(timezone.utc)
        times = h["time"]
        vis, codes = h.get("visibility") or [None] * len(times), h.get("weather_code") or [None] * len(times)
        core, wide = [], []
        for t, v, c in zip(times, vis, codes):
            dt, inferred = datetime.fromisoformat(t).replace(tzinfo=timezone.utc), False
            if v is None and c in WMO_FOG:
                v, inferred = WMO_FOG[c], True
            if v is None:
                continue
            pt = (float(v), c, dt, inferred)
            if max(w - timedelta(hours=2.5), n - timedelta(minutes=30)) <= dt <= w + timedelta(minutes=45):
                wide.append(pt)
            if max(w - timedelta(hours=1), n - timedelta(minutes=30)) <= dt <= w + timedelta(minutes=30):
                core.append(pt)
    except (KeyError, ValueError, TypeError) as e:
        raise ApiError(f"unexpected weather response: {e}")
    chosen = core or wide
    if not chosen:
        raise ApiError("arrival time outside forecast window")
    v, c, dt, inf = min(chosen, key=lambda p: p[0])
    return {"visibility_m": v, "approach_min_visibility_m": min(p[0] for p in wide) if wide else v,
            "weather_code": c, "visibility_inferred": inf, "hour_utc": dt.isoformat()}


# ================================================================ backups
def fetch_backups(key, station, dest, leg2_no, s_arr, A, earliest, latest, walk, walk_sd, notes):
    """Trains to `dest` leaving after you could realistically be there, ranked by the chance of catching
    them (then earliest arrival). Departures are timetable times; their live delay at the station is used when RailRadar reports one."""
    meta = {"dest": dest, "window_hr": MAX_BACKUP_WINDOW_HR, "raw_trains_seen": 0}
    if not dest:
        return [], meta
    found, seen = [], {str(leg2_no)}
    day = earliest.astimezone(IST).date()
    while day <= latest.astimezone(IST).date():
        try:
            try:       # live=true adds each train's current delay/status at `station`
                data = rr(f"/trains/between/{station}/{dest}", key, date=day.isoformat(), live=True)
            except ApiError:
                data = rr(f"/trains/between/{station}/{dest}", key, date=day.isoformat())
        except ApiError as e:
            notes.append(f"backup lookup {station}->{dest} on {day} failed ({e})")
            data = {}
        trains = data.get("trains") or []
        meta["raw_trains_seen"] += len(trains)
        for t in trains:
            tr = t.get("train") or {}
            no = str(tr.get("number") or "")
            m = re.match(r"^\s*(\d{1,2}):(\d{2})", str((t.get("from") or {}).get("departure") or ""))
            if not no or not m or no in seen:
                continue
            dep = datetime(day.year, day.month, day.day, int(m.group(1)), int(m.group(2)), tzinfo=IST)
            if dep < earliest or dep > latest:
                continue
            lv = t.get("live") or {}
            if str(lv.get("type", "")).lower() == "departed":
                continue                                   # already gone
            late = safe_float(lv.get("delayMinutes"))
            seen.add(no)
            am = re.match(r"^\s*(\d{1,2}):(\d{2})", str((t.get("to") or {}).get("arrival") or ""))
            arr = None
            if am:
                arr = datetime(day.year, day.month, day.day, int(am.group(1)), int(am.group(2)), tzinfo=IST)
                arr += timedelta(days=1) if arr < dep else timedelta(0)
            item = {"train_no": no, "name": tr.get("name") or no, "to": dest, "departure": de.iso(dep),
                    "live_delay_min": late,
                    "probability": round(de.p_connect(A, {"exact": max(late or 0.0, 0.0)},
                                                      de.minutes_between(s_arr, dep), walk, walk_sd), 3),
                    "_k": (arr or dep, dep)}
            if arr:
                item["arrival"] = de.iso(arr)
            found.append(item)
        day += timedelta(days=1)
    good = sorted((c for c in found if c["probability"] >= 0.7), key=lambda c: c["_k"])
    rest = sorted((c for c in found if c["probability"] < 0.7), key=lambda c: -c["probability"])
    out = []
    for c in (good + rest)[:3]:
        c = {k: v for k, v in c.items() if k != "_k"}
        c["feasibility"] = "comfortable" if c["probability"] >= 0.9 else "tight" if c["probability"] >= 0.7 else "unlikely"
        out.append(c)
    return out, meta


# ================================================================ pipeline
def live_connection_score(leg1, leg2, station, *, dest=None, leg1_date=None, leg2_date=None, api_key=None,
                          transfer_min=10.0, variance_min=3.0, sample_days=0, max_gap_hr=12.0, origin=None, strict=True, past_runs=None, past_runs2=None,
                          history1=None, history2=None, overlay=None, last_known_leg1=None, prev_state=None,
                          authoritative=False, prev_minutes_to_junction=None,
                          weather_hourly=None, coords_override=None, params=None, now=None):
    """Cache-friendly: pass past_runs / history1 / history2 / weather_hourly from DynamoDB (they change
    slowly) and persist result['pin'], result['next_last_known'] and result['cache']['past_runs']."""
    key = api_key or load_key()
    station = station.upper()
    now = de.parse_ts(now) if now else datetime.now(timezone.utc)
    notes, warnings = [], []
    calls0 = CALLS["n"]
    # fresher (uncached) positions when the train is close to the station
    auth = bool(authoritative or (prev_minutes_to_junction is not None and prev_minutes_to_junction <= 120))

    # ---- leg 1
    d1 = fetch_leg1(key, leg1, station, leg1_date, now, auth)
    ex1 = exception_types(d1)
    i1, s1 = find_stop_with_idx(d1, station)
    validate_stop("leg1", leg1, station, s1, "arrival")
    s_arr = de.parse_ts(s1["scheduledArrival"])
    if status_of(s1) == "departed" and not leg1_date:
        notes.append(f"leg1 run {d1.get('startDate')} already left {station}; using its actual arrival "
                     "(pass --leg1-date / pin the run if you meant another day)")

    # ---- leg 2 (the booked run)
    d2 = fetch_leg2(key, leg2, station, leg2_date, s_arr, auth)
    ex2 = exception_types(d2)
    i2, s2 = find_stop_with_idx(d2, station)
    validate_stop("leg2", leg2, station, s2, "departure")
    s_dep = de.parse_ts(s2["scheduledDeparture"])
    if s_dep < s_arr:
        raise ApiError("leg2 is scheduled to leave before leg1 arrives; check the dates")
    gap_hr = de.minutes_between(s_arr, s_dep) / 60.0
    if gap_hr > max_gap_hr:
        days = ",".join((d2.get("train") or {}).get("runDays") or []) or "unknown"
        raise ApiError(
            f"not a real connection: leg1 {leg1} reaches {station} {fmt_both(de.iso(s_arr))} but the next "
            f"{leg2} departure is {fmt_both(de.iso(s_dep))} ({gap_hr:.0f} h later; {leg2} runs on: {days}). "
            f"Pick a leg2 that leaves within {max_gap_hr:g} h (use --suggest {station}), or pass --max-gap-hr.")
    for tag, d in (("leg1", d1), ("leg2", d2)):
        warnings += [f"{tag}: {e.get('type')} - {e.get('message')}" for e in d.get("exceptions") or []]
    p1n, p2n = norm_platform(s1.get("platform")), norm_platform(s2.get("platform"))
    walk_need = float(transfer_min) + platform_walk_adjustment(p1n, p2n)[0]
    pair_info, pair_warns = check_pair(d1, d2, leg1, leg2, station, i1, i2, s_arr, s_dep, walk_need,
                                       origin, dest, strict)
    warnings += pair_warns

    # ---- past performance: ONE overlay call gives day-of-week stats (with sample counts) for both trains
    dow1 = s_arr.astimezone(IST).isoweekday()
    dow2 = s_dep.astimezone(IST).isoweekday()
    a1 = last_observed_halt(d1.get("route") or [], i1)[1]
    a2 = last_observed_halt(d2.get("route") or [], i2)[1]
    code = lambda a: str(a.get("stationCode", "")).upper() if a else None
    ov = overlay
    if ov is None:
        pairs = [(leg1, station), (leg2, station)] + [(t, c) for t, c in ((leg1, code(a1)), (leg2, code(a2))) if c]
        try:
            ov = fetch_overlay(key, pairs, [leg1, leg2], [d1.get("startDate"), d2.get("startDate")])
        except ApiError as e:
            notes.append(f"overlay unavailable ({e}); falling back to all-days averages")
            ov = {}
    hist1 = history_from_overlay(ov, leg1, station, d1, i1, "arrival", dow1, now) if ov else {}
    hist2 = history_from_overlay(ov, leg2, station, d2, i2, "departure", dow2, now) if ov else {}
    if not hist1:
        hist1 = build_history(key, leg1, d1, station, i1, "arrival", now, notes, history1, "leg1")
    if not hist2:
        hist2 = build_history(key, leg2, d2, station, i2, "departure", now, notes, history2, "leg2")
    for e in (ov or {}).get("exceptions") or []:
        et = str(e.get("type", "")).upper()
        if et and str(e.get("train", "")) in (str(leg1), str(leg2)):
            (ex1 if str(e.get("train")) == str(leg1) else ex2).add(et)
            warnings.append(f"overlay: train {e.get('train')} {et} {e.get('message') or ''}".strip())
    runs = past_runs
    if runs is None and sample_days:
        runs = recent_runs(key, leg1, d1.get("startDate"), sample_days, notes)
    runs2 = past_runs2
    if runs2 is None and sample_days:
        runs2 = recent_runs(key, leg2, d2.get("startDate"), sample_days, notes)
    base_rate = None
    if runs and runs2:
        base_rate = pair_base_rate(runs, runs2, station, de.minutes_between(s_arr, s_dep), walk_need)
        if base_rate["n"] < 5:
            base_rate = None
    emp = None
    if runs:
        hist1["samples"] = [r[station][0] for r in runs if station in r and r[station][0] is not None]
        ai, anchor = last_observed_halt(d1.get("route") or [], i1)
        if anchor is not None:
            emp = empirical_fit(runs, str(anchor.get("stationCode", "")).upper(), station,
                                observed_delay(anchor, "departure"))
        if emp is None:
            notes.append(f"{len(runs)} past runs found; not enough matching data for a fitted relation")

    # ---- leg 1 telemetry
    r1 = resolve_leg1(d1, s1, last_known_leg1, now, leg1)
    if r1:
        notes += r1["notes"]
        tel1 = {"source": r1["source"], "delay_min": r1["delay_min"], "last_seen_at": r1["last_seen_at"]}
        conf_cap, nlk = r1["conf_cap"], r1["next_last_known"]
    else:
        has_h = hist1.get("meet") is not None or len(hist1.get("samples") or []) >= 5
        tel1 = {"source": "history" if has_h else "none", "delay_min": float(hist1.get("meet") or 0.0),
                "last_seen_at": None}
        conf_cap, nlk = (0.6 if has_h else 0.45), None
        first_dep = ((d1.get("route") or [{}])[0]).get("scheduledDeparture")
        if first_dep and now < de.parse_ts(first_dep):
            live_reason = f"this run has not started yet (leaves its origin {fmt_both(first_dep)})"
        else:
            live_reason = "RailRadar has no live position/delay for this run right now"
        notes.append(f"leg1 has NO live delay: {live_reason}. Using typical delay from past runs"
                     if has_h else f"leg1 has NO live delay ({live_reason}) and no history: generic assumptions only")
    if tel1["source"] in ("live", "cached-live"):
        tel1["trend_min_per_hr"] = observed_trend(d1.get("route") or [], i1)
        tel1["emp"] = emp
    tel1["hist"] = hist1

    # ---- leg 2 telemetry (departure side)
    gone = status_of(s2) == "departed"
    d2_delay = safe_float(s2.get("delayDeparture"))
    if d2_delay is None and d2.get("isLive"):
        d2_delay = safe_float(d2.get("delayMinutes"))
    if gone:
        tel2 = {"departed": True, "delay_min": observed_delay(s2, "departure") or 0.0}
    elif d2.get("isLive") and d2_delay is not None:
        tel2 = {"source": "live", "delay_min": max(d2_delay, 0.0), "last_seen_at": d2.get("lastUpdatedAt"),
                "trend_min_per_hr": observed_trend(d2.get("route") or [], i2), "hist": hist2}
    else:
        tel2 = {"source": "history" if hist2.get("meet") is not None else "none", "delay_min": 0.0,
                "last_seen_at": None, "hist": hist2}

    # ---- platforms & weather
    p1, p2 = norm_platform(s1.get("platform")), norm_platform(s2.get("platform"))
    xw, xs, pnote = platform_walk_adjustment(p1, p2)
    notes += [pnote] if pnote else []
    lat, lon = station_coords(key, station, s1, notes, coords_override)
    weather = {"visibility_m": None}
    if tel1["source"] != "observed" and lat is not None:
        try:
            weather = fetch_visibility(lat, lon, s_arr + timedelta(minutes=max(tel1["delay_min"], 0.0)),
                                       now=now, hourly_data=weather_hourly)
            if weather.get("visibility_inferred"):
                notes.append(f"visibility inferred from weather code {weather.get('weather_code')}")
        except ApiError as e:
            notes.append(f"weather unavailable ({e}); no fog adjustment")

    trip = {"leg1_train": leg1, "leg2_train": leg2, "transfer_station": station,
            "leg1_sched_arrival": de.iso(s_arr), "leg2_departure": de.iso(s_dep),
            "platform_transfer_min": float(transfer_min) + xw, "platform_variance_min": float(variance_min) + xs,
            "base_rate": base_rate,
            # unannounced cancel/divert risk only matters for runs that have not started yet
            "disrupt_prob": round(1.0 - (1.0 - (0.0 if tel1["source"] in ("observed", "live", "cached-live")
                                                 else reliability_of(ov, leg1)))
                                  * (1.0 - (0.0 if tel2.get("source", "departed") in ("live", "departed")
                                            else reliability_of(ov, leg2))), 4)}
    res = de.evaluate(trip, tel1, tel2, weather, now, prev_state=prev_state, params=params)

    # ---- exceptions override the numbers
    reason = None
    for tag, ex, tr in (("leg1", ex1, leg1), ("leg2", ex2, leg2)):
        if "CANCELLED" in ex or status_of(s1 if tag == "leg1" else s2) in ("cancelled", "canceled"):
            res.update(state=de.MISSED, catch_probability=0.0, score=0, margin_min=None)
            reason = f"{tag} train {tr} is CANCELLED"
    if not reason and (ex1 | ex2) and res["state"] in (de.SAFE, de.WATCH):
        if any(t.startswith("DIVERT") for t in ex1 | ex2):
            res["state"] = de.AT_RISK
        else:
            res["state"] = de.WATCH
        notes.append("verdict lowered because of a railway exception (cancel/divert/reschedule); verify at the station")

    # ---- backups
    target = (dest or ((d2.get("train") or {}).get("destination") or {}).get("code") or "").upper()
    backups, meta = [], {"dest": target, "skipped": True}
    if not target and (res["catch_probability"] < 0.9 or res["state"] != de.SAFE):
        notes.append("no destination known for backup search; pass dest=/--dest")
    elif res["catch_probability"] < 0.9 or res["state"] != de.SAFE:
        leg1_dead = "CANCELLED" in ex1
        A = res["model_a"]
        if leg1_dead:
            A = {"mu": 0, "se": 0.0, "sl": 0.0, "tail": 0.0, "tail_mean": 60, "floor": None}
            notes.append("leg1 cancelled: backups assume you can reach the station by their departure")
        earliest = max(now, s_arr - timedelta(hours=1))
        latest = max(de.parse_ts(res["eta_p50"]), s_dep) + timedelta(hours=MAX_BACKUP_WINDOW_HR)
        backups, meta = fetch_backups(key, station, target, leg2, s_arr, A, earliest, latest,
                                      res["walk_min"], res["walk_sd"], notes)
        meta["skipped"] = False

    conf = min(1.0 if res["already_arrived"] else de.confidence_from_age(res["last_seen_age_sec"]), conf_cap)
    if res["components"]["past_runs_used"] == 0 and tel1["source"] in ("live", "cached-live"):
        conf = min(conf, 0.95)
    if ex1 | ex2:
        conf = min(conf, 0.5)

    return {
        "score": res["score"], "catch_probability": res["catch_probability"], "verdict": res["state"],
        "reason": reason, "margin_min": res["margin_min"], "confidence": round(conf, 2),
        "eta_p50": res["eta_p50"], "eta_p90": res["eta_p90"], "predicted_arrival": res["eta_p50"],
        "already_arrived": res["already_arrived"], "is_stale": res["is_stale"],
        "pair_check": pair_info, "api_calls": CALLS["n"] - calls0, "minutes_to_junction": res["minutes_to_junction"],
        "evidence": res["components"]["evidence_leg1"],
        "train_types": {"leg1": (d1.get("train") or {}).get("type"), "leg2": (d2.get("train") or {}).get("type")},
        "leg1": {"train": leg1, "name": d1.get("trainName"), "run_start_date": d1.get("startDate"),
                 "scheduled_arrival": de.iso(s_arr), "delay_min": tel1["delay_min"], "delay_source": tel1["source"],
                 "live_delay_min": tel1["delay_min"] if tel1["source"] in ("observed", "live", "cached-live") else None,
                 "typical_delay_min": hist1.get("meet"),
                 "trend_min_per_hr": tel1.get("trend_min_per_hr"), "platform": p1,
                 "last_updated": tel1["last_seen_at"], "feed_age_sec": res["last_seen_age_sec"]},
        "leg2": {"train": leg2, "name": d2.get("trainName"), "run_start_date": d2.get("startDate"),
                 "scheduled_departure": de.iso(s_dep), "predicted_departure": res["predicted_departure"],
                 "delay_min": tel2.get("delay_min"), "delay_source": tel2.get("source", "departed"),
                 "live_delay_min": tel2.get("delay_min") if tel2.get("source", "departed") in ("live", "departed") else None,
                 "typical_delay_min": (tel2.get("hist") or {}).get("meet"),
                 "departed": gone, "platform": p2},
        "history": {k: v for k, v in hist1.items() if k != "samples"} | {"samples": len(hist1.get("samples") or []),
                                                                         "fitted_from_runs": res["components"]["past_runs_used"]},
        "weather": {**weather, "lat": lat, "lon": lon},
        "breakdown": res["components"],
        "fallback": backups[0] if backups else None, "fallbacks": backups, "backup_meta": meta,
        "warnings": warnings, "notes": notes,
        "pin": {"leg1_date": d1.get("startDate"), "leg2_date": d2.get("startDate")},
        "next_last_known": nlk,
        "base_rate": base_rate,
        "cache": {"past_runs": runs, "past_runs2": runs2, "overlay": ov or None},
        "engine_inputs": {"trip": trip, "leg1": tel1, "leg2": tel2, "weather": weather, "now": de.iso(now)},
    }


# ================================================================ output
def pretty(r, leg1, leg2, station):
    med = de.minutes_between(de.parse_ts(r['leg1']['scheduled_arrival']), de.parse_ts(r['eta_p50']))
    l1, l2, b = r["leg1"], r["leg2"], r["breakdown"]
    bar = "#" * (r["score"] // 5) + "." * (20 - r["score"] // 5)
    out = [f"{leg1} {l1['name'] or ''} -> {leg2} {l2['name'] or ''} @ {station}",
           f"CHANCE {r['score']:>3}% [{bar}]  {r['verdict']}  (data confidence {r['confidence']:.2f})"]
    if r["reason"]:
        out.append(r["reason"])
    if r["margin_min"] is not None:
        tr = l1.get("trend_min_per_hr")
        out += [f"expected spare time {r['margin_min']} min after {b['required_transfer_min']:g} min to change",
                f"leg1 arrives ~{fmt_both(r['eta_p50'])} (bad case {fmt_both(r['eta_p90'])})",
                (f"leg1 LIVE delay {l1['live_delay_min']:g} min ({l1['delay_source']}"
                 f"{', trend %+.1f min/h' % tr if tr is not None else ''}, feed age "
                 f"{l1['feed_age_sec'] if l1['feed_age_sec'] is not None else 'n/a'}s) -> most likely ~{med:.0f} min late at {station}"
                 if l1["live_delay_min"] is not None else
                 f"leg1 NO LIVE DELAY - using typical delay at {station} from past runs: "
                 f"{l1['typical_delay_min'] if l1['typical_delay_min'] is not None else 'unknown'} min -> most likely ~{med:.0f} min late"),
                (f"leg2 {'DEPARTED' if l2['departed'] else 'leaves ~' + fmt_both(l2['predicted_departure'])}"
                 f" ({'live delay %g min' % l2['live_delay_min'] if l2['live_delay_min'] is not None else 'no live delay; assuming typical ' + str(l2['typical_delay_min'] if l2['typical_delay_min'] is not None else 0) + ' min'})"),
                f"runs on: leg1 {','.join(r['pair_check']['leg1_runs_on'] or ['?'])} | leg2 {','.join(r['pair_check']['leg2_runs_on'] or ['?'])} "
                f"| scheduled gap {r['pair_check']['scheduled_gap_min']} min",
                f"fog +{b['fog_penalty_min']} min (visibility {r['weather'].get('visibility_m')} m) | "
                f"uncertainty -{b['uncertainty_early_min']}/+{b['uncertainty_late_min']} min | "
                f"{b['past_runs_used']} past runs fitted"]
    if r.get("evidence"):
        out.append("evidence weights: " + ", ".join(f"{k} {int(v * 100)}%" for k, v in
                                                  sorted(r["evidence"].items(), key=lambda kv: -kv[1])))
    if r.get("base_rate"):
        br = r["base_rate"]
        out.append(f"track record: this exact connection worked on {br['made']} of the last {br['n']} days")
    for fb in r["fallbacks"]:
        out.append(f"backup: {fb['name']} ({fb['train_no']}) [{fb['feasibility']}] dep {fmt_both(fb['departure'])}"
                   f"{' arr ' + fmt_both(fb['arrival']) if fb.get('arrival') else ''}"
                   f"{' (running ' + format(fb['live_delay_min'], 'g') + ' min late)' if fb.get('live_delay_min') else ''} | chance {round(fb['probability'] * 100)}%")
    if not r["fallbacks"] and not r["backup_meta"].get("skipped"):
        out.append("backups: none found")
    out += [f"WARNING: {x}" for x in r["warnings"]] + [f"note: {x}" for x in r["notes"] if x]
    out.append(f"RailRadar calls used: {r.get('api_calls')}")
    out.append(f"pin these runs for monitoring: --leg1-date {r['pin']['leg1_date']} --leg2-date {r['pin']['leg2_date']}")
    return "\n".join(out)


def suggest(station, key, limit=60, after=None, before=None):
    """Timetable of trains that HALT at `station`, optionally only those between two clock times (IST)."""
    data = rr(f"/stations/{station.upper()}/trains", key)
    lo, hi = (after or "00:00"), (before or "23:59")
    rows = []
    for t in data.get("trains", []):
        st = t.get("stop") or {}
        if st.get("isHalt") is False:
            continue
        arr, dep = st.get("arrival") or "--:--", st.get("departure") or "--:--"
        when = arr if arr != "--:--" else dep
        if not (lo <= when <= hi or lo <= dep <= hi):
            continue
        tr = t["train"]
        rows.append((when, arr, dep, tr["number"], (tr.get("destination") or {}).get("code", ""),
                     ",".join(d[:2] for d in tr.get("runDays") or []) or "?", tr.get("name", "")))
    rows.sort()
    print(f"Trains halting at {station.upper()} between {lo} and {hi}: {len(rows)} (showing {min(limit, len(rows))})")
    print("ARR    DEP    NUMBER  TO     RUNS ON                  NAME")
    for _, a, d, n, dest, days, name in rows[:limit]:
        print(f"{a:<6} {d:<6} {n:<7} {dest:<6} {days:<24} {name}")
    print(f"\nPick leg1 (ARR time) and a leg2 (DEP time) 30-90 min later, then run:")
    print(f"  python live_score.py <leg1> <leg2> {station.upper()} --dest <final destination> --samples 14")


def iso_date(v):
    try:
        return Date.fromisoformat(v).isoformat() if len(v) == 10 else (_ for _ in ()).throw(ValueError)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{v[:30]}' is not a date in YYYY-MM-DD form (check for pasted text)")


def main():
    p = argparse.ArgumentParser(description="Fog Mode live connection scorer")
    p.add_argument("leg1", nargs="?"); p.add_argument("leg2", nargs="?"); p.add_argument("station", nargs="?")
    p.add_argument("--dest", help="final destination: must be on leg2 after the station"); p.add_argument("--origin", help="where you board leg1: must be on leg1 before the station"); p.add_argument("--lenient", action="store_true", help="warn instead of failing on a bad pair"); p.add_argument("--suggest", metavar="STATION")
    p.add_argument("--after", help="with --suggest: only trains at/after HH:MM"); p.add_argument("--before", help="with --suggest: only trains at/before HH:MM"); p.add_argument("--limit", type=int, default=60); p.add_argument("--leg1-date", type=iso_date); p.add_argument("--leg2-date", type=iso_date)
    p.add_argument("--transfer", type=float, default=10.0); p.add_argument("--variance", type=float, default=3.0)
    p.add_argument("--max-gap-hr", type=float, default=12.0, help="refuse pairs whose scheduled gap is longer")
    p.add_argument("--authoritative", action="store_true", help="bypass RailRadar cache (use when the train is near)")
    p.add_argument("--probe-overlay", action="store_true", help="print the raw delay-overlay response and exit")
    p.add_argument("--samples", type=int, default=0, help="past days to learn from (2 API calls per day: both trains)")
    p.add_argument("--params", help="JSON written by calibrate.py fit")
    p.add_argument("--log", help="append engine inputs to this .jsonl (for calibrate.py)")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    try:
        if a.suggest:
            return suggest(a.suggest, load_key(), a.limit, a.after, a.before)
        if not (a.leg1 and a.leg2 and a.station):
            p.error("need: leg1 leg2 station  (or --suggest STATION)")
        if a.probe_overlay:       # verify the day-of-week encoding yourself before trusting it
            print(json.dumps(fetch_overlay(load_key(), [(a.leg1, a.station.upper()), (a.leg2, a.station.upper())],
                                           [a.leg1, a.leg2], [a.leg1_date, a.leg2_date]), indent=2))
            return
        r = live_connection_score(a.leg1, a.leg2, a.station, dest=a.dest, leg1_date=a.leg1_date,
                                  leg2_date=a.leg2_date, transfer_min=a.transfer, variance_min=a.variance,
                                  sample_days=a.samples, authoritative=a.authoritative, max_gap_hr=a.max_gap_hr, origin=a.origin, strict=not a.lenient,
                                  params=json.loads(Path(a.params).read_text()) if a.params else None)
    except ApiError as e:
        raise SystemExit(f"error: {e}")
    if a.log:
        with open(a.log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"leg1": a.leg1, "leg2": a.leg2, "station": a.station.upper(), "pin": r["pin"],
                                "probability": r["catch_probability"], "inputs": r["engine_inputs"],
                                "made": None}) + "\n")
    out = {k: v for k, v in r.items() if k != "cache"} if not a.json else r
    print(json.dumps(out, indent=2, default=str) if a.json else pretty(r, a.leg1, a.leg2, a.station))


if __name__ == "__main__":
    main()