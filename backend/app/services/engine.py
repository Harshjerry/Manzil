import asyncio
from datetime import date, datetime, timedelta
from math import asin, cos, radians, sin, sqrt
from ..providers.base import ProviderError
from .journey import IST, at, journey, live_stops
from .predictor import predict


def transfer(a, b, p1, p2):
    """Walking or cross-station time. Heuristics, to be calibrated."""
    s, t = a["station"], b["station"]
    if s["code"] != t["code"]:
        if None in (s.get("lat"), t.get("lat")):
            raise ProviderError(422, "STATIONS_DIFFER", f"Your trains use {s['code']} and {t['code']}.")
        h = sin(radians(t["lat"] - s["lat"]) / 2) ** 2 + cos(radians(s["lat"])) * cos(radians(t["lat"])) * sin(radians(t["lng"] - s["lng"]) / 2) ** 2
        km = 12742 * asin(sqrt(h))
        if km > 60:
            raise ProviderError(422, "NOT_CONNECTED", "These two tickets do not connect.")
        return 20 + round(km * 4), "station"
    if not p1 or not p2:
        return 15, "unknown"
    if p1 == p2:
        return 4, "same"
    x, y = ("".join(filter(str.isdigit, v)) for v in (p1, p2))
    return (min(8 + 2 * abs(int(x) - int(y)), 20) if x and y else 15), "change"


def freshness(live):
    try:
        age = max(0, (datetime.now(IST) - datetime.fromisoformat(live["lastUpdatedAt"])).total_seconds() / 60)
    except (KeyError, TypeError, ValueError):
        return "none", None
    return "fresh" if age <= 10 and live.get("isLive") else "ageing" if age <= 30 else "stale", round(age)


async def alternatives(p, src, dst, ready, skip):
    found = []
    for day in (ready.date(), ready.date() + timedelta(days=1)):
        data = await p.between(src, dst, day.isoformat())
        for x in data["trains"]:
            leaves = at(day, x["from"]["departure"])
            if leaves >= ready and x["train"]["number"] != skip:
                found.append({"number": x["train"]["number"], "name": x["train"]["name"],
                              "departs": leaves.isoformat(),
                              "arrives": (leaves + timedelta(minutes=x["duration"])).isoformat()})
        if len(found) >= 3:
            break
    return sorted(found, key=lambda o: o["arrives"])[:3]


async def check(p, pnr1: str, pnr2: str) -> dict:
    if pnr1 == pnr2:
        raise ProviderError(400, "SAME_PNR", "Enter two different PNRs.")
    legs = await asyncio.gather(journey(p, pnr1), journey(p, pnr2), return_exceptions=True)
    for n, leg in enumerate(legs, 1):
        if isinstance(leg, ProviderError):
            raise ProviderError(leg.status, leg.code, f"PNR {n}: {leg.message}")
        if isinstance(leg, BaseException):
            raise leg
    one, two = sorted(legs, key=lambda j: j["train"]["journeyDate"])
    w1, w2 = one["journeyWindow"], two["journeyWindow"]
    if (one["train"]["journeyDate"] == two["train"]["journeyDate"]
            and w2["destinationStation"] == w1["boardingStation"]):
        one, two, w1, w2 = two, one, w2, w1
    s1, l1, start1, _, d1 = one.pop("_run")
    s2, l2, _, b2, _ = two.pop("_run")
    a, b = s1["route"][d1], s2["route"][b2]
    seen1 = live_stops(l1).get(a["station"]["code"], {})
    seen2 = live_stops(l2).get(b["station"]["code"], {})
    delay1 = seen1.get("delayArrival", (l1 or {}).get("delayMinutes"))
    delay2 = seen2.get("delayDeparture", (l2 or {}).get("delayMinutes"))
    arrive = at(start1 + timedelta(days=a.get("arrivalDay", 1) - 1), a["arrival"]) + timedelta(minutes=delay1 or 0)
    leave = at(date.fromisoformat(two["train"]["journeyDate"]), b["departure"]) + timedelta(minutes=delay2 or 0)
    plat1, plat2 = seen1.get("platform") or a.get("platform"), seen2.get("platform") or b.get("platform")
    walk, kind = transfer(a, b, plat1, plat2)
    state, age = freshness(l1)
    if delay1 is None:
        state = "none"
    spread = 0 if "actualArrival" in seen1 else 30 if state == "none" else round(5 + min(age * 0.3, 25))
    margin = round((leave - arrive).total_seconds() / 60) - walk
    level = predict(margin, spread, state != "none", seen2.get("status") == "departed")
    warnings = []
    if not all(x["currentStatus"].startswith(("CNF", "RAC")) for x in two["passengers"]):
        warnings.append("Check your second ticket: not every passenger shows CNF or RAC.")
    if (l1 or {}).get("exceptions") or (l2 or {}).get("exceptions"):
        warnings.append("RailRadar reports a cancellation, diversion or reschedule on one of these trains.")
    options = []
    if level in ("missed", "at_risk"):
        try:
            options = await alternatives(p, b["station"]["code"], w2["destinationStation"],
                                         arrive + timedelta(minutes=walk + spread), two["train"]["number"])
        except ProviderError:
            warnings.append("Could not load other trains right now.")
    return {
        "level": level, "marginMinutes": margin, "uncertaintyMinutes": spread,
        "freshness": state, "dataAgeMinutes": age, "dataStamp": (l1 or {}).get("lastUpdatedAt"),
        "minutesToArrival": round((arrive - datetime.now(IST)).total_seconds() / 60),
        "arrival": arrive.isoformat(), "departure": leave.isoformat(),
        "transfer": {"minutes": walk, "kind": kind, "from": a["station"]["code"], "to": b["station"]["code"],
                     "fromPlatform": plat1, "toPlatform": plat2},
        "warnings": warnings, "alternatives": options, "legs": [one, two],
    }
