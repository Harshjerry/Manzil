#!/usr/bin/env python3
"""Fog Mode - LIVE connection scorer (no AWS).

Pulls real data, runs decision_engine, prints a 0-100 score.
  RailRadar  : live status of both trains, historical delay profile, backup trains
  Open-Meteo : hourly visibility at the meeting station around your predicted arrival

Setup:   .env file with  RAIL_RADAR_API_KEY=rr_live_xxx   (or export it as an env var)
Run:     python live_score.py --suggest BPL        # find real train pairs
         python live_score.py 12002 12919 BPL
         python live_score.py 22221 12780 BPL --dest PUNE
         python live_score.py 12002 12952 BPL --leg1-date 2026-12-17 --leg2-date 2026-12-17
         python live_score.py 12002 12952 BPL --json
Library: from live_score import live_connection_score
"""
from __future__ import annotations

import argparse
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import decision_engine as de

RR_BASE = "https://api.railradar.in/v1"
OM_BASE = "https://api.open-meteo.com/v1/forecast"
IST = timezone(timedelta(hours=5, minutes=30))
LEG2_DELAY_CREDIT = 0.5      # trust only half of leg-2's own delay (it may recover) -> conservative
HISTORY_DRIFT_WEIGHT = 0.5   # if train usually gains delay before the station, add half of it
MAX_BACKUP_WINDOW_HR = 12.0  # look for alternatives within 12h after leg-2 departure


class ApiError(Exception):
    pass


# ---------------------------------------------------------------- http
def http_json(url, headers=None, timeout=12):
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "fog-mode/0.4",
            **(headers or {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        msg = ""
        try:
            body = json.loads(e.read().decode())
            err = body.get("error") or {}
            msg = err.get("message") or err.get("code") or ""
        except Exception:
            pass
        raise ApiError(f"HTTP {e.code} {msg}".strip())
    except Exception as e:
        raise ApiError(f"network error: {e}")


KEY_NAMES = ("RAIL_RADAR_API_KEY", "RAILRADAR_API_KEY")


def load_key():
    """Env var first, then .env (next to script, current dir, or parent dir). Accepts either key name."""
    for n in KEY_NAMES:
        if os.environ.get(n):
            return os.environ[n].strip()
    here = Path(__file__).resolve().parent
    for p in (here / ".env", Path.cwd() / ".env", here.parent / ".env"):
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:]
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.split(" #")[0].strip().strip("'\"")
            if k.strip() in KEY_NAMES and v:
                return v
    return ""


def rr(path, key, **params):
    if not key:
        raise ApiError("API key not found: put RAIL_RADAR_API_KEY=your_key in a .env file (no spaces around =)")
    q = {
        k: ("true" if v is True else "false" if v is False else v)
        for k, v in params.items()
        if v is not None
    }
    url = f"{RR_BASE}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
    body = http_json(url, {"Authorization": f"Bearer {key}"})
    if not body.get("success", True):
        raise ApiError(str((body.get("error") or {}).get("message", "unknown error")))
    return body["data"]


# ---------------------------------------------------------------- helpers
def first(d, keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return None


def find_stop(data, code):
    target = str(code or "").upper()
    for s in data.get("route", []) or []:
        if str(s.get("stationCode", "")).upper() == target:
            return s
    return None


def is_valid_halt(stop, need: str) -> bool:
    """True if stop exists, is a halt, and has the required arrival or departure timestamp."""
    if not isinstance(stop, dict):
        return False
    if stop.get("isHalt") is False:
        return False
    if need == "arrival":
        return bool(stop.get("scheduledArrival"))
    if need == "departure":
        return bool(stop.get("scheduledDeparture"))
    return False


def validate_stop(tag, train, station, stop, need):
    """Both trains must really halt at the station; leg1 must arrive there, leg2 must depart from there."""
    hint = f"Run: python live_score.py --suggest {station}  to list trains that halt there."
    if not stop:
        raise ApiError(f"{tag}: train {train} has no halt at {station} on this run. {hint}")
    if stop.get("isHalt") is False:
        raise ApiError(f"{tag}: train {train} only passes through {station} without stopping. {hint}")
    if need == "arrival" and not stop.get("scheduledArrival"):
        raise ApiError(f"{tag}: train {train} STARTS at {station} (no scheduled arrival). {hint}")
    if need == "departure" and not stop.get("scheduledDeparture"):
        raise ApiError(f"{tag}: train {train} TERMINATES at {station} (no scheduled departure). {hint}")


def hhmm_on(date, hhmm):
    h, m = map(int, hhmm.split(":")[:2])
    return datetime(date.year, date.month, date.day, h, m, tzinfo=IST)


def fmt_both(iso_ts: str | None) -> str:
    if not iso_ts:
        return "n/a"
    dt = de.parse_ts(iso_ts)
    return f"{dt.astimezone(IST).strftime('%Y-%m-%d %H:%M IST')} ({iso_ts})"


def margin_to_score(margin_min):
    if margin_min is None:
        return 0
    return round(100 / (1 + math.exp(-(margin_min - 12) / 6)))


def confidence(age_sec):
    if age_sec is None:
        return 0.5
    return 1.0 if age_sec < 120 else 0.95 if age_sec < 300 else 0.85 if age_sec < 600 else 0.7


def parse_date_safe(date_str: str):
    return datetime.fromisoformat(str(date_str)[:10]).date()


# ---------------------------------------------------------------- data fetchers
def fetch_leg1(key, leg1, station, date, now=None):
    """Fetch leg1 live data. If no date is given and this run isn't an upcoming halt, try nearby dates."""
    now = now or datetime.now(timezone.utc)
    p = dict(haltsOnly=True, includeCoordinates=True)
    d = rr(f"/trains/{leg1}/live", key, date=date, **p)
    if date:
        return d

    stop = find_stop(d, station)
    status = str((stop or {}).get("status", "")).lower()
    if is_valid_halt(stop, "arrival") and status != "departed":
        return d

    base_str = d.get("startDate") or now.astimezone(IST).date().isoformat()
    base = parse_date_safe(base_str)
    for off in (-1, 1, 2, 3, 4):
        cand_date = (base + timedelta(days=off)).isoformat()
        try:
            d2 = rr(f"/trains/{leg1}/live", key, date=cand_date, **p)
        except ApiError:
            continue
        s2 = find_stop(d2, station)
        st2 = str((s2 or {}).get("status", "")).lower()
        if is_valid_halt(s2, "arrival") and st2 != "departed":
            return d2
    return d


def fetch_leg2(key, leg2, station, date, leg1_arr, now=None):
    """Pick a leg2 run that halts at station after leg1_arr (and after `now` when auto-selecting)."""
    now = now or datetime.now(timezone.utc)
    p = dict(haltsOnly=True)
    if date:
        return rr(f"/trains/{leg2}/live", key, date=date, **p)

    earliest_allowed = max(leg1_arr, now)
    best = None
    base = earliest_allowed.astimezone(IST).date()
    tries = [None] + [(base + timedelta(days=o)).isoformat() for o in (-1, 0, 1, 2, 3)]

    for d_str in tries:
        try:
            data = rr(f"/trains/{leg2}/live", key, date=d_str, **p)
        except ApiError:
            continue
        stop = find_stop(data, station)
        if not is_valid_halt(stop, "departure"):
            continue
        dep = de.parse_ts(stop["scheduledDeparture"])
        status = str(stop.get("status", "")).lower()
        if status == "departed" or dep < earliest_allowed:
            continue
        if best is None or dep < best[0]:
            best = (dep, data)
        if d_str is None and best:
            break

    if best:
        return best[1]
    raise ApiError(
        f"no upcoming run of train {leg2} departing {station} after {earliest_allowed.astimezone(IST).strftime('%Y-%m-%d %H:%M IST')}; "
        f"pass --leg2-date YYYY-MM-DD to inspect a specific run"
    )


def history_profile(key, leg1, data1, station, meet_stop, notes):
    """Use RailRadar's historical average delay profile to estimate recovery / drift before the station."""
    out = {"available": False}
    try:
        h = rr(f"/trains/{leg1}/delay", key)
    except ApiError as e:
        notes.append(f"history unavailable ({e})")
        return None, out
    rows = {str(r.get("stationCode", "")).upper(): r for r in h.get("route", []) or []}
    out["punctuality_pct"] = (h.get("summary") or {}).get("punctualityPercentage")
    delay_of = lambda r: first(r, ["arrivalDelayMinutes", "delayArrival"]) if r else None
    meet = delay_of(rows.get(station))
    prev_code = ((data1.get("previousHalt") or {}).get("stationCode") or "").upper()
    here = delay_of(rows.get(prev_code))
    if here is None and h.get("route"):
        here = delay_of(h["route"][0]) or 0.0
    if meet is None or here is None:
        notes.append("history has no row for the meeting station")
        return None, out
    out.update(
        available=True,
        avg_delay_at_station=meet,
        avg_delay_at_prev_halt=here,
        prev_halt=prev_code or None,
    )

    hours = None
    prev_stop = find_stop(data1, prev_code) if prev_code else None
    if prev_stop and meet_stop and meet_stop.get("scheduledArrival"):
        a = prev_stop.get("scheduledDeparture") or prev_stop.get("scheduledArrival")
        if a:
            hours = de.minutes_between(de.parse_ts(a), de.parse_ts(meet_stop["scheduledArrival"])) / 60.0
    recovery_cap = max(0.0, here - meet)
    drift = max(0.0, meet - here)
    profile = {
        "recovery_min_per_hr": recovery_cap / max(hours or 3.0, 0.25),
        "max_recovery_min": recovery_cap,
    }
    out.update(typical_recovery_min=round(recovery_cap, 1), typical_drift_min=round(drift, 1))
    return (profile, drift), out


def resolve_leg1_delay(
    d1: dict,
    s1: dict,
    hist_info: dict,
    drift: float,
    *,
    last_known: dict | None = None,
    max_cache_age_sec: int = 900,
    drift_weight: float = HISTORY_DRIFT_WEIGHT,
    now: datetime | None = None,
) -> dict:
    """Resolve leg-1 delay consistently without jumping wildly on a single feed blip.

    Priority:
      1. Actual observed arrival delay at the transfer station
      2. Fresh live delay from RailRadar (+ partial historical drift)
      3. Recent last-known live delay (if cached and within max_cache_age_sec)
      4. Historical average delay at the station (future run / no live feed)
      5. 0.0 min fallback
    """
    now = now or datetime.now(timezone.utc)
    status = str((s1 or {}).get("status", "")).lower()
    stop_delay = first(s1, ["delayArrival", "arrivalDelayMinutes"])

    if status in ("arrived", "departed") and stop_delay is not None:
        val = float(stop_delay)
        return {
            "raw_delay_min": val,
            "engine_delay_min": val,
            "source": "observed-at-station",
            "last_seen_at": d1.get("lastUpdatedAt") or de.iso(now),
            "is_live": True,
            "confidence_cap": 1.0,
        }

    if bool(d1.get("isLive")) and d1.get("delayMinutes") is not None:
        val = float(d1["delayMinutes"])
        return {
            "raw_delay_min": val,
            "engine_delay_min": val + drift_weight * float(drift or 0.0),
            "source": "live",
            "last_seen_at": d1.get("lastUpdatedAt") or de.iso(now),
            "is_live": True,
            "confidence_cap": 1.0,
        }

    if last_known and last_known.get("delay_min") is not None and last_known.get("last_seen_at"):
        age_sec = max((now - de.parse_ts(last_known["last_seen_at"])).total_seconds(), 0.0)
        if age_sec <= max_cache_age_sec:
            val = float(last_known["delay_min"])
            return {
                "raw_delay_min": val,
                "engine_delay_min": val + drift_weight * float(drift or 0.0),
                "source": "cached-live",
                "last_seen_at": last_known["last_seen_at"],
                "is_live": True,
                "confidence_cap": 0.85,
            }

    if hist_info.get("available") and hist_info.get("avg_delay_at_station") is not None:
        val = float(hist_info["avg_delay_at_station"])
        return {
            "raw_delay_min": val,
            "engine_delay_min": val,
            "source": "history-prior",
            "last_seen_at": de.iso(now),
            "is_live": False,
            "confidence_cap": 0.6,
        }

    return {
        "raw_delay_min": 0.0,
        "engine_delay_min": 0.0,
        "source": "none",
        "last_seen_at": de.iso(now),
        "is_live": False,
        "confidence_cap": 0.5,
    }


def station_coords(key, station, stop, notes):
    lat = first(stop or {}, ["lat", "latitude"])
    lon = first(stop or {}, ["lng", "lon", "longitude"])
    if lat is not None and lon is not None:
        return lat, lon
    try:
        st = rr(f"/stations/{station}/trains", key)["station"]
        return st["lat"], st["lng"]
    except Exception as e:
        notes.append(f"no coordinates for {station} ({e}); weather skipped")
        return None, None


def fetch_visibility(lat, lon, when):
    q = urllib.parse.urlencode({
        "latitude": lat,
        "longitude": lon,
        "hourly": "visibility,weather_code",
        "past_days": 1,
        "forecast_days": 3,
        "timezone": "UTC",
    })
    h = http_json(f"{OM_BASE}?{q}")["hourly"]
    when_utc = when.astimezone(timezone.utc)
    pts = []
    for t, v, c in zip(h["time"], h["visibility"], h.get("weather_code") or [None] * len(h["time"])):
        dt = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
        if abs((dt - when_utc).total_seconds()) <= 3600 and v is not None:
            pts.append((v, c, dt))
    if not pts:
        raise ApiError("arrival time outside Open-Meteo forecast window")
    v, c, dt = min(pts, key=lambda p: p[0])  # worst hour within +-1h
    return {"visibility_m": v, "weather_code": c, "hour_utc": dt.isoformat()}


def norm_name(name: str) -> str:
    return " ".join(w for w in (name or "").lower().split() if w not in {"express", "sf", "superfast", "special"})


def fetch_backups(key, station, dest, leg2_dep, leg2_no, leg2_name, predicted_arrival, required_transfer_min, notes):
    """Find realistic alternative trains from `station` to `dest` after leg2_dep within MAX_BACKUP_WINDOW_HR.

    Returns (backups_list, meta_dict).
    """
    meta = {
        "dest": dest.upper() if dest else None,
        "window_hr": MAX_BACKUP_WINDOW_HR,
        "raw_trains_seen": 0,
    }
    if not dest:
        return [], meta
    dest = dest.upper()
    max_dep = leg2_dep + timedelta(hours=MAX_BACKUP_WINDOW_HR)
    leg2_norm = norm_name(leg2_name or "")
    seen_nos = {str(leg2_no)}
    candidates = []

    for off in (0, 1):
        date = leg2_dep.astimezone(IST).date() + timedelta(days=off)
        try:
            data = rr(f"/trains/between/{station}/{dest}", key, date=date.isoformat())
        except ApiError as e:
            notes.append(f"backup lookup for {station}->{dest} on {date} failed ({e})")
            continue

        trains = data.get("trains", []) or []
        meta["raw_trains_seen"] += len(trains)
        for t in trains:
            tr = t.get("train") or {}
            no = str(tr.get("number") or "")
            hhmm = (t.get("from") or {}).get("departure")
            if not no or not hhmm or no in seen_nos:
                continue
            dep = hhmm_on(date, hhmm)
            if dep <= leg2_dep or dep > max_dep:
                continue
            name = tr.get("name") or no
            if norm_name(name) == leg2_norm and abs((dep - leg2_dep).total_seconds()) <= 300:
                continue
            seen_nos.add(no)
            margin = round(de.minutes_between(predicted_arrival, dep) - required_transfer_min, 1)
            candidates.append({
                "train_no": no,
                "name": name,
                "to": dest,
                "departure": de.iso(dep),
                "margin_min": margin,
                "_dep_dt": dep,
            })

    candidates.sort(key=lambda c: c["_dep_dt"])
    feasible = [c for c in candidates if c["margin_min"] >= 0]
    ordered = feasible + [c for c in candidates if c["margin_min"] < 0]
    out = [{k: v for k, v in c.items() if not k.startswith("_")} for c in ordered[:3]]
    return out, meta


# ---------------------------------------------------------------- main pipeline
def live_connection_score(
    leg1,
    leg2,
    station,
    *,
    dest=None,
    leg1_date=None,
    leg2_date=None,
    api_key=None,
    transfer_min=10,
    variance_min=3,
    watch_margin_min=25,
    last_known_leg1=None,
    now=None,
):
    key = api_key or load_key()
    station = station.upper()
    dest = dest.upper() if dest else None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    notes, warnings = [], []

    # 1) live status of leg1
    d1 = fetch_leg1(key, leg1, station, leg1_date, now=now)
    s1 = find_stop(d1, station)
    validate_stop("leg1", leg1, station, s1, "arrival")
    if str(s1.get("status", "")).lower() == "departed":
        return {
            "score": 0,
            "verdict": de.MISSED,
            "margin_min": None,
            "confidence": 1.0,
            "reason": (
                f"train {leg1} has already departed {station} on this run "
                f"(start date {d1.get('startDate')}); pass --leg1-date for another run"
            ),
            "warnings": [],
            "notes": [],
        }
    sched_arr = de.parse_ts(s1["scheduledArrival"])

    # 2) live status of leg2 (upcoming run after both leg1_arr and now)
    d2 = fetch_leg2(key, leg2, station, leg2_date, sched_arr, now=now)
    s2 = find_stop(d2, station)
    validate_stop("leg2", leg2, station, s2, "departure")
    sched_dep_t = de.parse_ts(s2["scheduledDeparture"])

    for tag, d in (("leg1", d1), ("leg2", d2)):
        for ex in d.get("exceptions") or []:
            warnings.append(f"{tag}: {ex.get('type')} - {ex.get('message')}")

    if str(s2.get("status", "")).lower() == "departed":
        return {
            "score": 0,
            "verdict": de.MISSED,
            "margin_min": None,
            "confidence": 1.0,
            "reason": (
                f"train {leg2} has already departed {station} on this run "
                f"(start date {d2.get('startDate')}); pass --leg2-date for another run"
            ),
            "warnings": warnings,
            "notes": notes,
        }

    # 3) history -> recovery profile + drift
    hist, hist_info = history_profile(key, leg1, d1, station, s1, notes)
    profile, drift = (hist if hist else (None, 0.0))

    # 4) resolve leg1 delay with blip-resistant priority chain
    d_info = resolve_leg1_delay(
        d1,
        s1,
        hist_info,
        drift,
        last_known=last_known_leg1,
        now=now,
    )
    delay = d_info["raw_delay_min"]
    delay_for_engine = d_info["engine_delay_min"]
    delay_src = d_info["source"]
    last_seen = d_info["last_seen_at"]
    live1 = d_info["is_live"]

    if delay_src == "cached-live":
        notes.append("leg1 live feed temporarily missing; holding recent cached live delay with staleness buffer")
    elif delay_src == "history-prior":
        notes.append("leg1 has no live delay; using historical average")
    elif delay_src == "none":
        notes.append("leg1 has no live delay or history; assuming on time")

    # 5) leg2 own delay (partial credit) -> effective departure
    delay2 = first(s2, ["delayDeparture"])
    if delay2 is None and d2.get("isLive"):
        delay2 = d2.get("delayMinutes")
    delay2 = max(float(delay2 or 0), 0.0) * LEG2_DELAY_CREDIT
    eff_dep = sched_dep_t + timedelta(minutes=delay2)

    # 6) platform mismatch -> longer walk
    p1, p2 = s1.get("platform"), s2.get("platform")
    extra_var = 4 if (p1 and p2 and str(p1) != str(p2)) else 0

    # 7) weather at predicted arrival
    lat, lon = station_coords(key, station, s1, notes)
    weather = {"visibility_m": None}
    if lat is not None:
        try:
            weather = fetch_visibility(lat, lon, sched_arr + timedelta(minutes=delay))
        except ApiError as e:
            notes.append(f"weather unavailable ({e}); fog penalty skipped")

    # 8) run engine (without raw leg2_alternatives first, then fetch backups only when margin < watch_margin_min)
    required_transfer = float(transfer_min) + float(variance_min) + extra_var
    trip = {
        "leg1_train": leg1,
        "leg1_sched_arrival": de.iso(sched_arr),
        "leg2_train": leg2,
        "leg2_departure": de.iso(eff_dep),
        "transfer_station": station,
        "platform_transfer_min": transfer_min,
        "platform_variance_min": variance_min + extra_var,
        "watch_margin_min": watch_margin_min,
        "leg2_alternatives": [],
    }
    tel = {"delay_min": delay_for_engine, "last_seen_at": last_seen if live1 else de.iso(now)}
    res = de.evaluate(trip, tel, weather, profile or de.DEFAULT_PROFILE, now)

    target_dest = dest or ((d2.get("train") or {}).get("destination") or {}).get("code")
    backups = []
    backup_meta = {"dest": target_dest, "window_hr": MAX_BACKUP_WINDOW_HR, "raw_trains_seen": 0, "skipped": True}
    fallback = None
    if res["margin_min"] < watch_margin_min:
        backups, b_meta = fetch_backups(
            key,
            station,
            target_dest,
            eff_dep,
            leg2,
            d2.get("trainName") or "",
            de.parse_ts(res["predicted_arrival"]),
            required_transfer,
            notes,
        )
        backup_meta = {**b_meta, "skipped": False}
        fallback = backups[0] if backups else None
    else:
        notes.append(f"backup search skipped (margin {res['margin_min']}m >= watch threshold {watch_margin_min}m)")

    conf = min(confidence(res["last_seen_age_sec"]), d_info["confidence_cap"])
    if not live1:
        notes.append("leg1 is not live yet (future run): delay predicted from history, so confidence is capped")

    return {
        "score": margin_to_score(res["margin_min"]),
        "verdict": res["state"],
        "margin_min": res["margin_min"],
        "confidence": conf,
        "predicted_arrival": res["predicted_arrival"],
        "leg1": {
            "train": leg1,
            "name": d1.get("trainName"),
            "run_start_date": d1.get("startDate"),
            "scheduled_arrival": de.iso(sched_arr),
            "delay_min": delay,
            "delay_source": delay_src,
            "platform": p1,
            "last_updated": last_seen,
            "feed_age_sec": res["last_seen_age_sec"],
        },
        "leg2": {
            "train": leg2,
            "name": d2.get("trainName"),
            "run_start_date": d2.get("startDate"),
            "scheduled_departure": de.iso(sched_dep_t),
            "effective_departure": de.iso(eff_dep),
            "delay_credit_min": round(delay2, 1),
            "platform": p2,
        },
        "history": hist_info,
        "weather": {**weather, "lat": lat, "lon": lon},
        "breakdown": res["components"],
        "fallback": fallback,
        "fallbacks": backups,
        "backup_meta": backup_meta,
        "warnings": warnings,
        "notes": notes,
    }


# ---------------------------------------------------------------- output
def pretty(r, leg1, leg2, station):
    if r.get("margin_min") is None:
        lines = [
            f"{leg1} -> {leg2} @ {station}",
            f"SCORE   0/100 [....................]  {r.get('verdict') or de.MISSED} - {r.get('reason', 'unavailable')}",
        ]
        lines += [f"WARNING: {x}" for x in r.get("warnings") or []]
        lines += [f"note: {x}" for x in r.get("notes") or []]
        return "\n".join(lines)

    b, l1, l2, h, w = r["breakdown"], r["leg1"], r["leg2"], r["history"], r["weather"]
    bar = "#" * (r["score"] // 5) + "." * (20 - r["score"] // 5)
    L = [
        f"{leg1} {l1['name'] or ''} -> {leg2} {l2['name'] or ''} @ {station}",
        f"SCORE {r['score']:>3}/100 [{bar}]  {r['verdict']}  (confidence {r['confidence']:.2f})",
        f"margin {r['margin_min']} min | predicted arrival {fmt_both(r['predicted_arrival'])}",
        f"leg1 run started {l1['run_start_date']}, leg2 run started {l2['run_start_date']}",
        f"leg2 departs {fmt_both(l2['effective_departure'])}",
        f"leg1 delay {l1['delay_min']} min ({l1['delay_source']}), feed age {l1['feed_age_sec']}s",
        "history: "
        + (
            f"avg delay at station {h['avg_delay_at_station']} min, typical recovery "
            f"{h['typical_recovery_min']} / drift {h['typical_drift_min']}, punctuality {h['punctuality_pct']}%"
            if h.get("available")
            else "n/a"
        ),
        f"weather: visibility {w['visibility_m']} m (code {w.get('weather_code')})",
        f"adjustments: recovery -{b['recovery_credit_min']}  fog +{b['fog_penalty_min']}  "
        f"stale +{b['staleness_buffer_min']}  (need {b['required_transfer_min']} min to transfer)",
    ]

    backups = r.get("fallbacks") or []
    bm = r.get("backup_meta") or {}
    if backups:
        L.append("backups:")
        for fb in backups:
            L.append(
                f"  - {fb['name']} ({fb['train_no']}) -> {fb.get('to') or ''} | "
                f"dep {fmt_both(fb['departure'])} | margin {fb['margin_min']} min"
            )
    elif bm.get("skipped"):
        L.append("backups: not needed (margin above watch threshold)")
    else:
        L.append(
            f"backups: none within {bm.get('window_hr', MAX_BACKUP_WINDOW_HR)}h "
            f"(checked {station} -> {bm.get('dest') or '?'}, {bm.get('raw_trains_seen', 0)} trains seen)"
        )

    L += [f"WARNING: {x}" for x in r["warnings"]] + [f"note: {x}" for x in r["notes"]]
    return "\n".join(L)


def suggest(station, key, limit=60):
    """List trains halting at a station with timetable times -> pick real leg1/leg2 pairs."""
    data = rr(f"/stations/{station.upper()}/trains", key)
    rows = []
    for t in data.get("trains", []):
        st = t.get("stop") or {}
        if st.get("isHalt") is False:
            continue
        rows.append((
            st.get("arrival") or "--:--",
            st.get("departure") or "--:--",
            t["train"]["number"],
            t["train"].get("name", ""),
            (t["train"].get("destination") or {}).get("code", ""),
        ))
    rows.sort()
    print(f"Trains halting at {data['station'].get('name', station)} ({station.upper()}): {len(rows)} (showing {min(limit, len(rows))})")
    print("ARR    DEP    NUMBER  TO     NAME")
    for a, d, n, name, dest in rows[:limit]:
        print(f"{a:<6} {d:<6} {n:<7} {dest:<6} {name}")
    print("\nPick leg1 with an ARR time, and leg2 with a DEP time 20-120 min later, then run:")
    print(f"  python live_score.py <leg1> <leg2> {station.upper()}")


def main():
    p = argparse.ArgumentParser(description="Fog Mode live connection scorer")
    p.add_argument("leg1", nargs="?")
    p.add_argument("leg2", nargs="?")
    p.add_argument("station", nargs="?")
    p.add_argument("--dest", help="target destination station code for backup train search (default: leg2 destination)")
    p.add_argument("--suggest", metavar="STATION", help="list trains halting at a station (to pick a pair)")
    p.add_argument("--leg1-date", help="journey START date YYYY-MM-DD (default: current run)")
    p.add_argument("--leg2-date", help="journey START date YYYY-MM-DD (default: auto-pick run after leg1)")
    p.add_argument("--transfer", type=float, default=10)
    p.add_argument("--variance", type=float, default=3)
    p.add_argument("--watch-margin", type=float, default=25)
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    if a.suggest:
        try:
            return suggest(a.suggest, load_key())
        except ApiError as e:
            raise SystemExit(f"error: {e}")
    if not (a.leg1 and a.leg2 and a.station):
        p.error("need: leg1 leg2 station  (or --suggest STATION)")
    try:
        r = live_connection_score(
            a.leg1,
            a.leg2,
            a.station,
            dest=a.dest,
            leg1_date=a.leg1_date,
            leg2_date=a.leg2_date,
            transfer_min=a.transfer,
            variance_min=a.variance,
            watch_margin_min=a.watch_margin,
        )
    except ApiError as e:
        raise SystemExit(f"error: {e}")
    print(json.dumps(r, indent=2) if a.json else pretty(r, a.leg1, a.leg2, a.station))


if __name__ == "__main__":
    main()
