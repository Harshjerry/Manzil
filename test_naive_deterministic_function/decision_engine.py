"""Pure, deterministic connection-risk engine. No AWS, no network.

Models leg-1 ARRIVAL delay and leg-2 DEPARTURE delay as distributions (split-normal core +
rare long tail) and returns P(arrival + walk <= departure).  Evidence used, in order of trust:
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
}
# (sigma_late const, per sqrt(hr), sigma_early const, per sqrt(hr), cap_late, cap_early)
_SIG = {"arrival": (2.5, 6.0, 1.5, 3.0, 45.0, 25.0), "departure": (3.0, 6.0, 2.0, 3.0, 45.0, 25.0)}

_FOG_RATE = [(50, 16.0), (200, 11.0), (500, 6.0), (1000, 2.0), (2000, 0.0)]       # min per hour exposed
_FOG_RECOVERY = [(300, 0.0), (500, 0.35), (1000, 0.75), (2000, 1.0)]               # x timetable recovery
_STALE_SIGMA = [(0, 0.0), (120, 0.0), (300, 2.0), (600, 5.5), (900, 8.5), (1800, 12.0)]
_CONF_AGE = [(0, 1.0), (120, 1.0), (300, 0.94), (600, 0.82), (900, 0.70), (1800, 0.50)]

_N = NormalDist()
_Z = [_N.inv_cdf((i + 0.5) / 21) for i in range(21)]


# ---------- helpers ----------
def interp(x, pts):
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


def fog_penalty_min(v, exposure_hr=1.0, cap=40.0):
    return 0.0 if v is None or exposure_hr <= 0 else min(fog_rate_min_per_hr(v) * exposure_hr, cap)


# ---------- delay distributions ----------
def _clamp(v, lo, hi): return max(lo, min(hi, v))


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
    h_est = ("history", h_med, 0.5 * (h_se + h_sl) * infl_n, h_sl / h_se)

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
            est.append(h_est)
        exposure = min(h_exp, 1.5)
        base["horizon_hr"] = h_exp
        if age is not None and age < 300 and src == "live":
            base["floor"] = minutes_between(sched, now)   # not yet seen => cannot have arrived already
    else:
        est.append(h_est)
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
    if d <= 0:
        core, tail = 2 * se / (se + sl) * _N.cdf(d / se), 0.0
    else:
        core, tail = (se + sl * (2 * _N.cdf(d / sl) - 1)) / (se + sl), 1 - math.exp(-d / m["tail_mean"])
    return (1 - m["tail"]) * core + m["tail"] * tail


def quantile(m, q):
    if m["se"] == 0 and m["sl"] == 0:
        return m["mu"]
    lo, hi = m["mu"] - 200.0, m["mu"] + 1500.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _cdf(mid, m) < q else (lo, mid)
    return (lo + hi) / 2


def expected(m):
    if m["se"] == 0 and m["sl"] == 0:
        return m["mu"]
    return m["mu"] + math.sqrt(2 / math.pi) * (m["sl"] - m["se"]) + m["tail"] * m["tail_mean"]


def departure_points(B):
    """B: leg-2 model, or {'exact': minutes}. A train never leaves early; if it is overdue it is still here."""
    if "exact" in B:
        return [float(B["exact"])]
    lo = max(B.get("floor") or 0.0, 0.0)
    pts = []
    for z in _Z:
        s = B["se"] if z < 0 else B["sl"]
        pts.append(max(B["mu"] + z * s, lo + (0.5 if B.get("floor") is not None else 0.0), 0.0))
    return pts


def p_connect(A, B, gap_min, walk_min, walk_sd) -> float:
    """gap_min = scheduled leg-2 departure - scheduled leg-1 arrival."""
    pts = departure_points(B)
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


def classify(prob, age_sec, src_a, *, stale_crit=600, prev_state=None, observed=False,
             p_safe=.90, p_risk=.70, p_missed=.05, hyst=None):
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
    return SAFE


# ---------- main evaluation ----------
def evaluate(trip, leg1, leg2, weather, now, *, prev_state=None, params=None):
    """trip: leg1_sched_arrival, leg2_departure (SCHEDULED), walk/variance minutes.
    leg1 / leg2: dicts for delay_model (leg2 may add departed=True with delay_min = actual delay)."""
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
    prob = p_connect(A, B, gap, walk, walk_sd)
    if leg2.get("departed") and not observed:
        prob = 0.0                       # it has left and the first train has not even arrived
    br = trip.get("base_rate")
    if br and not observed and A["source"] in ("history", "none") and br.get("n", 0) >= 5:
        w = br["n"] / (br["n"] + 10.0)           # no live data: lean on how this connection really did
        prob = w * float(br["p"]) + (1 - w) * prob
    prob *= 1.0 - min(max(float(trip.get("disrupt_prob") or 0.0), 0.0), 1.0)   # unannounced cancel/divert risk
    prob = round(prob if observed else min(prob, 0.99), 4)

    e_arr = expected(A)
    e_dep = sum(departure_points(B)) / len(departure_points(B))
    margin = gap + e_dep - e_arr - walk
    state = classify(prob, A["age_sec"], A["source"], stale_crit=float(g("stale_critical_sec")),
                     prev_state=prev_state, observed=observed, p_safe=g("p_safe"), p_risk=g("p_risk"),
                     p_missed=g("p_missed"), hyst=trip.get("hyst"))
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
        "model_a": A, "gap_min": gap, "walk_min": walk, "walk_sd": walk_sd,
        "components": {
            "reported_delay_min": round(float(leg1.get("delay_min") or 0), 1),
            "expected_arrival_delay_min": round(e_arr, 1),
            "expected_departure_delay_min": round(e_dep, 1),
            "fog_penalty_min": round(A["fog_min"], 1), "visibility_m": v,
            "uncertainty_late_min": round(A["sl"], 1), "uncertainty_early_min": round(A["se"], 1),
            "past_runs_used": A["n_emp"], "required_transfer_min": walk,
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
    # consecutive alert-worthy readings: STALE <-> AT_RISK flapping no longer resets debouncing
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
    subject = " ".join(f"[Fog Mode] {result['state']} - {trip['leg1_train']} -> {trip['leg2_train']} "
                       f"@ {trip['transfer_station']}".split()).encode("ascii", "ignore").decode()[:100]
    c = result.get("components", {})
    lines = [f"State: {result['state']} ({reason})"]
    if result.get("catch_probability") is not None:
        lines.append(f"Chance of making the connection: {round(result['catch_probability'] * 100)}%")
    if result.get("reason"):
        lines.append(result["reason"])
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