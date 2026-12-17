"""Pure, deterministic decision engine. No AWS, no network."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

SAFE, WATCH, STALE, AT_RISK, MISSED = "SAFE", "WATCH", "LOW_CONFIDENCE_STALE", "AT_RISK", "MISSED"
SEVERITY = {SAFE: 0, WATCH: 1, STALE: 2, AT_RISK: 3, MISSED: 4}
ALERT_STATES = {STALE, AT_RISK, MISSED}  # WATCH is dashboard-only (anti-spam)

DEFAULTS = {
    "platform_transfer_min": 10,
    "platform_variance_min": 3,
    "contention_min": 0,
    "watch_margin_min": 25,
    "risk_margin_min": 10,
    "stale_critical_sec": 600,
    "recovery_confidence": 0.7,
}
DEFAULT_PROFILE = {"recovery_min_per_hr": 6.0, "max_recovery_min": 45.0}


# ---------- time helpers ----------
def parse_ts(s) -> datetime:
    if isinstance(s, datetime):
        dt = s
    else:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def minutes_between(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 60.0


# ---------- components ----------
def fog_penalty_min(visibility_m) -> float:
    if visibility_m is None:
        return 0.0
    if visibility_m >= 2000:
        return 0.0
    if visibility_m >= 1000:
        return 3.0
    if visibility_m >= 500:
        return 8.0
    if visibility_m >= 200:
        return 15.0
    return 25.0


def staleness_buffer_min(age_sec) -> float:
    if age_sec is None:
        return 10.0
    if age_sec < 120:
        return 0.0
    if age_sec < 300:
        return 2.0
    if age_sec < 600:
        return 5.0
    return 10.0


def recovery_credit_min(profile, remaining_min, current_delay_min, confidence) -> float:
    rate = float(profile.get("recovery_min_per_hr", 0))
    cap = float(profile.get("max_recovery_min", 0))
    raw = min(rate * max(remaining_min, 0) / 60.0, cap, max(current_delay_min, 0))
    return max(raw, 0.0) * confidence


def contention_buffer_min(contention_min, minutes_to_junction) -> float:
    return float(contention_min) if minutes_to_junction <= 60 else 0.0


def classify(margin_min, age_sec, watch=25, risk=10, stale_crit=600) -> str:
    if margin_min < 0:
        return MISSED
    if margin_min < risk:
        return AT_RISK
    if age_sec is None or age_sec >= stale_crit:
        return STALE
    if margin_min < watch:
        return WATCH
    return SAFE


def find_fallback(alternatives, predicted_arrival, required_transfer_min):
    """Earliest Leg-2 service we can still make."""
    best = None
    for alt in alternatives or []:
        dep = parse_ts(alt["departure"])
        m = minutes_between(predicted_arrival, dep) - required_transfer_min
        if m >= 0 and (best is None or dep < best[0]):
            best = (dep, alt, m)
    if not best:
        return None
    return {**best[1], "margin_min": round(best[2], 1)}


# ---------- main evaluation ----------
def evaluate(trip, telemetry, weather, profile, now):
    """Return risk assessment dict. All times are tz-aware datetimes / ISO strings."""
    g = lambda k: trip.get(k, DEFAULTS[k])
    profile = profile or DEFAULT_PROFILE

    sched_arr = parse_ts(trip["leg1_sched_arrival"])
    leg2_dep = parse_ts(trip["leg2_departure"])
    delay = float(telemetry.get("delay_min") or 0)
    last_seen = telemetry.get("last_seen_at")
    age_sec = (now - parse_ts(last_seen)).total_seconds() if last_seen else None
    if age_sec is not None:
        age_sec = max(age_sec, 0.0)

    naive_arrival = sched_arr + timedelta(minutes=delay)
    to_junction = max(minutes_between(now, naive_arrival), 0.0)

    credit = recovery_credit_min(profile, to_junction, delay, g("recovery_confidence"))
    fog = fog_penalty_min(weather.get("visibility_m") if weather else None)
    stale = staleness_buffer_min(age_sec)
    contention = contention_buffer_min(g("contention_min"), to_junction)

    effective_delay = max(delay - credit, 0.0) + fog + stale + contention
    predicted_arrival = sched_arr + timedelta(minutes=effective_delay)
    required = g("platform_transfer_min") + g("platform_variance_min")
    margin = minutes_between(predicted_arrival, leg2_dep) - required

    state = classify(margin, age_sec, g("watch_margin_min"), g("risk_margin_min"), g("stale_critical_sec"))
    fallback = None
    if margin < g("watch_margin_min"):
        fallback = find_fallback(trip.get("leg2_alternatives"), predicted_arrival, required)

    return {
        "state": state,
        "margin_min": round(margin, 1),
        "predicted_arrival": iso(predicted_arrival),
        "effective_delay_min": round(effective_delay, 1),
        "minutes_to_junction": round(to_junction, 1),
        "last_seen_age_sec": None if age_sec is None else round(age_sec),
        "components": {
            "reported_delay_min": round(delay, 1),
            "recovery_credit_min": round(credit, 1),
            "fog_penalty_min": fog,
            "staleness_buffer_min": stale,
            "contention_buffer_min": contention,
            "required_transfer_min": required,
            "visibility_m": weather.get("visibility_m") if weather else None,
        },
        "fallback": fallback,
        "evaluated_at": iso(now),
    }


# ---------- anti-spam gate ----------
def gate(new_state, margin, minutes_to_junction, gate_state, now,
         persistence=2, cooldown_min=15, near_min=45, margin_drop_realert=10):
    """Returns (should_alert, reason, new_gate_state)."""
    g = dict(gate_state or {})
    last = g.get("last_alert_state") or SAFE
    last_at = g.get("last_alert_at")
    sev_new, sev_last = SEVERITY[new_state], SEVERITY.get(last, 0)

    count = g.get("pending_count", 0) + 1 if g.get("pending_state") == new_state else 1
    g["pending_state"], g["pending_count"] = new_state, count

    elapsed = float("inf")
    if last_at:
        elapsed = minutes_between(parse_ts(last_at), now)
        if elapsed < 0:  # clock shifted (simulation) -> treat as old
            elapsed = float("inf")

    def fire(reason):
        g.update(last_alert_state=new_state, last_alert_at=iso(now), last_alert_margin=margin)
        return True, reason, g

    # Recovery / silent reset
    if new_state in (SAFE, WATCH):
        if sev_last >= SEVERITY[AT_RISK] and new_state == SAFE and count >= persistence:
            return fire("recovered")
        if count >= persistence and sev_last > sev_new:
            g["last_alert_state"] = new_state  # silent de-escalation
        return False, "no-alert-state", g

    critical = new_state == MISSED or minutes_to_junction <= near_min
    if count < (1 if critical else persistence):
        return False, "debouncing", g

    if sev_new > sev_last:
        if elapsed < cooldown_min and new_state != MISSED:
            return False, "cooldown", g
        return fire("escalation")

    if sev_new == sev_last:
        drop = (g.get("last_alert_margin") or margin) - margin
        if drop >= margin_drop_realert and elapsed >= cooldown_min:
            return fire("margin_dropped")
        return False, "unchanged", g

    # de-escalated but still alert-worthy: silent
    if count >= persistence:
        g["last_alert_state"] = new_state
    return False, "deescalated", g


def build_alert_message(trip, result, reason):
    c = result["components"]
    subject = f"[Fog Mode] {result['state']} - {trip['leg1_train']} -> {trip['leg2_train']} @ {trip['transfer_station']}"
    lines = [
        f"State: {result['state']} ({reason})",
        f"Connection margin: {result['margin_min']} min",
        f"Predicted Leg-1 arrival: {result['predicted_arrival']}",
        f"Reported delay {c['reported_delay_min']}m | recovery -{c['recovery_credit_min']}m | "
        f"fog +{c['fog_penalty_min']}m | stale +{c['staleness_buffer_min']}m | platform +{c['contention_buffer_min']}m",
        f"Feed age: {result['last_seen_age_sec']}s | visibility: {c['visibility_m']} m",
    ]
    fb = result.get("fallback")
    lines.append(
        f"Backup: {fb.get('name') or fb['train_no']} departs {fb['departure']} (margin {fb['margin_min']}m)"
        if fb else "Backup: none found"
    )
    return subject[:100], "\n".join(lines)