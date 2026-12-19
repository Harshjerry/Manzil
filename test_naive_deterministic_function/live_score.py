#!/usr/bin/env python3
"""Fog Mode - LIVE connection scorer (same-station & cross-station < 25 km, no AWS).

Evidence: RailRadar live status of BOTH trains (+ trend), RailRadar overlay/delay stats, past-run
fits (--samples), Open-Meteo visibility, and for cross-station transfers (< 25 km):
  1. Cab / road (Google Routes TRAFFIC_AWARE -> Geoapify drive/traffic -> road-distance estimate)
  2. Metro / rail transit (Google Routes TRANSIT -> Geoapify subway+transit -> --transfer-config JSON)
  3. Connecting trains (live RailRadar /trains/between/{arr_station}/{dep_station})

Setup:  .env with RAIL_RADAR_API_KEY=... (optional: GOOGLE_MAPS_API_KEY=... or GEOAPIFY_API_KEY=...)
Run:    python live_score.py --suggest BPL
        python live_score.py 12002 12919 BPL --leg1-date 2026-12-17 --samples 14
        python live_score.py 22469 22439 NZM:NDLS --origin GWL --dest JAT --check-arr-backups
        python live_score.py 22469 22439 --arr-station NZM --dep-station NDLS --dest JAT --transfer-config t.json
"""
from __future__ import annotations

import argparse, json, math, os, random, re, threading, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path

import decision_engine as de

RR_BASE = "https://api.railradar.in/v1"
OM_BASE = "https://api.open-meteo.com/v1/forecast"
GOOGLE_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
GEOAPIFY_ROUTING_URL = "https://api.geoapify.com/v1/routing"
GEOAPIFY_PLACES_URL = "https://api.geoapify.com/v2/places"
IST = timezone(timedelta(hours=5, minutes=30))
MAX_BACKUP_WINDOW_HR = 12.0
MAX_TRANSFER_KM = 25.0
RETRYABLE = {429, 500, 502, 503, 504}
SEEN = {"arrived", "at-station", "departed"}
WMO_FOG = {45: 400.0, 48: 150.0}
KEY_NAMES = ("RAIL_RADAR_API_KEY", "RAILRADAR_API_KEY")
MAPS_KEY_NAMES = ("GOOGLE_MAPS_API_KEY", "MAPS_API_KEY", "GOOGLE_ROUTES_API_KEY")
GEOAPIFY_KEY_NAMES = ("GEOAPIFY_API_KEY",)


class ApiError(Exception):
    pass


# ================================================================ http
CALLS = {"n": 0}
_CALLS_LOCK = threading.Lock()


def _bump_calls():
    with _CALLS_LOCK:
        CALLS["n"] += 1


def http_json(url, headers=None, timeout=8.0, retries=2, body=None):
    hdrs = {"Accept": "application/json", "User-Agent": "fog-mode/0.8", **(headers or {})}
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


def _load_env_key(names):
    for n in names:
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
                    if k.strip() in names and v:
                        return v
    return ""


def load_key(): return _load_env_key(KEY_NAMES)
def load_maps_key(): return _load_env_key(MAPS_KEY_NAMES)
def load_geoapify_key(): return _load_env_key(GEOAPIFY_KEY_NAMES)


def rr(path, key, **params):
    if not key:
        raise ApiError("API key not found: put RAIL_RADAR_API_KEY=your_key in .env")
    _bump_calls()
    q = {k: ("true" if v is True else "false" if v is False else v) for k, v in params.items() if v is not None}
    body = http_json(f"{RR_BASE}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else ""),
                     {"Authorization": f"Bearer {key}"})
    if not body.get("success", True):
        raise ApiError(str((body.get("error") or {}).get("message", "unknown error")))
    return body["data"]


def rr_post(path, key, payload):
    if not key:
        raise ApiError("API key not found: put RAIL_RADAR_API_KEY=your_key in .env")
    _bump_calls()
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


def parse_station_pair(station=None, arr_station=None, dep_station=None):
    if arr_station or dep_station:
        a = (arr_station or dep_station or "").strip().upper()
        d = (dep_station or arr_station or "").strip().upper()
        if not a or not d:
            raise ApiError("invalid station pair")
        return a, d
    raw = str(station or "").strip().upper()
    for sep in ("->", ":", "-"):
        if sep in raw:
            parts = [x.strip() for x in raw.split(sep, 1)]
            if len(parts) == 2 and parts[0] and parts[1]:
                return parts[0], parts[1]
    if not raw:
        raise ApiError("need a transfer station (e.g. BPL or NZM:NDLS)")
    return raw, raw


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
        v = safe_float(stop.get("delayDeparture"))
    return v


def norm_platform(p):
    if p is None:
        return None
    s = re.sub(r"^(?:PLAT(?:FORM)?|PF)\s*", "", str(p).strip().upper())
    return None if not s or s in {"0", "-", "--", "TBA", "TBD", "?", "NA", "N/A", "NONE"} else s


def platform_walk_adjustment(p1, p2):
    """Same-station transfer adjustment: (extra mean walk min, extra walk sigma min, note)."""
    if not p1 or not p2:
        return 2.0, 1.5, "platform unknown (+2m walk, +1.5m uncertainty)"
    if p1 == p2:
        return 0.0, 0.0, None
    m1, m2 = re.match(r"^(\d+)", p1), re.match(r"^(\d+)", p2)
    if m1 and m2 and abs(int(m1.group(1)) - int(m2.group(1))) >= 4:
        return 6.0, 1.0, f"far platform change PF {p1} -> PF {p2} (+6m walk)"
    return 4.0, 0.5, f"platform change PF {p1} -> PF {p2} (+4m walk)"


def station_exit_entry_buffer(p, base_min):
    """Cross-station single-end buffer (never subtracts platform numbers across two different stations)."""
    if not p:
        return base_min + 1.5, f"platform unknown (+1.5m buffer)"
    m = re.match(r"^(\d+)", p)
    if m and int(m.group(1)) >= 10:
        return base_min + 2.0, f"large terminal PF {p} (+2m walk)"
    return base_min, None


def fmt_both(ts):
    return "n/a" if not ts else de.parse_ts(ts).astimezone(IST).strftime("%Y-%m-%d %H:%M IST")


# ================================================================ run selection
def fetch_leg1(key, leg1, station, date, now, auth=None):
    p = dict(haltsOnly=True, includeCoordinates=True, authoritative=True if auth else None)
    d = rr(f"/trains/{leg1}/live", key, date=date, **p)
    if date or "CANCELLED" in exception_types(d):
        return d
    stop = find_stop(d, station)
    if is_valid_halt(stop, "arrival") and status_of(stop) != "departed":
        return d
    run_days = {str(x).lower() for x in (d.get("train") or {}).get("runDays") or []}
    base = Date.fromisoformat(str(d.get("startDate") or now.astimezone(IST).date())[:10])
    for off in (-1, 1, 2, 3, 4, 5, 6):
        cand = base + timedelta(days=off)
        if run_days and DAYS[cand.weekday()] not in run_days:
            continue
        try:
            d2 = rr(f"/trains/{leg1}/live", key, date=cand.isoformat(), **p)
        except ApiError:
            continue
        s2 = find_stop(d2, station)
        if is_valid_halt(s2, "arrival") and status_of(s2) != "departed":
            return d2
    return d


def fetch_leg2(key, leg2, station, date, leg1_arr, auth=None):
    p = dict(haltsOnly=True, includeCoordinates=True, authoritative=True if auth else None)
    if date:
        return rr(f"/trains/{leg2}/live", key, date=date, **p)
    probe = rr(f"/trains/{leg2}/live", key, **p)
    stop = find_stop(probe, station)
    validate_stop("leg2", leg2, station, stop, "departure")
    day_off = int(stop.get("departureDay") or 1) - 1
    tod = de.parse_ts(stop["scheduledDeparture"]).astimezone(IST).time()
    run_days = {str(x).lower() for x in (probe.get("train") or {}).get("runDays") or []}
    for off in range(8):
        dep_day = leg1_arr.astimezone(IST).date() + timedelta(days=off)
        if datetime.combine(dep_day, tod, IST) < leg1_arr:
            continue
        start_d = dep_day - timedelta(days=day_off)
        start = start_d.isoformat()
        if start == str(probe.get("startDate")):
            return probe
        if run_days and DAYS[start_d.weekday()] not in run_days:
            continue
        try:
            return rr(f"/trains/{leg2}/live", key, date=start, **p)
        except ApiError:
            continue
    raise ApiError(f"no run of train {leg2} at {station} within a week; pass --leg2-date")


# ================================================================ pair sanity
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def check_pair(d1, d2, leg1, leg2, arr_station, dep_station, i1, i2, s_arr, s_dep, min_need,
               origin, dest, strict=True):
    errs, warns = [], []
    t1, t2 = d1.get("train") or {}, d2.get("train") or {}
    r1, r2 = [str(x).lower() for x in t1.get("runDays") or []], [str(x).lower() for x in t2.get("runDays") or []]
    info = {"leg1_runs_on": r1 or None, "leg2_runs_on": r2 or None}
    if str(leg1) == str(leg2):
        errs.append("leg1 and leg2 are the same train")
    for tag, d, rd in (("leg1", d1, r1), ("leg2", d2, r2)):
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
        errs.append(f"leg1 {leg1} does not halt at {origin.upper()} before {arr_station}")
    if dest and dest.upper() not in after2:
        errs.append(f"leg2 {leg2} does not halt at {dest.upper()} after {dep_station} "
                    f"(it goes on to {(t2.get('destination') or {}).get('code') or after2[-1:] or 'its terminus'})")
    src1 = str((t1.get("source") or {}).get("code") or "").upper()
    if src1 and src1 in after2 and not (origin and origin.upper() != src1):
        warns.append(f"leg2 heads back towards {src1}, where leg1 started - check the direction")
    if arr_station != dep_station:
        after1 = [code(s) for s in route1[i1 + 1:]]
        before2 = [code(s) for s in route2[:i2]]
        if dep_station in after1:
            warns.append(f"leg1 {leg1} continues directly to {dep_station} after {arr_station}; cross-station hop may be unnecessary")
        if arr_station in before2:
            warns.append(f"leg2 {leg2} also halts at {arr_station} before {dep_station}; same-station transfer may be possible")
    gap = de.minutes_between(s_arr, s_dep)
    info["scheduled_gap_min"] = round(gap)
    if gap < min_need:
        warns.append(f"scheduled gap {gap:.0f} min is shorter than the ~{min_need:.0f} min transfer time: impossible even if on time")
    if errs:
        if strict:
            raise ApiError("not a sensible pair: " + "; ".join(errs) + " (use --lenient to only warn)")
        warns += errs
    return info, warns


# ================================================================ real-time signals
def last_observed_halt(route, idx):
    for i in range(idx - 1, -1, -1):
        s = route[i]
        if s.get("isHalt") is not False and status_of(s) == "departed" and observed_delay(s, "departure") is not None:
            return i, s
    return None, None


def observed_trend(route, idx):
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
            if prev >= 15 and live <= 0:
                zs = int(cache.get("zero_streak", 0)) + 1
                if zs <= 1:
                    delay, cap = prev, 0.75
                    notes.append(f"single-tick jump to {live:g}m damped (holding {prev:g}m)")
            elif live - prev > 60 and age(cache) <= 600:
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
    body = {"pairs": [{"train": str(t), "station": st} for t, st in pairs], "trains": [str(t) for t in trains]}
    if dates:
        body["dates"] = sorted({str(x) for x in dates if x})
    return rr_post("/journeys/overlay", key, body)


def pick_row(ov, train, station, dow):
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
    for r in (ov or {}).get("reliability") or []:
        if str(r.get("train")) == str(train):
            n = max(safe_float(r.get("samples"), 0.0) or 0.0, 0.0)
            shrunk = lambda rate: ((safe_float(rate, 0.0) or 0.0) * n + prior * strength) / (n + strength)
            return clamp(shrunk(r.get("cancelRate")) + 0.5 * shrunk(r.get("divertRate")), 0.0, 0.2)
    return 0.0


def recent_runs(key, train, start_date, days, notes):
    base = Date.fromisoformat(str(start_date)[:10])
    backs = list(range(1, min(days, 30) + 1))
    rate_limited = threading.Event()

    def fetch_one(back):
        if rate_limited.is_set():
            return None
        try:
            d = rr(f"/trains/{train}/live", key, date=(base - timedelta(days=back)).isoformat(), haltsOnly=True)
        except ApiError as e:
            if "429" in str(e):
                rate_limited.set()
            return None
        row = {}
        for s in d.get("route") or []:
            if s.get("isHalt") is False:
                continue
            a, dp = observed_delay(s, "arrival"), observed_delay(s, "departure")
            if a is not None or dp is not None:
                row[str(s.get("stationCode", "")).upper()] = (a, dp)
        if row:
            row["__k__"] = back
            return row
        return None

    with ThreadPoolExecutor(max_workers=2) as ex:
        runs = [r for r in ex.map(fetch_one, backs) if r]
    if rate_limited.is_set():
        notes.append("rate limited while fetching past runs; using what was collected")
    return sorted(runs, key=lambda r: r["__k__"])


def pair_base_rate(runs1, runs2, arr_station, dep_station=None, gap_min=0.0, walk=10.0):
    dep_station = dep_station or arr_station
    m2 = {r["__k__"]: r for r in runs2 or []}
    n = made = 0
    for r1 in runs1 or []:
        r2 = m2.get(r1["__k__"])
        if not r2 or arr_station not in r1 or dep_station not in r2:
            continue
        a, b = r1[arr_station][0], r2[dep_station][1]
        if a is None or b is None:
            continue
        n += 1
        made += (gap_min + b - a) >= walk
    return {"p": round((made + 1) / (n + 2), 3), "n": n, "made": made}


def empirical_fit(runs, anchor, station, x_now):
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


# ================================================================ weather & coords
def _extract_lat_lon(obj):
    if not isinstance(obj, dict):
        return None, None
    lat = safe_float(first(obj, ["lat", "latitude"]))
    lon = safe_float(first(obj, ["lng", "lon", "longitude"]))
    if lat is not None and lon is not None and (abs(lat) > 0.1 or abs(lon) > 0.1):
        return lat, lon
    for sub_k in ("station", "coordinates", "location"):
        sub = obj.get(sub_k)
        if isinstance(sub, dict):
            la, lo = _extract_lat_lon(sub)
            if la is not None and lo is not None:
                return la, lo
    return None, None


def station_coords(key, station, stop, notes, override=None):
    if override and None not in override:
        return float(override[0]), float(override[1])
    lat, lon = _extract_lat_lon(stop)
    if lat is not None and lon is not None:
        return lat, lon
    try:
        st = rr(f"/stations/{station}/trains", key).get("station") or {}
        lat, lon = _extract_lat_lon(st)
        if lat is not None and lon is not None:
            return lat, lon
    except Exception as e:
        notes.append(f"no coordinates for {station} ({e})")
        return None, None
    notes.append(f"no coordinates for {station}")
    return None, None


def fetch_weather_hourly(lat, lon):
    q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "hourly": "visibility,weather_code",
                                "past_days": 1, "forecast_days": 3, "timezone": "UTC"})
    return http_json(f"{OM_BASE}?{q}")["hourly"]


def fetch_visibility(lat, lon, when, *, now, hourly_data=None):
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


# ================================================================ cross-station options
def _parse_google_duration_min(s):
    if not s or not str(s).endswith("s"):
        return None
    return float(str(s)[:-1]) / 60.0


def fetch_google_route(lat1, lon1, lat2, lon2, depart_dt, now, api_key, mode="DRIVE"):
    """Google Routes API v2 adapter (verify API enablement & field masks in Cloud Console)."""
    body = {
        "origin": {"location": {"latLng": {"latitude": lat1, "longitude": lon1}}},
        "destination": {"location": {"latLng": {"latitude": lat2, "longitude": lon2}}},
        "travelMode": mode,
    }
    if mode == "DRIVE":
        mask = "routes.duration,routes.staticDuration,routes.distanceMeters"
        body["routingPreference"] = "TRAFFIC_AWARE"
        if depart_dt and depart_dt > now + timedelta(minutes=3):
            body["departureTime"] = depart_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif mode == "TRANSIT":
        mask = ("routes.duration,routes.distanceMeters,routes.legs.steps.staticDuration,"
                "routes.legs.steps.travelMode,routes.legs.steps.transitDetails")
        body["transitPreferences"] = {"allowedTravelModes": ["SUBWAY", "LIGHT_RAIL", "TRAIN"]}
        if depart_dt and depart_dt > now + timedelta(minutes=2):
            body["departureTime"] = depart_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        mask = "routes.duration,routes.distanceMeters"
    hdrs = {"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": mask}
    resp = http_json(GOOGLE_ROUTES_URL, headers=hdrs, body=body)
    routes = resp.get("routes") or []
    return routes[0] if routes else None


def estimate_cab_option(dist_km, depart_dt, exit_min, entry_min):
    """Transparent road-distance fallback when no live traffic API key/config is provided."""
    circuity = 1.45 if dist_km < 3.0 else (1.35 if dist_km < 12.0 else 1.28)
    road_km = max(dist_km * circuity, 1.0)
    hr = depart_dt.astimezone(IST).hour
    peak = 8 <= hr <= 11 or 17 <= hr <= 21
    speed_kmh = (19.0 if dist_km < 4.0 else 22.5) if peak else (24.0 if dist_km < 4.0 else 29.0)
    return {"mode": "cab", "available": True, "source": "estimated", "provider": "haversine-estimate",
            "distance_km": round(road_km, 1), "drive_min": round(max(road_km / speed_kmh * 60.0, 4.0), 1),
            "exit_min": exit_min, "pickup_wait_min": 7.0, "entry_min": entry_min}


def _parse_clock_or_iso(val, day):
    if not val:
        return None
    s = str(val).strip()
    if "T" in s or ("-" in s and ":" in s and len(s) >= 16):
        try:
            return de.parse_ts(s).astimezone(IST)
        except Exception:
            pass
    m = re.match(r"^\s*(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    return datetime(day.year, day.month, day.day, int(m.group(1)), int(m.group(2)), tzinfo=IST)


def fetch_connecting_trains(key, arr_station, dep_station, s_arr, s_dep, earliest, latest,
                            walk_arr, walk_dep, notes):
    """Uses RailRadar /trains/between/{arr_station}/{dep_station} with live=True."""
    cands, seen = [], set()
    day = earliest.astimezone(IST).date()
    while day <= latest.astimezone(IST).date():
        try:
            try:
                data = rr(f"/trains/between/{arr_station}/{dep_station}", key, date=day.isoformat(), live=True)
            except ApiError:
                data = rr(f"/trains/between/{arr_station}/{dep_station}", key, date=day.isoformat())
        except ApiError as e:
            notes.append(f"connecting train lookup {arr_station}->{dep_station} on {day} failed ({e})")
            data = {}
        for t in data.get("trains") or []:
            tr = t.get("train") or {}
            no = str(tr.get("number") or "")
            dep = _parse_clock_or_iso((t.get("from") or {}).get("departure"), day)
            arr = _parse_clock_or_iso((t.get("to") or {}).get("arrival"), day)
            if not no or not dep or not arr:
                continue
            if arr < dep:
                arr += timedelta(days=1)
            k = (no, dep.isoformat())
            if k in seen:
                continue
            lv = t.get("live") or {}
            ltype = str(lv.get("type", "")).lower()
            if ltype == "departed" or "cancel" in ltype:
                continue
            late = safe_float(lv.get("delayMinutes"))
            dep_eff = dep + timedelta(minutes=max(late or 0.0, 0.0))
            if dep_eff < earliest or dep > latest:
                continue
            seen.add(k)
            cands.append({
                "train_no": no, "name": tr.get("name") or no,
                "departure": de.iso(dep), "arrival": de.iso(arr),
                "gap_1c": de.minutes_between(s_arr, dep),
                "gap_c2": de.minutes_between(arr, s_dep),
                "ride_min": max(de.minutes_between(dep, arr), 5.0),
                "delay_min": max(late or 0.0, 0.0),
                "delay_is_live": late is not None,
            })
        day += timedelta(days=1)
    cands.sort(key=lambda c: (c["gap_1c"] + c["delay_min"], -c["gap_c2"]))
    if not cands:
        return {"mode": "connecting_train", "available": False, "source": "railradar",
                "provider": "railradar", "reason": f"no connecting trains {arr_station}->{dep_station} in window"}
    return {"mode": "connecting_train", "available": True, "source": "railradar",
            "provider": "railradar", "walk_arr_min": walk_arr, "walk_dep_min": walk_dep,
            "trains": cands[:12]}


def _parse_transit_route(r, dm, exit_min, entry_min):
    steps = ((r.get("legs") or [{}])[0]).get("steps") or []
    tsteps = [st for st in steps if str(st.get("travelMode", "")).upper() == "TRANSIT"]
    if not tsteps:
        return None
    veh_types = [(((st.get("transitDetails") or {}).get("transitLine") or {}).get("vehicle") or {}).get("type", "").upper()
                 for st in tsteps]
    # Skip if Google only returned long-distance railway trains (covered by connecting_train).
    if veh_types and all(v in {"HEAVY_RAIL", "LONG_DISTANCE_TRAIN", "HIGH_SPEED_TRAIN"} for v in veh_types if v):
        return None
    lines = [((st.get("transitDetails") or {}).get("transitLine") or {}).get("nameShort")
             or ((st.get("transitDetails") or {}).get("transitLine") or {}).get("name")
             for st in tsteps]
    inter = max(len(tsteps) - 1, 0)
    in_veh = sum(_parse_google_duration_min(st.get("staticDuration")) or 0.0 for st in tsteps)
    first_t = next((i for i, st in enumerate(steps) if str(st.get("travelMode", "")).upper() == "TRANSIT"), 0)
    last_t = max(i for i, st in enumerate(steps) if str(st.get("travelMode", "")).upper() == "TRANSIT")
    w_before = sum(_parse_google_duration_min(st.get("staticDuration")) or 0.0 for st in steps[:first_t])
    w_after = sum(_parse_google_duration_min(st.get("staticDuration")) or 0.0 for st in steps[last_t + 1:])
    w_mid = sum(_parse_google_duration_min(st.get("staticDuration")) or 0.0
                for st in steps[first_t + 1:last_t] if str(st.get("travelMode", "")).upper() != "TRANSIT")
    if in_veh > 0:
        ride_min = max(in_veh, 2.0)
        walk_in = max(w_before, exit_min * 0.6)
        walk_out = max(w_after, entry_min * 0.7)
        inter_min = max(w_mid, 4.0 * inter)
    else:
        ride_min = max(dm - 3.0 - 4.0 * inter - 4.0, 2.0)
        walk_in = max(exit_min * 0.5, 3.0)
        walk_out = max(entry_min * 0.6, 4.0)
        inter_min = 4.0 * inter
    return {"mode": "metro", "available": True, "source": "live_transit",
            "provider": "google_routes",
            "line": " -> ".join(x for x in lines if x) or None,
            "ride_min": round(ride_min, 1), "headway_min": 6.0,
            "interchanges": inter, "interchange_min": round(inter_min, 1),
            "walk_to_metro_min": round(walk_in, 1),
            "security_min": 4.0, "walk_to_leg2_min": round(walk_out, 1)}


def fetch_geoapify_route(lat1, lon1, lat2, lon2, api_key, mode="drive", traffic="approximated"):
    q = {"waypoints": f"{lat1},{lon1}|{lat2},{lon2}", "mode": mode, "apiKey": api_key}
    if mode == "drive" and traffic:
        q["traffic"] = traffic
    resp = http_json(f"{GEOAPIFY_ROUTING_URL}?{urllib.parse.urlencode(q)}")
    feats = resp.get("features") or []
    return feats[0].get("properties") if feats else None


def fetch_geoapify_nearest_metro(lat, lon, api_key, radius_m=1500):
    q = {"categories": "public_transport.subway", "filter": f"circle:{lon},{lat},{radius_m}",
         "bias": f"proximity:{lon},{lat}", "limit": 1, "apiKey": api_key}
    resp = http_json(f"{GEOAPIFY_PLACES_URL}?{urllib.parse.urlencode(q)}")
    feats = resp.get("features") or []
    if not feats:
        return None
    f = feats[0]
    props = f.get("properties") or {}
    coords = (f.get("geometry") or {}).get("coordinates") or []
    if len(coords) < 2:
        return None
    return {
        "name": props.get("name") or "Metro",
        "lon": float(coords[0]), "lat": float(coords[1]),
        "dist_m": safe_float(props.get("distance"), 400.0) or 400.0,
    }


def _parse_geoapify_metro(props, d1_m, d2_m, exit_min, entry_min):
    steps = ((props.get("legs") or [{}])[0]).get("steps") or []
    metro_idx, lines = [], []
    for idx, st in enumerate(steps):
        txt = str((st.get("instruction") or {}).get("text") or "").strip()
        m = re.match(r"^Take\s+(?:the\s+)?(.+?)(?:\s+toward\b|\s*\(|$)", txt, re.I)
        if not m:
            continue
        line = m.group(1).strip()
        if any(w in line.lower() for w in ("line", "metro", "subway", "rail", "express", "rapid", "mono", "tram")):
            metro_idx.append(idx)
            lines.append(line)
    if not metro_idx:
        return None
    ride_min = sum(float(steps[i].get("time") or 0.0) for i in metro_idx) / 60.0
    if ride_min < 2.0:
        return None
    inter = max(len(metro_idx) - 1, 0)
    inter_sec = sum(float(steps[i].get("time") or 0.0)
                    for i in range(metro_idx[0] + 1, metro_idx[-1]) if i not in metro_idx)
    inter_min = max(inter_sec / 60.0, 4.0 * inter) if inter else 0.0
    return {
        "mode": "metro", "available": True, "source": "approximated_transit",
        "provider": "geoapify", "line": " -> ".join(lines),
        "ride_min": round(ride_min, 1), "headway_min": 6.0,
        "interchanges": inter, "interchange_min": round(inter_min, 1),
        "walk_to_metro_min": round(exit_min * 0.6 + d1_m / 75.0, 1),
        "security_min": 4.0,
        "walk_to_leg2_min": round(entry_min * 0.7 + d2_m / 75.0, 1),
    }


def build_cross_station_options(key, arr_station, dep_station, lat1, lon1, lat2, lon2, dist_km,
                                s_arr, s_dep, now, p1, p2, notes, *,
                                maps_key=None, geoapify_key=None, transfer_config=None, fetch_rail=True,
                                est_delay1=0.0, est_delay2=0.0):
    """Build cab, metro, and connecting_train option dicts."""
    cfg = transfer_config or {}
    exit_min, n1 = station_exit_entry_buffer(p1, 7.0)
    entry_min, n2 = station_exit_entry_buffer(p2, 8.0)
    if n1:
        notes.append(f"{arr_station}: {n1}")
    if n2:
        notes.append(f"{dep_station}: {n2}")
    depart_dt = max(now, s_arr + timedelta(minutes=max(float(est_delay1 or 0.0), 0.0)))

    def build_cab():
        c = cfg.get("cab")
        if c:
            if c.get("available") is False:
                return {"mode": "cab", "available": False, "source": "config",
                        "reason": c.get("reason") or "disabled in transfer config"}
            return {"mode": "cab", "available": True,
                    "source": c.get("source", "live_traffic"), "provider": c.get("provider", "config"),
                    "distance_km": c.get("distance_km", round(dist_km * 1.3, 1)),
                    "drive_min": float(c["drive_min"]),
                    "exit_min": float(c.get("exit_min", exit_min)),
                    "pickup_wait_min": float(c.get("pickup_wait_min", 6.0)),
                    "entry_min": float(c.get("entry_min", entry_min)),
                    "traffic_ratio": c.get("traffic_ratio")}
        if maps_key and None not in (lat1, lon1, lat2, lon2):
            try:
                r = fetch_google_route(lat1, lon1, lat2, lon2, depart_dt, now, maps_key, "DRIVE")
                dm = _parse_google_duration_min((r or {}).get("duration"))
                if dm is not None:
                    sdm = _parse_google_duration_min((r or {}).get("staticDuration"))
                    tr_ratio = round(dm / sdm, 2) if sdm and sdm > 0 else None
                    return {"mode": "cab", "available": True, "source": "live_traffic",
                            "provider": "google_routes",
                            "distance_km": round(float(r.get("distanceMeters", 0)) / 1000.0, 1) or None,
                            "drive_min": round(dm, 1), "traffic_ratio": tr_ratio,
                            "exit_min": exit_min, "pickup_wait_min": 6.0, "entry_min": entry_min}
            except ApiError as e:
                notes.append(f"Google live traffic API failed ({e}); falling back")
        if geoapify_key and None not in (lat1, lon1, lat2, lon2):
            try:
                p = fetch_geoapify_route(lat1, lon1, lat2, lon2, geoapify_key, mode="drive", traffic="approximated")
                if p and p.get("time") is not None:
                    return {"mode": "cab", "available": True, "source": "approximated_traffic",
                            "provider": "geoapify",
                            "distance_km": round(float(p.get("distance", 0.0)) / 1000.0, 1) or None,
                            "drive_min": round(float(p["time"]) / 60.0, 1),
                            "exit_min": exit_min, "pickup_wait_min": 6.0, "entry_min": entry_min}
            except ApiError as e:
                notes.append(f"Geoapify routing failed ({e}); using road-distance estimate for cab")
        elif not maps_key:
            notes.append("no GOOGLE_MAPS_API_KEY or GEOAPIFY_API_KEY set; cab time is a road-distance estimate")
        return estimate_cab_option(dist_km, depart_dt, exit_min, entry_min)

    def build_metro():
        m = cfg.get("metro")
        if m is not None:
            if m.get("available") is False:
                return {"mode": "metro", "available": False, "source": "config",
                        "reason": m.get("reason") or "disabled in transfer config"}
            return {"mode": "metro", "available": True,
                    "source": m.get("source", "schedule"), "provider": m.get("provider", "config"),
                    "line": m.get("line"), "ride_min": float(m["ride_min"]),
                    "headway_min": float(m.get("headway_min", 7.0)),
                    "interchanges": int(m.get("interchanges", 0)),
                    "interchange_min": float(m.get("interchange_min", 5.0 * int(m.get("interchanges", 0)))),
                    "walk_to_metro_min": float(m.get("walk_to_metro_min", exit_min)),
                    "security_min": float(m.get("security_min", 5.0)),
                    "walk_to_leg2_min": float(m.get("walk_to_leg2_min", entry_min))}
        if maps_key and None not in (lat1, lon1, lat2, lon2):
            try:
                r = fetch_google_route(lat1, lon1, lat2, lon2, depart_dt, now, maps_key, "TRANSIT")
                dm = _parse_google_duration_min((r or {}).get("duration"))
                if dm is not None:
                    parsed = _parse_transit_route(r, dm, exit_min, entry_min)
                    if parsed:
                        return parsed
            except ApiError as e:
                notes.append(f"Google transit lookup failed ({e}); falling back")
        if geoapify_key and None not in (lat1, lon1, lat2, lon2):
            try:
                with ThreadPoolExecutor(max_workers=2) as mx:
                    f_m1 = mx.submit(fetch_geoapify_nearest_metro, lat1, lon1, geoapify_key)
                    f_m2 = mx.submit(fetch_geoapify_nearest_metro, lat2, lon2, geoapify_key)
                    m1, m2 = f_m1.result(), f_m2.result()
                if not m1 or not m2:
                    return {"mode": "metro", "available": False, "source": "geoapify", "provider": "geoapify",
                            "reason": f"no metro station within 1.5 km of {arr_station if not m1 else dep_station}"}
                if m1["name"] == m2["name"]:
                    return {"mode": "metro", "available": False, "source": "geoapify", "provider": "geoapify",
                            "reason": "both stations share nearest metro stop"}
                props = fetch_geoapify_route(m1["lat"], m1["lon"], m2["lat"], m2["lon"],
                                             geoapify_key, mode="approximated_transit")
                parsed = _parse_geoapify_metro(props, m1["dist_m"], m2["dist_m"], exit_min, entry_min) if props else None
                if parsed:
                    return parsed
                return {"mode": "metro", "available": False, "source": "geoapify", "provider": "geoapify",
                        "reason": f"no metro route mapped between {m1['name']} and {m2['name']}"}
            except ApiError as e:
                notes.append(f"Geoapify metro lookup failed ({e}); metro skipped")
        return {"mode": "metro", "available": False, "source": "unavailable",
                "reason": "no metro/transit data (set GEOAPIFY_API_KEY / GOOGLE_MAPS_API_KEY or --transfer-config)"}

    def build_train():
        tcfg = cfg.get("connecting_train")
        if tcfg is not None:
            if tcfg.get("available") is False:
                return {"mode": "connecting_train", "available": False, "source": "config",
                        "reason": tcfg.get("reason") or "disabled in transfer config"}
            if "trains" in tcfg:
                return {"mode": "connecting_train", "available": True,
                        "source": tcfg.get("source", "config"), "provider": tcfg.get("provider", "config"),
                        "walk_arr_min": float(tcfg.get("walk_arr_min", exit_min)),
                        "walk_dep_min": float(tcfg.get("walk_dep_min", entry_min)),
                        "trains": tcfg["trains"]}
        if not fetch_rail:
            return {"mode": "connecting_train", "available": False, "source": "skipped"}
        earliest = max(now - timedelta(minutes=10), s_arr - timedelta(minutes=15))
        latest = max(s_dep + timedelta(hours=2), s_dep + timedelta(minutes=max(float(est_delay2 or 0.0), 0.0) + 60.0))
        return fetch_connecting_trains(key, arr_station, dep_station, s_arr, s_dep,
                                       earliest, latest, exit_min, entry_min, notes)

    with ThreadPoolExecutor(max_workers=3) as ex:
        fc = ex.submit(build_cab)
        fm = ex.submit(build_metro)
        ft = ex.submit(build_train)
        return [fc.result(), fm.result(), ft.result()]


# ================================================================ backups
def fetch_backups(key, board_station, dest, leg2_no, s_arr, A, earliest, latest, walk, walk_sd, notes,
                  *, transfer_opt=None, vis=None, horizon_hr=1.0, tag=""):
    meta = {"station": board_station, "dest": dest, "window_hr": MAX_BACKUP_WINDOW_HR, "raw_trains_seen": 0}
    if not dest:
        return [], meta
    found, seen = [], {str(leg2_no)}
    day = earliest.astimezone(IST).date()
    while day <= latest.astimezone(IST).date():
        try:
            try:
                data = rr(f"/trains/between/{board_station}/{dest}", key, date=day.isoformat(), live=True)
            except ApiError:
                data = rr(f"/trains/between/{board_station}/{dest}", key, date=day.isoformat())
        except ApiError as e:
            notes.append(f"backup lookup {board_station}->{dest} on {day} failed ({e})")
            data = {}
        trains = data.get("trains") or []
        meta["raw_trains_seen"] += len(trains)
        for t in trains:
            tr = t.get("train") or {}
            no = str(tr.get("number") or "")
            dep = _parse_clock_or_iso((t.get("from") or {}).get("departure"), day)
            if not no or not dep or no in seen:
                continue
            if dep < earliest or dep > latest:
                continue
            lv = t.get("live") or {}
            if str(lv.get("type", "")).lower() == "departed":
                continue
            late = safe_float(lv.get("delayMinutes"))
            seen.add(no)
            arr = _parse_clock_or_iso((t.get("to") or {}).get("arrival"), day)
            if arr and arr < dep:
                arr += timedelta(days=1)
            gap_bk = de.minutes_between(s_arr, dep)
            b_exact = {"exact": max(late or 0.0, 0.0)}
            if transfer_opt and transfer_opt.get("mode") in ("cab", "metro"):
                p_bk = de.p_connect_continuous(A, b_exact, gap_bk, transfer_opt["t_mu"],
                                               transfer_opt["t_se"], transfer_opt["t_sl"])
            else:
                p_bk = de.p_connect(A, b_exact, gap_bk, walk, walk_sd)
            item = {"train_no": no, "name": tr.get("name") or no, "from": board_station, "to": dest,
                    "departure": de.iso(dep), "live_delay_min": late,
                    "probability": round(p_bk, 3), "tag": tag or None, "_k": (arr or dep, dep)}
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
def live_connection_score(leg1, leg2, station=None, *, arr_station=None, dep_station=None,
                          dest=None, leg1_date=None, leg2_date=None, api_key=None, maps_key=None,
                          geoapify_key=None, transfer_min=10.0, variance_min=3.0,
                          max_transfer_km=MAX_TRANSFER_KM, transfer_mode="auto", transfer_config=None,
                          check_arr_backups=False, sample_days=0, max_gap_hr=12.0, origin=None, strict=True,
                          past_runs=None, past_runs2=None, history1=None, history2=None,
                          overlay=None, last_known_leg1=None, prev_state=None,
                          authoritative=False, prev_minutes_to_junction=None,
                          weather_hourly=None, coords_override=None, dep_coords_override=None,
                          params=None, now=None):
    key = api_key or load_key()
    mkey = maps_key if maps_key is not None else load_maps_key()
    gkey = geoapify_key if geoapify_key is not None else load_geoapify_key()
    arr_st, dep_st = parse_station_pair(station, arr_station, dep_station)
    same_station = arr_st == dep_st
    now = de.parse_ts(now) if now else datetime.now(timezone.utc)
    notes, warnings = [], []
    calls0 = CALLS["n"]
    auth = bool(authoritative or (prev_minutes_to_junction is not None and prev_minutes_to_junction <= 120))

    # ---- fetch leg1 & leg2 (parallel when leg2_date is pinned)
    if leg2_date:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(fetch_leg1, key, leg1, arr_st, leg1_date, now, auth)
            f2 = ex.submit(fetch_leg2, key, leg2, dep_st, leg2_date, now, auth)
            d1, d2 = f1.result(), f2.result()
        i1, s1 = find_stop_with_idx(d1, arr_st)
        validate_stop("leg1", leg1, arr_st, s1, "arrival")
        s_arr = de.parse_ts(s1["scheduledArrival"])
    else:
        d1 = fetch_leg1(key, leg1, arr_st, leg1_date, now, auth)
        i1, s1 = find_stop_with_idx(d1, arr_st)
        validate_stop("leg1", leg1, arr_st, s1, "arrival")
        s_arr = de.parse_ts(s1["scheduledArrival"])
        d2 = fetch_leg2(key, leg2, dep_st, None, s_arr, auth)

    ex1, ex2 = exception_types(d1), exception_types(d2)
    if status_of(s1) == "departed" and not leg1_date:
        notes.append(f"leg1 run {d1.get('startDate')} already left {arr_st}; using its actual arrival "
                     "(pass --leg1-date / pin the run if you meant another day)")
    i2, s2 = find_stop_with_idx(d2, dep_st)
    validate_stop("leg2", leg2, dep_st, s2, "departure")
    s_dep = de.parse_ts(s2["scheduledDeparture"])
    if s_dep < s_arr:
        raise ApiError("leg2 is scheduled to leave before leg1 arrives; check the dates")
    gap_hr = de.minutes_between(s_arr, s_dep) / 60.0
    if gap_hr > max_gap_hr:
        days = ",".join((d2.get("train") or {}).get("runDays") or []) or "unknown"
        raise ApiError(
            f"not a real connection: leg1 {leg1} reaches {arr_st} {fmt_both(de.iso(s_arr))} but the next "
            f"{leg2} departure at {dep_st} is {fmt_both(de.iso(s_dep))} ({gap_hr:.0f} h later; runs on: {days}).")
    for tag, d in (("leg1", d1), ("leg2", d2)):
        warnings += [f"{tag}: {e.get('type')} - {e.get('message')}" for e in d.get("exceptions") or []]

    pair_info, pair_warns = check_pair(
        d1, d2, leg1, leg2, arr_st, dep_st, i1, i2, s_arr, s_dep,
        float(transfer_min) if same_station else 15.0, origin, dest, strict=strict)
    warnings += pair_warns

    # ---- coordinates & inter-station < 25 km distance gate
    p1, p2 = norm_platform(s1.get("platform")), norm_platform(s2.get("platform"))
    if same_station:
        lat1, lon1 = station_coords(key, arr_st, s1, notes, coords_override)
        dist_km, lat2, lon2 = 0.0, lat1, lon1
    else:
        with ThreadPoolExecutor(max_workers=2) as ex:
            fc1 = ex.submit(station_coords, key, arr_st, s1, notes, coords_override)
            fc2 = ex.submit(station_coords, key, dep_st, s2, notes, dep_coords_override)
            (lat1, lon1), (lat2, lon2) = fc1.result(), fc2.result()
        dist_km = 0.0
        if None in (lat1, lon1, lat2, lon2):
            if strict:
                raise ApiError(f"cannot verify distance between {arr_st} and {dep_st}: missing coordinates")
            warnings.append(f"could not verify {arr_st}->{dep_st} distance (missing coordinates)")
        else:
            dist_km = round(de.haversine_km(lat1, lon1, lat2, lon2), 2)
            if dist_km >= max_transfer_km:
                msg = (f"stations {arr_st} and {dep_st} are {dist_km:.1f} km apart "
                       f"(threshold is < {max_transfer_km:g} km)")
                if strict:
                    raise ApiError(msg + " (use --lenient to override)")
                warnings.append(msg)
            elif dist_km >= 15.0:
                notes.append(f"wide cross-station hop ({dist_km:.1f} km straight-line); road distance will be longer")

    # ---- leg1 & leg2 telemetry (computed early so weather targets ETA and options know arrival)
    r1 = resolve_leg1(d1, s1, last_known_leg1, now, leg1)
    est_delay1 = r1["delay_min"] if r1 else 0.0
    s2_status = status_of(s2)
    leg2_departed = s2_status == "departed"
    seen2 = observed_delay(s2, "departure")
    live2 = safe_float(d2.get("delayMinutes")) if d2.get("isLive") else None
    est_delay2 = seen2 if seen2 is not None else (live2 or 0.0)

    # ---- parallel fetch: overlay + weather + cross-station transfer options + past runs
    def _do_overlay():
        if overlay is not None:
            return overlay
        a1 = last_observed_halt(d1.get("route") or [], i1)[1]
        a2 = last_observed_halt(d2.get("route") or [], i2)[1]
        code = lambda a: str(a.get("stationCode", "")).upper() if a else None
        pairs = [(leg1, arr_st), (leg2, dep_st)]
        if code(a1):
            pairs.append((leg1, code(a1)))
        if code(a2):
            pairs.append((leg2, code(a2)))
        try:
            return fetch_overlay(key, pairs, [leg1, leg2], [d1.get("startDate"), d2.get("startDate")])
        except ApiError:
            return None

    def _do_weather():
        if lat1 is None or lon1 is None:
            return {}
        eta_arr = s_arr + timedelta(minutes=max(est_delay1, 0.0))
        try:
            return fetch_visibility(lat1, lon1, eta_arr, now=now, hourly_data=weather_hourly)
        except ApiError as e:
            notes.append(f"weather unavailable ({e})")
            return {}

    def _do_transfer():
        if same_station:
            return None
        return build_cross_station_options(
            key, arr_st, dep_st, lat1, lon1, lat2, lon2, dist_km,
            s_arr, s_dep, now, p1, p2, notes, maps_key=mkey, geoapify_key=gkey,
            transfer_config=transfer_config, fetch_rail=True,
            est_delay1=est_delay1, est_delay2=est_delay2)

    def _do_runs1():
        if past_runs is not None:
            return past_runs
        if sample_days > 0 and d1.get("startDate"):
            return recent_runs(key, leg1, d1["startDate"], sample_days, notes)
        return []

    def _do_runs2():
        if past_runs2 is not None:
            return past_runs2
        if sample_days > 0 and d2.get("startDate"):
            return recent_runs(key, leg2, d2["startDate"], sample_days, notes)
        return []

    with ThreadPoolExecutor(max_workers=5) as ex:
        fov = ex.submit(_do_overlay)
        fwx = ex.submit(_do_weather)
        ftr = ex.submit(_do_transfer)
        fr1 = ex.submit(_do_runs1)
        fr2 = ex.submit(_do_runs2)
        ov = fov.result()
        weather = fwx.result()
        transfer_opts = ftr.result()
        runs1 = fr1.result()
        runs2 = fr2.result()

    for e in (ov or {}).get("exceptions") or []:
        t_no = str(e.get("train") or "")
        etype = str(e.get("type") or "").upper()
        if t_no == str(leg1):
            ex1.add(etype)
            warnings.append(f"leg1: {etype} - {e.get('message')}")
        elif t_no == str(leg2):
            ex2.add(etype)
            warnings.append(f"leg2: {etype} - {e.get('message')}")

    # ---- history & empirical fit
    dow1 = s_arr.astimezone(IST).isoweekday()
    dow2 = s_dep.astimezone(IST).isoweekday()
    hist1 = history1 if history1 is not None else history_from_overlay(ov, leg1, arr_st, d1, i1, "arrival", dow1, now)
    if not hist1:
        hist1 = build_history(key, leg1, d1, arr_st, i1, "arrival", now, notes, tag="leg1")
    hist2 = history2 if history2 is not None else history_from_overlay(ov, leg2, dep_st, d2, i2, "departure", dow2, now)
    if not hist2:
        hist2 = build_history(key, leg2, d2, dep_st, i2, "departure", now, notes, tag="leg2")

    emp = None
    if runs1:
        _, anchor_s = last_observed_halt(d1.get("route") or [], i1)
        if anchor_s:
            acode = str(anchor_s.get("stationCode", "")).upper()
            emp = empirical_fit(runs1, acode, arr_st, observed_delay(anchor_s, "departure"))

    # ---- assemble engine inputs
    if r1:
        notes.extend(r1.get("notes") or [])
        trend1 = observed_trend(d1.get("route") or [], i1)
        leg1_in = {
            "source": r1["source"],
            "delay_min": r1["delay_min"],
            "last_seen_at": r1["last_seen_at"],
            "hist": hist1,
            "trend_min_per_hr": trend1,
            "emp": emp,
        }
    else:
        notes.append("NO live delay for leg1; using past typical delay only")
        trend1 = None
        src1 = "history" if hist1.get("meet") is not None else "none"
        leg1_in = {
            "source": src1,
            "delay_min": hist1.get("meet") or 0.0,
            "last_seen_at": None,
            "hist": hist1,
            "trend_min_per_hr": None,
            "emp": emp,
        }

    src2 = "observed" if seen2 is not None else ("live" if live2 is not None else ("history" if hist2.get("meet") is not None else "none"))
    delay2 = seen2 if seen2 is not None else (live2 if live2 is not None else (hist2.get("meet") or 0.0))
    leg2_in = {
        "source": src2,
        "delay_min": delay2,
        "last_seen_at": d2.get("lastUpdatedAt"),
        "hist": hist2,
        "departed": leg2_departed,
    }

    p_d1 = reliability_of(ov, leg1) if (not d1.get("isLive") and observed_delay(s1, "arrival") is None) else 0.0
    p_d2 = reliability_of(ov, leg2) if (not d2.get("isLive") and not leg2_departed) else 0.0
    disrupt_prob = round(1.0 - (1.0 - p_d1) * (1.0 - p_d2), 4)

    eff_walk, eff_walk_sd = float(transfer_min), float(variance_min)
    if same_station:
        extra_w, extra_sd, p_note = platform_walk_adjustment(p1, p2)
        if p_note:
            notes.append(p_note)
        eff_walk += extra_w
        eff_walk_sd = math.hypot(eff_walk_sd, extra_sd)

    trip_in = {
        "leg1_train": str(leg1),
        "leg2_train": str(leg2),
        "transfer_station": arr_st if same_station else f"{arr_st}:{dep_st}",
        "arr_station": arr_st,
        "dep_station": dep_st,
        "inter_station_km": dist_km if not same_station else 0.0,
        "leg1_sched_arrival": de.iso(s_arr),
        "leg2_departure": de.iso(s_dep),
        "platform_transfer_min": round(eff_walk, 1),
        "platform_variance_min": round(eff_walk_sd, 1),
        "transfer_options": transfer_opts,
        "transfer_mode": transfer_mode,
        "disrupt_prob": disrupt_prob,
    }

    gap_min = de.minutes_between(s_arr, s_dep)
    br = None
    if runs1 and runs2:
        br_walk = eff_walk if same_station else min(
            (o.get("drive_min", 25.0) + o.get("exit_min", 7.0) + o.get("entry_min", 8.0) + 6.0)
            for o in (transfer_opts or []) if o.get("mode") == "cab" and o.get("available")
        ) if any(o.get("mode") == "cab" and o.get("available") for o in (transfer_opts or [])) else 35.0
        br = pair_base_rate(runs1, runs2, arr_st, dep_st, gap_min, br_walk)
        trip_in["base_rate"] = br

    res = de.evaluate(trip_in, leg1_in, leg2_in, weather, now, prev_state=prev_state, params=params)
    verdict = res["state"]
    score = res["score"]
    catch_prob = res["catch_probability"]

    conf = de.confidence_from_age(res["last_seen_age_sec"]) if r1 else 0.45
    if r1 and r1.get("conf_cap") is not None:
        conf = min(conf, float(r1["conf_cap"]))
    if not same_station and res["components"].get("transfer_source") == "estimated":
        conf = min(conf, 0.75)
    elif not same_station and res["components"].get("transfer_source") == "approximated_traffic":
        conf = min(conf, 0.85)

    cancelled = ("CANCELLED" in ex1 or "CANCELED" in ex1) and leg1_in["source"] != "observed"
    cancelled = cancelled or ("CANCELLED" in ex2 or "CANCELED" in ex2)
    if cancelled:
        verdict, score, catch_prob = de.MISSED, 0, 0.0
    elif ex1 or ex2:
        conf = min(conf, 0.5)
        if verdict == de.SAFE:
            verdict = de.WATCH

    # ---- backups
    A_model = res["model_a"]
    earliest_bk = max(now, s_arr)
    latest_bk = max(s_dep, s_arr) + timedelta(hours=MAX_BACKUP_WINDOW_HR)
    bk_transfer_opt = res["transfer_chosen"] if (not same_station and res["recommended_mode"] in ("cab", "metro")) else None
    if not same_station and bk_transfer_opt is None:
        bk_transfer_opt = next((o for o in res["transfer_options"] if o.get("mode") == "cab" and o.get("available")), None)

    bk_dest = (dest or ((d2.get("train") or {}).get("destination") or {}).get("code")
               or (d2.get("route") or [{}])[-1].get("stationCode"))
    bk_dest = str(bk_dest).strip().upper() if bk_dest else None
    if bk_dest == dep_st:
        bk_dest = None

    fallbacks, bk_meta = [], None
    arr_backups, arr_bk_meta = [], None
    if bk_dest:
        if check_arr_backups and not same_station:
            with ThreadPoolExecutor(max_workers=2) as ex:
                fb1 = ex.submit(fetch_backups, key, dep_st, bk_dest, leg2, s_arr, A_model,
                                earliest_bk, latest_bk, eff_walk, eff_walk_sd, notes,
                                transfer_opt=bk_transfer_opt, vis=weather.get("visibility_m"),
                                horizon_hr=A_model["horizon_hr"], tag=dep_st)
                fb2 = ex.submit(fetch_backups, key, arr_st, bk_dest, leg2, s_arr, A_model,
                                earliest_bk, latest_bk, float(transfer_min), float(variance_min), notes,
                                transfer_opt=None, vis=weather.get("visibility_m"),
                                horizon_hr=A_model["horizon_hr"], tag=arr_st)
                fallbacks, bk_meta = fb1.result()
                arr_backups, arr_bk_meta = fb2.result()
        else:
            fallbacks, bk_meta = fetch_backups(
                key, dep_st, bk_dest, leg2, s_arr, A_model, earliest_bk, latest_bk,
                eff_walk, eff_walk_sd, notes, transfer_opt=bk_transfer_opt,
                vis=weather.get("visibility_m"), horizon_hr=A_model["horizon_hr"], tag=dep_st)

    return {
        "verdict": verdict,
        "score": score,
        "catch_probability": catch_prob,
        "margin_min": res["margin_min"],
        "confidence": round(conf, 3),
        "station": arr_st if same_station else f"{arr_st}:{dep_st}",
        "arr_station": arr_st,
        "dep_station": dep_st,
        "same_station": same_station,
        "inter_station_km": dist_km if not same_station else 0.0,
        "gap_min": round(gap_min, 1),
        "walk_min": res["walk_min"],
        "pin": {"leg1_date": d1.get("startDate"), "leg2_date": d2.get("startDate")},
        "leg1": {
            "train_no": str(leg1),
            "name": d1.get("trainName") or (d1.get("train") or {}).get("name") or str(leg1),
            "delay_source": leg1_in["source"],
            "live_delay_min": r1["delay_min"] if r1 else None,
            "typical_delay_min": hist1.get("meet"),
            "trend_min_per_hr": trend1,
            "observed": leg1_in["source"] == "observed",
            "last_seen_at": leg1_in["last_seen_at"],
            "scheduled_arrival": de.iso(s_arr),
            "eta_p50": res["eta_p50"],
            "eta_p90": res["eta_p90"],
            "platform": p1,
        },
        "leg2": {
            "train_no": str(leg2),
            "name": d2.get("trainName") or (d2.get("train") or {}).get("name") or str(leg2),
            "delay_source": leg2_in["source"],
            "live_delay_min": live2 if live2 is not None else seen2,
            "typical_delay_min": hist2.get("meet"),
            "departed": leg2_departed,
            "scheduled_departure": de.iso(s_dep),
            "predicted_departure": res["predicted_departure"],
            "platform": p2,
        },
        "transfer": {
            "recommended_mode": res["recommended_mode"],
            "chosen": res["transfer_chosen"],
            "options": res["transfer_options"],
            "fallback_mode": res["fallback_mode"],
        },
        "breakdown": res["components"],
        "evidence": res["components"]["evidence_leg1"],
        "history": {
            "src": hist1.get("src"),
            "meet": hist1.get("meet"),
            "n": hist1.get("n"),
            "ontime_rate": hist1.get("ontime_rate"),
            "fitted_from_runs": emp["n"] if emp else 0,
        },
        "base_rate": br,
        "weather": weather,
        "pair_check": pair_info,
        "fallbacks": fallbacks,
        "fallback_meta": bk_meta,
        "arr_backups": arr_backups,
        "arr_backup_meta": arr_bk_meta,
        "warnings": warnings,
        "notes": notes,
        "engine_inputs": {"trip": trip_in, "leg1": leg1_in, "leg2": leg2_in, "weather": weather, "now": de.iso(now)},
        "api_calls": CALLS["n"] - calls0,
        "evaluated_at": res["evaluated_at"],
    }



# ================================================================ PNR resolution
def _parse_pnr_date(val):
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d %b %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s[:15], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def resolve_pnr(pnr, key):
    clean = re.sub(r"\D", "", str(pnr or ""))
    if len(clean) != 10:
        raise ApiError(f"invalid PNR '{pnr}': expected 10 digits")
    data = rr(f"/pnr/{clean}", key)
    if not isinstance(data, dict):
        raise ApiError(f"unexpected PNR response for {clean}")
    tr = data.get("train") or {}
    train_no = str(tr.get("number") or tr.get("trainNumber") or data.get("trainNumber") or "").strip()
    if not train_no:
        raise ApiError(f"PNR {clean} missing train number")
    src_obj = data.get("boardingPoint") or tr.get("source") or {}
    dst_obj = data.get("reservationUpto") or tr.get("destination") or {}
    origin = str(src_obj.get("code") or "").strip().upper() or None
    dest = str(dst_obj.get("code") or "").strip().upper() or None

    raw_date = first(data, [
        "dateOfJourney", "journeyDate", "boardingDate", "travelDate",
        "startDate", "departureDate", "doj",
    ])
    if not raw_date and isinstance(tr, dict):
        raw_date = first(tr, ["startDate", "departureDate", "journeyDate"])
    journey_date = _parse_pnr_date(raw_date)

    start_date = None
    if journey_date:
        day_off = 0
        if origin:
            try:
                lv = rr(f"/trains/{train_no}/live", key, haltsOnly=True)
                st = find_stop(lv, origin)
                if st:
                    day_off = max(int(st.get("departureDay") or st.get("arrivalDay") or 1) - 1, 0)
            except ApiError:
                pass
        start_date = (Date.fromisoformat(journey_date) - timedelta(days=day_off)).isoformat()

    return {
        "pnr": clean,
        "train_no": train_no,
        "origin": origin,
        "dest": dest,
        "journey_date": journey_date,
        "start_date": start_date,
    }

# ================================================================ CLI & output
def pretty(r, leg1, leg2, station):
    loc = r["arr_station"] if r["same_station"] else f"{r['arr_station']} -> {r['dep_station']} ({r['inter_station_km']} km)"
    lines = [
        f"=== {leg1} -> {leg2} @ {loc} ===",
        f"Verdict: {r['verdict']}  |  Score: {r['score']}%  |  Margin: {r['margin_min']} min  |  Confidence: {r['confidence']}",
    ]
    l1, l2 = r["leg1"], r["leg2"]
    if l1["live_delay_min"] is not None:
        d1_txt = f"{l1['live_delay_min']:+g}m ({l1['delay_source']})"
    else:
        d1_txt = f"NO LIVE DELAY (typical +{l1['typical_delay_min'] or 0:g}m)"
    tr_txt = f" | trend {l1['trend_min_per_hr']:+g} m/hr" if l1.get("trend_min_per_hr") is not None else ""
    lines.append(f"Leg 1 ({l1['name']}): {d1_txt}{tr_txt} | ETA p50 {fmt_both(l1['eta_p50'])} (p90 {fmt_both(l1['eta_p90'])})")

    d2_txt = "DEPARTED" if l2["departed"] else (
        f"{l2['live_delay_min']:+g}m (live)" if l2["live_delay_min"] is not None
        else (f"typical +{l2['typical_delay_min']:g}m" if l2["typical_delay_min"] is not None else "assumed on time"))
    lines.append(f"Leg 2 ({l2['name']}): sched {fmt_both(l2['scheduled_departure'])} | {d2_txt}")

    if not r["same_station"]:
        tr = r["transfer"]
        lines.append(f"Transfer ({r['inter_station_km']} km straight-line) -> Recommended: {tr['recommended_mode']}")
        for opt in tr["options"]:
            tag = " [REC]" if opt["mode"] == tr["recommended_mode"] else ""
            if not opt["available"]:
                lines.append(f"  - {opt['mode']}: unavailable ({opt.get('reason')})")
            elif opt["mode"] == "connecting_train":
                lines.append(f"  - connecting_train{tag}: {round(opt['probability'] * 100)}% | "
                             f"{opt.get('train_name') or opt.get('train_no')} ({opt.get('train_no')}) "
                             f"dep {fmt_both(opt.get('departure'))} -> ~{opt['expected_transfer_min']}m")
            else:
                extra = f" | line {opt['line']}" if opt.get("line") else (
                    f" | {opt['distance_km']} km, drive {opt['drive_min']}m" if opt.get("distance_km") else "")
                lines.append(f"  - {opt['mode']}{tag}: {round(opt['probability'] * 100)}% | "
                             f"~{opt['expected_transfer_min']}m (p90 {opt['p90_transfer_min']}m) "
                             f"[{opt['source']}/{opt.get('provider')}]{extra}")

    bd = r["breakdown"]
    lines.append(f"Fog: +{bd['fog_penalty_min']}m (vis {bd.get('visibility_m')}m) | "
                 f"transfer +{bd['transfer_fog_extra_min']}m | evidence {r['evidence']}")
    if r.get("base_rate"):
        br = r["base_rate"]
        lines.append(f"Pair track record: {br['made']}/{br['n']} made (p={br['p']})")
    if r.get("fallbacks"):
        lines.append(f"Backups from {r['dep_station']}:")
        for f in r["fallbacks"]:
            dl = f" +{f['live_delay_min']:g}m" if f.get("live_delay_min") is not None else ""
            lines.append(f"  - {f['train_no']} {f['name']} @ {fmt_both(f['departure'])}{dl} -> {round(f['probability'] * 100)}% ({f['feasibility']})")
    if r.get("arr_backups"):
        lines.append(f"Backups from {r['arr_station']} (same-station):")
        for f in r["arr_backups"]:
            lines.append(f"  - {f['train_no']} {f['name']} @ {fmt_both(f['departure'])} -> {round(f['probability'] * 100)}% ({f['feasibility']})")
    for w in r.get("warnings") or []:
        lines.append(f"WARNING: {w}")
    for n in r.get("notes") or []:
        lines.append(f"Note: {n}")
    return "\n".join(lines)


def suggest_trains(station, key):
    st = station.strip().upper()
    if any(sep in st for sep in ("->", ":", "-")):
        a, b = parse_station_pair(st)
        data = rr(f"/trains/between/{a}/{b}", key)
        trains = data.get("trains") or []
        if not trains:
            print(f"No trains found between {a} and {b}")
            return
        print(f"Trains {a} -> {b} ({len(trains)}):")
        for t in trains[:25]:
            tr = t.get("train") or t
            no = tr.get("number") or tr.get("trainNumber") or "?"
            name = tr.get("name") or tr.get("trainName") or ""
            dep = (t.get("from") or {}).get("departure") or ""
            arr = (t.get("to") or {}).get("arrival") or ""
            days = ",".join(tr.get("runDays") or [])
            print(f"  {no:<6} {name:<32} dep={dep:<6} arr={arr:<6} {days}")
        return
    try:
        data = rr(f"/stations/{st}/live", key)
    except ApiError:
        data = rr(f"/stations/{st}/trains", key)
    trains = data.get("trains") or []
    if not trains:
        print(f"No trains returned for {st}")
        return
    print(f"Trains at {st} ({len(trains)}):")
    for t in trains[:20]:
        tr = t.get("train") or t
        stop = t.get("stop") or {}
        sched = t.get("schedule") or {}
        no = tr.get("number") or tr.get("trainNumber") or "?"
        name = tr.get("name") or tr.get("trainName") or ""
        arr = (
            t.get("scheduledArrival")
            or sched.get("arrival")
            or stop.get("arrival")
            or stop.get("scheduledArrival")
            or ""
        )
        dep = (
            t.get("scheduledDeparture")
            or sched.get("departure")
            or stop.get("departure")
            or stop.get("scheduledDeparture")
            or ""
        )
        days = ",".join(tr.get("runDays") or [])
        days_s = f" [{days}]" if days else ""
        print(f"  {no:<6} {name:<30} arr={arr:<5} dep={dep:<5}{days_s}")


def main():
    ap = argparse.ArgumentParser(description="SaveGap live train connection scorer")
    ap.add_argument("leg1", nargs="?", help="Leg-1 train number (or PNR1 when using 2-arg PNR mode)")
    ap.add_argument("leg2", nargs="?", help="Leg-2 train number (or PNR2 when using 2-arg PNR mode)")
    ap.add_argument("station", nargs="?", help="Transfer station (e.g. BPL) or pair (e.g. NZM:NDLS)")
    ap.add_argument("--pnr1", help="Leg-1 10-digit PNR")
    ap.add_argument("--pnr2", help="Leg-2 10-digit PNR")
    ap.add_argument("--arr-station", help="Leg-1 arrival station")
    ap.add_argument("--dep-station", help="Leg-2 departure station")
    ap.add_argument("--origin", help="Leg-1 origin station (sanity check)")
    ap.add_argument("--dest", help="Leg-2 destination station (for backup search)")
    ap.add_argument("--leg1-date", help="Leg-1 run start date (YYYY-MM-DD)")
    ap.add_argument("--leg2-date", help="Leg-2 run start date (YYYY-MM-DD)")
    ap.add_argument("--transfer-min", type=float, default=10.0)
    ap.add_argument("--variance-min", type=float, default=3.0)
    ap.add_argument("--max-transfer-km", type=float, default=MAX_TRANSFER_KM)
    ap.add_argument("--transfer-mode", choices=["auto", "cab", "metro", "connecting_train", "walk"], default="auto")
    ap.add_argument("--transfer-config", help="JSON file overriding cab/metro/connecting_train options")
    ap.add_argument("--check-arr-backups", action="store_true")
    ap.add_argument("--samples", type=int, default=0, help="Past days to fetch for empirical calibration")
    ap.add_argument("--max-gap-hr", type=float, default=12.0)
    ap.add_argument("--lenient", action="store_true")
    ap.add_argument("--params", help="JSON file of fitted engine parameters")
    ap.add_argument("--log", help="Append prediction record (JSONL) for calibrate.py")
    ap.add_argument("--json", action="store_true", help="Output raw JSON")
    ap.add_argument("--suggest", metavar="STATION", help="List trains at STATION or pair FROM:TO (e.g. GWL:NZM)")
    args = ap.parse_args()

    key = load_key()
    if args.suggest:
        suggest_trains(args.suggest, key)
        return

    pnr1, pnr2 = args.pnr1, args.pnr2
    if not pnr1 and not pnr2 and args.leg1 and args.leg2 and not args.station:
        d1_digits = re.sub(r"\D", "", args.leg1)
        d2_digits = re.sub(r"\D", "", args.leg2)
        if len(d1_digits) == 10 and len(d2_digits) == 10:
            pnr1, pnr2 = d1_digits, d2_digits

    leg1, leg2 = args.leg1, args.leg2
    station = args.station
    arr_station, dep_station = args.arr_station, args.dep_station
    origin, dest = args.origin, args.dest
    leg1_date, leg2_date = args.leg1_date, args.leg2_date

    if pnr1 or pnr2:
        if not (pnr1 and pnr2):
            ap.error("provide both PNR1 and PNR2")
        p1_info = resolve_pnr(pnr1, key)
        p2_info = resolve_pnr(pnr2, key)
        leg1, leg2 = p1_info["train_no"], p2_info["train_no"]
        arr_station = arr_station or p1_info["dest"]
        dep_station = dep_station or p2_info["origin"]
        origin = origin or p1_info["origin"]
        dest = dest or p2_info["dest"]
        leg1_date = leg1_date or p1_info["start_date"]
        leg2_date = leg2_date or p2_info["start_date"]
        if not station and arr_station and dep_station:
            station = arr_station if arr_station == dep_station else f"{arr_station}:{dep_station}"

    if not leg1 or not leg2 or (not station and not (arr_station and dep_station)):
        ap.error("provide PNR1 PNR2, or leg1 leg2 station (or --arr-station and --dep-station), or --suggest STATION")

    tcfg = json.loads(Path(args.transfer_config).read_text(encoding="utf-8")) if args.transfer_config else None
    prms = json.loads(Path(args.params).read_text(encoding="utf-8")) if args.params else None
    res = live_connection_score(
        leg1, leg2, station,
        api_key=key,
        arr_station=arr_station, dep_station=dep_station,
        dest=dest, origin=origin,
        leg1_date=leg1_date, leg2_date=leg2_date,
        transfer_min=args.transfer_min, variance_min=args.variance_min,
        max_transfer_km=args.max_transfer_km, transfer_mode=args.transfer_mode,
        transfer_config=tcfg, check_arr_backups=args.check_arr_backups,
        sample_days=args.samples, max_gap_hr=args.max_gap_hr,
        strict=not args.lenient, params=prms,
    )
    if args.log:
        rec = {
            "leg1": str(args.leg1), "leg2": str(args.leg2),
            "station": res["station"], "arr_station": res["arr_station"], "dep_station": res["dep_station"],
            "pin": res["pin"], "walk_min": res["walk_min"],
            "score": res["score"], "verdict": res["verdict"],
            "inputs": res["engine_inputs"],
        }
        with open(args.log, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    print(json.dumps(res, indent=2) if args.json else pretty(res, args.leg1, args.leg2, res["station"]))


if __name__ == "__main__":
    main()
