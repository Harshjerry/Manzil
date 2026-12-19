"""Pure, deterministic connection-risk engine. 

Supports both same-station transfers (walk) and cross-station transfers (< 25 km by default)
across three modes: cab (right-skewed road + forecast-fog penalty), metro (headway variance,
fog-immune), and connecting train (discrete timetable + delay propagation).

Models leg-1 ARRIVAL delay and leg-2 DEPARTURE delay as distributions (split-normal core +
rare long tail) and returns P(arrival + transfer <= departure).  Evidence used, in order of trust:
  observed at the station  >  live delay (+ trend, + this train's usual gain/recovery, + the
  empirical relation learned from its past runs)  >  past-run history  >  generic prior.
All numbers in PARAMS are priors; calibrate.py fits them from logged outcomes.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from statistics import NormalDist

SAFE, WATCH, STALE, AT_RISK, MISSED = "SAFE", "WATCH", "LOW_CONFIDENCE_STALE", "AT_RISK", "MISSED"
SEVERITY = {SAFE: 0, WATCH: 1, STALE: 2, AT_RISK: 3, MISSED: 4}
ALERT_STATES = {STALE, AT_RISK, MISSED}   # WATCH is dashboard-only

DEFAULTS = {
    "platform_transfer_min": 10.0, "platform_variance_min": 3.0,
    "p_safe": 0.90, "p_risk": 0.70, "p_missed": 0.05,
    "hyst": {"safe": 0.03, "risk": 0.05, "missed": 0.07},   # probability deadbands
    "stale_critical_sec": 600,
    "max_transfer_km": 25.0,
}
PARAMS = {
    "sigma_scale": 1.0,        # calibrate.py
    "bias_min": 0.0,           # calibrate.py (added to leg-1 expected delay while still en route)
    "tail_prob": 0.04, "tail_mean_min": 60.0,
    "history_weight": 0.6,     # share of the usual gain/recovery on the remaining stretch applied
    "trend_weight": 0.4, "trend_max_hr": 3.0,
    "live_decay_hr": 8.0,      # beyond this, live delay says little -> lean on history
    "emp_prior_n": 10.0,       # pseudo-count when blending empirical fit with the parametric model
    "leg2_hist_weight": 0.5,   # trust in leg-2's average delay when it is not live
    "fusion_infl": 0.3,        # variance inflation per extra evidence source (errors are correlated)
    "outlier_z": 3.0,          # soften history weight when live delay diverges sharply (fog/incident)
}
# (sigma_late const, per sqrt(hr), sigma_early const, per sqrt(hr), cap_late, cap_early)
_SIG = {"arrival": (2.5, 6.0, 1.5, 3.0, 45.0, 25.0), "departure": (3.0, 6.0, 2.0, 3.0, 45.0, 25.0)}

_FOG_RATE = [(50, 16.0), (200, 11.0), (500, 6.0), (1000, 2.0), (2000, 0.0)]       # min per hour exposed
_FOG_RECOVERY = [(300, 0.0), (500, 0.35), (1000, 0.75), (2000, 1.0)]               # x timetable recovery
_CAB_FOG_MULT = [(100, 1.45), (300, 1.25), (600, 1.12), (1000, 1.0)]               # drive-time multiplier
_STALE_SIGMA = [(0, 0.0), (120, 0.0), (300, 2.0), (600, 5.5), (900, 8.5), (1800, 12.0)]
_CONF_AGE = [(0, 1.0), (120, 1.0), (300, 0.94), (600, 0.82), (900, 0.70), (1800, 0.50)]

_N = NormalDist()
_Z = [_N.inv_cdf((i + 0.5) / 21) for i in range(21)]
_TQ = [_N.inv_cdf((i + 0.5) / 5) for i in range(5)]          # continuous transfer quadrature
_CQ = (-0.9674, 0.0, 0.9674)                                 # connecting-train delay 3-pt grid


# ---------- helpers ----------
def interp(x, pts):
    if len(pts) > 1 and any(pts[i][0] > pts[i + 1][0] for i in range(len(pts) - 1)):
        pts = sorted(pts)
    if x <= pts[0][0]:
        return float(pts[0][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return float(y0 + (x - x0) / (x1 - x0) * (y1 - y0))
    return float(pts[-1][1])


def parse_ts(s) -> datetime:
    dt = s if isinstance(s, datetime) else datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt): return dt.astimezone(timezone.utc).isoformat()
def minutes_between(a, b): return (b - a).total_seconds() / 60.0
def fog_rate_min_per_hr(v): return 0.0 if v is None else interp(float(v), _FOG_RATE)
def fog_recovery_factor(v): return 1.0 if v is None else interp(float(v), _FOG_RECOVERY)
def staleness_sigma_min(age): return 10.0 if age is None else interp(max(age, 0.0), _STALE_SIGMA)
def confidence_from_age(age): return 0.5 if age is None else round(interp(max(age, 0.0), _CONF_AGE), 3)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def fog_penalty_min(v, exposure_hr=1.0, cap=40.0):
    return 0.0 if v is None or exposure_hr <= 0 else min(fog_rate_min_per_hr(v) * exposure_hr, cap)


def cab_fog_multiplier(v, horizon_hr=1.0, live_traffic=False):
    """Smooth road-time multiplier for surface fog. If live traffic is already fresh and arrival is
    imminent (<= 30 min), current fog is mostly baked into traffic duration already."""
    if v is None:
        return 1.0
    raw = interp(float(v), _CAB_FOG_MULT)
    if live_traffic and horizon_hr <= 0.5:
        return 1.0 + 0.25 * (raw - 1.0)
    if live_traffic and horizon_hr < 1.5:
        frac = 0.25 + 0.75 * ((horizon_hr - 0.5) / 1.0)
        return 1.0 + frac * (raw - 1.0)
    return raw


# ---------- delay distributions ----------
def _clamp(v, lo, hi): return max(lo, min(hi, v))


def _cdf_split(x, se, sl):
    se, sl = max(se, 1e-6), max(sl, 1e-6)
    if x <= 0:
        return 2.0 * se / (se + sl) * _N.cdf(x / se)
    return (se + sl * (2.0 * _N.cdf(x / sl) - 1.0)) / (se + sl)


def _median_offset(se, sl, tail, tm):
    """How far the MEDIAN sits above the MODE for this skewed shape (shape is shift-invariant)."""
    return quantile({"mu": 0.0, "se": se, "sl": sl, "tail": tail, "tail_mean": tm}, 0.5)


def _mean_to_median(mean, se, sl, tail, tm):
    """An average delay is a MEAN; skew and the tail pull it above the median. Convert."""
    mode = mean - math.sqrt(2 / math.pi) * (sl - se) - tail * tm
    return mode + _median_offset(se, sl, tail, tm)


def fuse(estimates, infl=0.3, floor=2.0):
    """Precision-weighted (inverse-variance) fusion of independent-ish delay estimates.
    estimate = (name, median_min, sigma_min, skew_ratio).  Errors are correlated (same train, same
    day), so the fused variance is inflated by (1 + infl*(k-1)) instead of trusting 1/sum(w)."""
    w = [1.0 / max(s, 0.5) ** 2 for _, _, s, _ in estimates]
    W = sum(w)
    mu = sum(wi * m for wi, (_, m, _, _) in zip(w, estimates)) / W
    sigma = max(math.sqrt(1.0 / W) * math.sqrt(1 + infl * (len(estimates) - 1)), floor)
    kappa = _clamp(sum(wi * r for wi, (_, _, _, r) in zip(w, estimates)) / W, 1.0, 4.0)
    share = {n: round(wi / W, 2) for wi, (n, _, _, _) in zip(w, estimates)}
    return mu, sigma * 2 / (1 + kappa), sigma * 2 * kappa / (1 + kappa), share


def delay_model(kind, d, hist, now, sched, vis=None, params=None):
    """kind: 'arrival' | 'departure'.
    d    = {delay_min, source, last_seen_at, trend_min_per_hr, emp, phys, station}
    hist = {meet, here, rem_frac, sigma, n, ontime_rate, max_delay, samples}
    Every evidence source becomes an estimate (median, sigma); they are fused by inverse variance."""
    p = {**PARAMS, **(params or {})}
    hist, src = hist or {}, d.get("source", "live")
    delay = float(d.get("delay_min") or 0.0)
    ls = d.get("last_seen_at")
    age = None if not ls else max((now - parse_ts(ls)).total_seconds(), 0.0)
    base = {"tail": 0.0, "tail_mean": p["tail_mean_min"], "horizon_hr": 0.0, "age_sec": age,
            "fog_min": 0.0, "source": src, "floor": None, "n_emp": 0, "kind": kind, "evidence": {}}
    if src == "observed":
        return {**base, "mu": delay, "se": 0.0, "sl": 0.0}

    tm = _clamp(0.8 * float(hist["max_delay"]), 30.0, 90.0) if hist.get("max_delay") else p["tail_mean_min"]
    est = []
    # ---- evidence 1: past performance (day-of-week average from the overlay, or own recent runs)
    samples = sorted(hist.get("samples") or [])
    meet = hist.get("meet")
    has_hist = len(samples) >= 5 or meet is not None
    if len(samples) >= 5:
        q = lambda f: samples[min(int(f * len(samples)), len(samples) - 1)]
        h_med, h_se, h_sl = q(0.5), max(q(0.5) - q(0.16), 5.0), max(q(0.84) - q(0.5), 8.0)
        n_h = len(samples)
    elif meet is not None:
        ot = hist.get("ontime_rate")
        sig = hist.get("sigma") or 20.0
        if ot is not None:
            sig = 5.0 + 30.0 * (1.0 - ot)
        h_se, h_sl = max(0.4 * float(meet), 8.0), max(0.8 * float(meet), sig)
        h_med = max(_mean_to_median(float(meet), h_se, h_sl, p["tail_prob"], tm), 0.0)
        n_h = hist.get("n") or 6
    else:
        h_med, h_se, h_sl, n_h = 0.0, 10.0, 40.0, 3
        if kind == "departure" and src not in ("live", "cached-live"):
            return {**base, "mu": 0.0, "se": 1.0, "sl": 1.0, "evidence": {"assumed on time": 1.0}}
    if kind == "departure":
        h_med *= p["leg2_hist_weight"]
    infl_n = math.sqrt(1.0 + 1.0 / max(n_h, 1))          # few samples -> wider
    h_sig = 0.5 * (h_se + h_sl) * infl_n

    h_exp = max(minutes_between(now, sched + timedelta(minutes=delay)) / 60.0, 0.0)
    exposure = 1.0
    if src in ("live", "cached-live"):
        a0, a1, b0, b1, cap_l, cap_e = _SIG[kind]
        live_sl = min(a0 + a1 * math.sqrt(h_exp), cap_l)
        live_se = min(b0 + b1 * math.sqrt(h_exp), cap_e)
        if age is None or age > 120:                       # ageing reading -> wider
            extra = staleness_sigma_min(age)
            live_sl, live_se = live_sl + extra, live_se + extra / 2
        terms = []
        if meet is not None and hist.get("here") is not None:
            terms.append((float(meet) - float(hist["here"])) * float(hist.get("rem_frac", min(h_exp, 1.0)))
                         * p["history_weight"])
        tr = d.get("trend_min_per_hr")
        if tr is not None:
            terms.append(_clamp(float(tr), -15.0, 25.0) * min(h_exp, p["trend_max_hr"]) * p["trend_weight"])
        change = sum(terms) / len(terms) if terms else 0.0
        if change < 0:
            change *= fog_recovery_factor(vis)             # fog suppresses recovery
        mu_l = max(delay + change, 0.0)
        est.append(("live delay", mu_l, 0.5 * (live_se + live_sl), live_sl / live_se))
        emp = d.get("emp")
        if emp and emp.get("n", 0) >= 8:                   # learned from this train's own past runs
            est.append(("fitted past runs", emp["mu"], 0.5 * (emp["se"] + emp["sl"]), emp["sl"] / emp["se"]))
            base["n_emp"] = emp["n"]
        if has_hist:
            z_div = abs(mu_l - h_med) / max(h_sig, 5.0)
            if z_div > p["outlier_z"]:
                # Regime shift (e.g. heavy fog / incident): don't drag live delay back to a sunny average.
                h_sig *= (z_div / p["outlier_z"]) ** 2
            est.append(("history", h_med, h_sig, h_sl / h_se))
        exposure = min(h_exp, 1.5)
        base["horizon_hr"] = h_exp
        if age is not None and age < 300 and src == "live":
            overdue = minutes_between(sched, now)
            if overdue > 0:
                base["floor"] = overdue                    # overdue & unseen => cannot have arrived yet
    else:
        est.append(("history", h_med, h_sig, h_sl / h_se))
        base["horizon_hr"] = h_exp

    mu, se, sl, share = fuse(est, p["fusion_infl"])
    fog = fog_penalty_min(vis, exposure) if kind == "arrival" else 0.0
    sc = p["sigma_scale"]
    se_f, sl_f = se * sc, (sl + 0.5 * fog) * sc
    tail = p["tail_prob"] * min(max(exposure, 0.3), 1.0) * (1.5 if fog > 0 else 1.0)
    median = mu + fog + (p["bias_min"] if kind == "arrival" else 0.0) * min(exposure, 1.0)
    mode = median - _median_offset(se_f, sl_f, tail, tm)    # everything above is a MEDIAN; store the mode
    return {**base, "mu": mode, "se": se_f, "sl": sl_f, "tail": tail, "tail_mean": tm,
            "fog_min": fog, "evidence": share}


def _cdf(x, m, extra_sd=0.0):
    se, sl = math.hypot(m["se"], extra_sd) or 1e-6, math.hypot(m["sl"], extra_sd) or 1e-6
    d = x - m["mu"]
    core = _cdf_split(d, se, sl)
    tail = 0.0 if d <= 0 else 1.0 - math.exp(-d / m["tail_mean"])
    return (1.0 - m["tail"]) * core + m["tail"] * tail


def quantile(m, q):
    if m["se"] == 0 and m["sl"] == 0:
        return m["mu"]
    q = _clamp(q, 1e-6, 1.0 - 1e-6)
    lo, hi = m["mu"] - 200.0, m["mu"] + 1500.0
    for _ in range(60):
        mid = (lo + hi) * 0.5
        if _cdf(mid, m) < q:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-3:
            break
    return (lo + hi) * 0.5


def expected(m):
    if m["se"] == 0 and m["sl"] == 0:
        return m["mu"]
    return m["mu"] + math.sqrt(2 / math.pi) * (m["sl"] - m["se"]) + m["tail"] * m["tail_mean"]


def _cond_quantiles(A, n=15):
    if A["se"] == 0 and A["sl"] == 0:
        return [A["mu"]]
    f = A.get("floor")
    fl = _cdf(f, A) if f is not None else 0.0
    if 1.0 - fl < 1e-9:
        return [float(f)]
    return [quantile(A, fl + (1.0 - fl) * ((i + 0.5) / n)) for i in range(n)]


def departure_points(B):
    """B: leg-2 model, or {'exact': minutes}. Uses quantiles so B's late tail is included."""
    if "exact" in B:
        return [float(B["exact"])]
    lo = max(B.get("floor") or 0.0, 0.0)
    if B["se"] == 0 and B["sl"] == 0:
        return [max(B["mu"], lo)]
    fl = _cdf(lo, B) if B.get("floor") is not None and lo > 0 else 0.0
    if 1.0 - fl < 1e-9:
        return [lo + 0.5]
    bump = 0.5 if B.get("floor") is not None else 0.0
    return [max(quantile(B, fl + (1.0 - fl) * ((i + 0.5) / len(_Z))), lo + bump, 0.0) for i in range(len(_Z))]


def _p_connect_pts(A, pts, gap_min, walk_min, walk_sd) -> float:
    f = A.get("floor")
    fl = _cdf(f, A, walk_sd) if f is not None else 0.0
    tot = 0.0
    for b in pts:
        x = gap_min + b - walk_min
        v = _cdf(x, A, walk_sd)
        if f is not None:
            v = 1.0 if 1 - fl < 1e-9 and x >= f else (max(v - fl, 0.0) / (1 - fl) if 1 - fl >= 1e-9 else 0.0)
        tot += v
    return min(max(tot / len(pts), 0.0), 1.0)


def p_connect(A, B, gap_min, walk_min, walk_sd) -> float:
    """gap_min = scheduled leg-2 departure - scheduled leg-1 arrival."""
    return _p_connect_pts(A, departure_points(B), gap_min, walk_min, walk_sd)


def p_connect_continuous(A, B, gap_min, t_mu, t_se, t_sl, floor_min=5.0, *, b_pts=None) -> float:
    """Split-normal quadrature over transfer duration T (skewed right for cab traffic, symmetric for metro)."""
    pts = b_pts if b_pts is not None else departure_points(B)
    if t_se <= 0 and t_sl <= 0:
        return _p_connect_pts(A, pts, gap_min, t_mu, 0.5)
    tot = 0.0
    for z in _TQ:
        t = max(t_mu + z * (t_se if z < 0 else t_sl), floor_min)
        tot += _p_connect_pts(A, pts, gap_min, t, 0.5)
    return min(max(tot / len(_TQ), 0.0), 1.0)


def p_connect_via_trains(A, B, opt, vis=None, *, b_pts=None, e_arr=None):
    """Exact discrete-schedule scoring across candidate inter-station connecting trains.
    For each (leg1 arrival quantile a, leg2 departure quantile b), selects the best reachable
    connecting train while propagating each connecting train's departure delay to its arrival."""
    e_arr_val = expected(A) if e_arr is None else float(e_arr)
    walk_arr = float(opt.get("walk_arr_min", 8.0))
    walk_dep = float(opt.get("walk_dep_min", 10.0))
    trains = sorted(
        opt.get("trains") or [],
        key=lambda c: (
            0 if (float(c.get("gap_1c", 0)) + max(float(c.get("delay_min") or 0.0), 0.0)) >= e_arr_val - 25.0 else 1,
            float(c.get("gap_1c", 0)) + max(float(c.get("delay_min") or 0.0), 0.0),
        ),
    )[:12]
    if not trains:
        return 0.0, None, []

    a_pts = _cond_quantiles(A, n=15)
    pts_b = b_pts if b_pts is not None else departure_points(B)
    denom = len(a_pts) * len(pts_b)

    prep = []
    for c in trains:
        is_live = bool(c.get("delay_is_live"))
        c_delay = max(float(c.get("delay_min") or 0.0), 0.0)
        se_dep = float(c["se_dep"]) if c.get("se_dep") is not None else (1.5 if is_live else 2.0)
        sl_dep = float(c["sl_dep"]) if c.get("sl_dep") is not None else (4.0 if is_live else 10.0)
        run_se = float(c.get("run_se") or 1.0)
        run_sl = float(c.get("run_sl") or 5.0)
        ride = max(float(c.get("ride_min") or 20.0), 5.0)
        c_fog = min(fog_penalty_min(vis, max(ride / 60.0, 0.1)), 15.0)
        dep_grid = [c_delay] if (se_dep == 0 and sl_dep == 0) else [
            max(c_delay + z * (se_dep if z < 0 else sl_dep), 0.0) for z in _CQ
        ]
        prep.append((c, dep_grid, c_fog, run_se, run_sl, ride))

    solo_sum = [0.0] * len(prep)
    best_sum = 0.0
    for a in a_pts:
        need_dep = a + walk_arr
        for b in pts_b:
            best_ab = 0.0
            for idx, (c, dep_grid, c_fog, run_se, run_sl, _) in enumerate(prep):
                g1, g2 = float(c["gap_1c"]), float(c["gap_c2"])
                acc = 0.0
                for d_c in dep_grid:
                    if need_dep <= g1 + d_c:
                        acc += _cdf_split(g2 + b - d_c - c_fog - walk_dep, run_se, run_sl)
                p_c = acc / len(dep_grid)
                solo_sum[idx] += p_c
                if p_c > best_ab:
                    best_ab = p_c
            best_sum += best_ab

    ranked = []
    for idx, (c, _, c_fog, _, _, ride) in enumerate(prep):
        from_sched = float(c["gap_1c"]) + max(float(c.get("delay_min") or 0.0), 0.0) + ride + c_fog + walk_dep
        from_arr = max(from_sched - e_arr_val, walk_arr + ride + c_fog + walk_dep)
        ranked.append({
            **c,
            "fog_extra_min": round(c_fog, 1),
            "probability": round(min(max(solo_sum[idx] / denom, 0.0), 1.0), 4),
            "total_from_sched_arr_min": round(from_sched, 1),
            "total_from_arr_min": round(from_arr, 1),
        })
    ranked.sort(key=lambda x: (-x["probability"], x["total_from_arr_min"]))
    return round(min(max(best_sum / denom, 0.0), 1.0), 4), (ranked[0] if ranked else None), ranked[:3]


def score_transfer_option(A, B, gap_min, opt, vis=None, horizon_hr=1.0, *, b_pts=None, e_arr=None):
    """Evaluate one transfer option dict into a uniform result record."""
    mode = opt.get("mode", "walk")
    src = opt.get("source", "estimated")
    if opt.get("available") is False:
        return {"mode": mode, "available": False, "source": src, "reason": opt.get("reason") or "unavailable",
                "probability": None, "expected_transfer_min": None, "p90_transfer_min": None,
                "fog_extra_min": 0.0, "provider": opt.get("provider")}

    pts_b = b_pts if b_pts is not None else departure_points(B)
    if mode == "walk":
        w, sd = float(opt["transfer_min"]), max(float(opt.get("variance_min", 3.0)), 0.5)
        prob = _p_connect_pts(A, pts_b, gap_min, w, sd)
        return {"mode": "walk", "available": True, "source": src, "probability": round(prob, 4),
                "expected_transfer_min": round(w, 1), "p90_transfer_min": round(w + 1.2816 * sd, 1),
                "t_se": round(sd, 1), "t_sl": round(sd, 1), "fog_extra_min": 0.0}

    if mode == "cab":
        drive = max(float(opt["drive_min"]), 2.0)
        is_live = src == "live_traffic"
        fmult = cab_fog_multiplier(vis, horizon_hr, live_traffic=is_live)
        drive_eff = drive * fmult
        fog_extra = drive_eff - drive
        exit_m = float(opt.get("exit_min", 7.0))
        wait_m = float(opt.get("pickup_wait_min", 6.0))
        entry_m = float(opt.get("entry_min", 8.0))
        t_mu = exit_m + wait_m + drive_eff + entry_m
        cong_ratio = float(opt.get("traffic_ratio") or 1.0)
        if is_live:
            t_se = max(0.12 * drive_eff + 2.0, 3.0)
            t_sl = max((0.25 if cong_ratio >= 1.25 else 0.30) * drive_eff + 4.0 + 0.5 * fog_extra, 5.0)
        elif src == "approximated_traffic":
            t_se = max(0.15 * drive_eff + 2.5, 3.5)
            t_sl = max(0.35 * drive_eff + 5.0 + 0.5 * fog_extra, 6.5)
        else:
            t_se = max(0.20 * drive_eff + 3.0, 4.0)
            t_sl = max(0.45 * drive_eff + 6.0 + 0.5 * fog_extra, 8.0)
        prob = p_connect_continuous(A, B, gap_min, t_mu, t_se, t_sl, floor_min=5.0, b_pts=pts_b)
        t_exp = t_mu + math.sqrt(2 / math.pi) * (t_sl - t_se) * 0.5
        return {"mode": "cab", "available": True, "source": src, "provider": opt.get("provider"),
                "distance_km": opt.get("distance_km"), "drive_min": round(drive, 1),
                "drive_eff_min": round(drive_eff, 1), "exit_min": round(exit_m, 1),
                "pickup_wait_min": round(wait_m, 1), "entry_min": round(entry_m, 1),
                "fog_extra_min": round(fog_extra, 1), "t_mu": round(t_mu, 1),
                "t_se": round(t_se, 1), "t_sl": round(t_sl, 1),
                "expected_transfer_min": round(t_exp, 1), "p90_transfer_min": round(t_mu + 1.2816 * t_sl, 1),
                "probability": round(prob, 4)}

    if mode == "metro":
        ride = max(float(opt["ride_min"]), 2.0)
        headway = max(float(opt.get("headway_min", 7.0)), 1.0)
        interchanges = int(opt.get("interchanges", 0))
        walk_in = float(opt.get("walk_to_metro_min", 6.0))
        security = float(opt.get("security_min", 5.0))
        inter_m = float(opt.get("interchange_min", 5.0 * interchanges))
        walk_out = float(opt.get("walk_to_leg2_min", 8.0))
        wait_mean = 0.5 * headway
        wait_sd = headway / math.sqrt(12.0)
        t_mu = walk_in + security + wait_mean + ride + inter_m + walk_out
        t_se = math.hypot(wait_sd, 2.5)
        t_sl = math.hypot(wait_sd, 4.0 + 2.0 * interchanges)
        prob = p_connect_continuous(A, B, gap_min, t_mu, t_se, t_sl, floor_min=5.0, b_pts=pts_b)
        return {"mode": "metro", "available": True, "source": src, "provider": opt.get("provider"),
                "line": opt.get("line"), "ride_min": round(ride, 1), "headway_min": round(headway, 1),
                "interchanges": interchanges, "fog_extra_min": 0.0,
                "t_mu": round(t_mu, 1), "t_se": round(t_se, 1), "t_sl": round(t_sl, 1),
                "expected_transfer_min": round(t_mu, 1), "p90_transfer_min": round(t_mu + 1.2816 * t_sl, 1),
                "probability": round(prob, 4)}

    if mode == "connecting_train":
        prob, best_tr, top = p_connect_via_trains(A, B, opt, vis, b_pts=pts_b, e_arr=e_arr)
        if not best_tr:
            return {"mode": "connecting_train", "available": False, "source": src,
                    "reason": "no connecting trains in window", "probability": None,
                    "expected_transfer_min": None, "p90_transfer_min": None, "fog_extra_min": 0.0}
        return {"mode": "connecting_train", "available": True, "source": src,
                "provider": opt.get("provider", "railradar"),
                "train_no": best_tr.get("train_no"), "train_name": best_tr.get("name"),
                "departure": best_tr.get("departure"), "arrival": best_tr.get("arrival"),
                "live_delay_min": best_tr.get("delay_min") if best_tr.get("delay_is_live") else None,
                "fog_extra_min": best_tr.get("fog_extra_min", 0.0),
                "candidates": top,
                "total_from_sched_arr_min": best_tr["total_from_sched_arr_min"],
                "expected_transfer_min": best_tr["total_from_arr_min"],
                "p90_transfer_min": round(best_tr["total_from_arr_min"] + 12.0, 1),
                "probability": prob}

    raise ValueError(f"unknown transfer mode: {mode}")


def evaluate_transfer_options(A, B, gap_min, transfer_options, vis=None, horizon_hr=1.0, forced_mode=None,
                              *, b_pts=None, e_arr=None):
    """Score all supplied transfer options and pick the best mode (+ best fallback mode)."""
    pts_b = b_pts if b_pts is not None else departure_points(B)
    e_a = expected(A) if e_arr is None else float(e_arr)
    results = [score_transfer_option(A, B, gap_min, o, vis=vis, horizon_hr=horizon_hr, b_pts=pts_b, e_arr=e_a)
               for o in transfer_options]
    avail = [r for r in results if r["available"] and r["probability"] is not None]
    if not avail:
        raise ValueError("no viable transfer mode available")
    best_p = max(r["probability"] for r in avail)
    if best_p >= 0.97:
        safe_floor = max(0.97, best_p - 0.005)
        avail.sort(key=lambda r: (
            0 if r["probability"] >= safe_floor else 1,
            (r["expected_transfer_min"] or 1e9) if r["probability"] >= safe_floor else -r["probability"],
            -r["probability"],
            r.get("t_sl") or 0.0,
        ))
    else:
        avail.sort(key=lambda r: (-r["probability"], r["expected_transfer_min"] or 1e9, r.get("t_sl") or 0.0))
    chosen = avail[0]
    if forced_mode and forced_mode != "auto":
        match = [r for r in avail if r["mode"] == forced_mode]
        if match:
            chosen = match[0]
    fallback_mode = next((r for r in avail if r["mode"] != chosen["mode"]), None)
    return chosen, results, fallback_mode


def classify(prob, age_sec, src_a, *, stale_crit=600, prev_state=None, observed=False,
             p_safe=.90, p_risk=.70, p_missed=.05, hyst=None, transfer_estimated=False, margin_min=None):
    h = {**DEFAULTS["hyst"], **(hyst or {})}
    miss_t = p_missed + (h["missed"] if prev_state == MISSED else 0.0)
    risk_t = p_risk + (h["risk"] if prev_state == AT_RISK else 0.0)
    safe_t = p_safe + (h["safe"] if prev_state in (WATCH, AT_RISK, STALE) else 0.0)
    if prob < miss_t:
        return MISSED
    if prob < risk_t:
        return AT_RISK
    if not observed and src_a in ("live", "cached-live") and (age_sec is None or age_sec >= stale_crit):
        return STALE
    if prob < safe_t or src_a in ("none", "history"):   # no live evidence -> never better than WATCH
        return WATCH
    if transfer_estimated and (margin_min is None or margin_min < 25.0):
        return WATCH                                     # unverified road estimate cannot declare tight SAFE
    return SAFE


# ---------- main evaluation ----------
def evaluate(trip, leg1, leg2, weather, now, *, prev_state=None, params=None):
    """trip: leg1_sched_arrival, leg2_departure (SCHEDULED), walk/variance minutes, and optionally
    transfer_options (list of cab/metro/connecting_train dicts) + transfer_mode ('auto'|mode)."""
    g = lambda k: trip.get(k) if trip.get(k) is not None else DEFAULTS[k]
    now = parse_ts(now)
    s_arr, s_dep = parse_ts(trip["leg1_sched_arrival"]), parse_ts(trip["leg2_departure"])
    gap = minutes_between(s_arr, s_dep)
    walk, walk_sd = float(g("platform_transfer_min")), max(float(g("platform_variance_min")), 0.5)

    v = (weather or {}).get("visibility_m")
    v_eff = v if v is None else 0.5 * (v + (weather.get("approach_min_visibility_m") or v))
    A = delay_model("arrival", leg1, leg1.get("hist"), now, s_arr, v_eff, params)
    if leg2.get("departed"):
        B = {"exact": float(leg2.get("delay_min") or 0.0)}
    else:
        B = delay_model("departure", leg2, leg2.get("hist"), now, s_dep, None, params)

    observed = A["source"] == "observed"
    b_pts = departure_points(B)
    e_arr = expected(A)
    e_dep = sum(b_pts) / len(b_pts)
    raw_opts = trip.get("transfer_options")
    if raw_opts:
        chosen, all_opts, fb_mode = evaluate_transfer_options(
            A, B, gap, raw_opts, vis=v_eff, horizon_hr=A["horizon_hr"],
            forced_mode=trip.get("transfer_mode"), b_pts=b_pts, e_arr=e_arr)
        prob = chosen["probability"]
        eff_transfer = chosen["expected_transfer_min"]
        eff_sd = chosen.get("t_sl") or walk_sd
        transfer_source = chosen["source"]
        transfer_fog = chosen.get("fog_extra_min", 0.0)
        rec_mode = chosen["mode"]
    else:
        prob = _p_connect_pts(A, b_pts, gap, walk, walk_sd)
        chosen = score_transfer_option(
            A, B, gap, {"mode": "walk", "source": "platform", "transfer_min": walk, "variance_min": walk_sd},
            b_pts=b_pts, e_arr=e_arr)
        all_opts, fb_mode = [chosen], None
        eff_transfer, eff_sd = walk, walk_sd
        transfer_source, transfer_fog, rec_mode = "platform", 0.0, "walk"

    if leg2.get("departed") and not observed:
        prob = 0.0                       # it has left and the first train has not even arrived
    br = trip.get("base_rate")
    if br and not observed and A["source"] in ("history", "none") and br.get("n", 0) >= 5:
        w = br["n"] / (br["n"] + 10.0)           # no live data: lean on how this connection really did
        prob = w * float(br["p"]) + (1 - w) * prob
    prob *= 1.0 - min(max(float(trip.get("disrupt_prob") or 0.0), 0.0), 1.0)   # unannounced cancel/divert risk
    prob = round(prob if observed else min(prob, 0.99), 4)

    margin = gap + e_dep - e_arr - eff_transfer
    state = classify(prob, A["age_sec"], A["source"], stale_crit=float(g("stale_critical_sec")),
                     prev_state=prev_state, observed=observed, p_safe=g("p_safe"), p_risk=g("p_risk"),
                     p_missed=g("p_missed"), hyst=trip.get("hyst"),
                     transfer_estimated=(transfer_source == "estimated"), margin_min=margin)
    if leg2.get("departed") and not observed:
        state = MISSED

    eta50, eta90 = quantile(A, 0.5), quantile(A, 0.9)
    return {
        "state": state, "score": round(100 * prob), "catch_probability": prob,
        "margin_min": round(margin, 1),
        "predicted_arrival": iso(s_arr + timedelta(minutes=eta50)),
        "eta_p50": iso(s_arr + timedelta(minutes=eta50)),
        "eta_p90": iso(s_arr + timedelta(minutes=eta90)),
        "predicted_departure": iso(s_dep + timedelta(minutes=e_dep)),
        "minutes_to_junction": round(A["horizon_hr"] * 60, 1),
        "last_seen_age_sec": None if A["age_sec"] is None else round(A["age_sec"]),
        "is_stale": state == STALE, "already_arrived": observed,
        "model_a": A, "model_b": B, "gap_min": gap, "walk_min": eff_transfer, "walk_sd": eff_sd,
        "recommended_mode": rec_mode, "transfer_chosen": chosen,
        "transfer_options": all_opts, "fallback_mode": fb_mode,
        "components": {
            "reported_delay_min": round(float(leg1.get("delay_min") or 0), 1),
            "expected_arrival_delay_min": round(e_arr, 1),
            "expected_departure_delay_min": round(e_dep, 1),
            "fog_penalty_min": round(A["fog_min"], 1),
            "transfer_fog_extra_min": round(transfer_fog, 1),
            "visibility_m": v,
            "uncertainty_late_min": round(A["sl"], 1), "uncertainty_early_min": round(A["se"], 1),
            "past_runs_used": A["n_emp"], "required_transfer_min": round(eff_transfer, 1),
            "transfer_mode": rec_mode, "transfer_source": transfer_source,
            "inter_station_km": trip.get("inter_station_km"),
            "evidence_leg1": A["evidence"], "disrupt_prob": round(float(trip.get("disrupt_prob") or 0.0), 3),
        },
        "evaluated_at": iso(now),
    }


# ---------- anti-spam gate ----------
def gate(new_state, margin, minutes_to_junction, gate_state, now, persistence=2, cooldown_min=15,
         near_min=45, margin_drop_realert=10, *, prob=None, prob_drop_realert=0.15,
         is_observed=False, confidence=1.0):
    """Returns (should_alert, reason, new_gate_state)."""
    now = parse_ts(now)
    g = dict(gate_state or {})
    last = g.get("last_alert_state") or SAFE
    sev_new, sev_last = SEVERITY[new_state], SEVERITY.get(last, 0)
    count = g.get("pending_count", 0) + 1 if g.get("pending_state") == new_state else 1
    g["pending_state"], g["pending_count"] = new_state, count
    g["bad_streak"] = g.get("bad_streak", 0) + 1 if new_state in ALERT_STATES else 0
    elapsed = float("inf")
    if g.get("last_alert_at"):
        elapsed = minutes_between(parse_ts(g["last_alert_at"]), now)
        if elapsed < 0:
            elapsed = float("inf")
    active = bool(g.get("alert_active", sev_last >= SEVERITY[STALE]))

    def fire(reason):
        g.update(last_alert_state=new_state, last_alert_at=iso(now), alert_active=new_state in ALERT_STATES,
                 last_alert_margin=margin if margin is not None else g.get("last_alert_margin"),
                 last_alert_prob=prob if prob is not None else g.get("last_alert_prob"))
        return True, reason, g

    if new_state not in ALERT_STATES:
        if new_state == SAFE and active and count >= persistence:
            return fire("recovered")
        if count >= persistence and sev_last > sev_new:
            g["last_alert_state"] = new_state
        return False, "no-alert-state", g

    critical = is_observed or (minutes_to_junction is not None and minutes_to_junction <= near_min) \
        or (new_state == MISSED and confidence >= 0.85)
    if g["bad_streak"] < (1 if critical else persistence):
        return False, "debouncing", g
    if sev_new > sev_last:
        if elapsed < cooldown_min and new_state != MISSED:
            return False, "cooldown", g
        return fire("escalation")
    if sev_new == sev_last:
        if prob is not None and g.get("last_alert_prob") is not None:
            drop, thr = g["last_alert_prob"] - prob, prob_drop_realert
        elif margin is not None and g.get("last_alert_margin") is not None:   # 0.0 is a valid value
            drop, thr = g["last_alert_margin"] - margin, margin_drop_realert
        else:
            return False, "unchanged", g
        if drop >= 2 * thr or (drop >= thr and elapsed >= cooldown_min):
            return fire("margin_dropped")
        return False, "unchanged", g
    if count >= persistence:
        g["last_alert_state"] = new_state
    return False, "deescalated", g


def build_alert_message(trip, result, reason):
    arr_st = trip.get("arr_station") or trip["transfer_station"]
    dep_st = trip.get("dep_station") or trip["transfer_station"]
    loc = arr_st if arr_st == dep_st else f"{arr_st}->{dep_st}"
    subject = " ".join(f"[Fog Mode] {result['state']} - {trip['leg1_train']} -> {trip['leg2_train']} "
                       f"@ {loc}".split()).encode("ascii", "ignore").decode()[:100]
    c = result.get("components", {})
    lines = [f"State: {result['state']} ({reason})"]
    if result.get("catch_probability") is not None:
        lines.append(f"Chance of making the connection: {round(result['catch_probability'] * 100)}%")
    if result.get("reason"):
        lines.append(result["reason"])
    if result.get("recommended_mode") and result["recommended_mode"] != "walk":
        fbm = result.get("fallback_mode")
        fb_txt = f" | Alt mode: {fbm['mode']} ({round(fbm['probability'] * 100)}%)" if fbm else ""
        lines.append(f"Transfer: {result['recommended_mode']} (~{c.get('required_transfer_min')} min, "
                     f"{c.get('transfer_source')}){fb_txt}")
    if result.get("margin_min") is not None:
        lines += [f"Expected spare time: {result['margin_min']} min",
                  f"Leg-1 arrival: expected {result.get('eta_p50')} (bad case {result.get('eta_p90')})",
                  f"Delay now {c.get('reported_delay_min')}m | fog +{c.get('fog_penalty_min')}m | "
                  f"visibility {c.get('visibility_m')} m | feed age {result.get('last_seen_age_sec')}s"]
    fb = result.get("fallback")
    lines.append(f"Backup: {fb.get('name') or fb['train_no']} ({fb['train_no']}) departs {fb['departure']} "
                 f"(chance {round(fb['probability'] * 100)}%; seat availability NOT checked)"
                 if fb else "Backup: none found")
    return subject, "\n".join(lines)