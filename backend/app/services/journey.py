from datetime import date, datetime, timedelta, timezone
from ..providers.base import ProviderError

IST = timezone(timedelta(hours=5, minutes=30))


def at(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), IST)


def find_stop(route: list, code: str) -> int:
    for i, s in enumerate(route):
        if s["station"]["code"] == code.upper():
            return i
    raise ProviderError(422, "STATION_NOT_ON_ROUTE", f"{code.upper()} is not a halt of this train.")


async def load_run(p, train: str, station: str, on: date):
    """Schedule plus live data for the run that serves `station` on date `on`."""
    sched = await p.schedule(train)
    stop = sched["route"][find_stop(sched["route"], station)]
    day = stop.get("departureDay") or stop.get("arrivalDay") or 1
    start = on - timedelta(days=day - 1)
    live = None
    if start <= datetime.now(IST).date():  # not started: don't spend quota
        try:
            live = await p.live(train, start.isoformat())
        except ProviderError:
            pass  # degrade: timetable only
    return sched, live, start


def live_stops(live) -> dict:
    return {s["stationCode"]: s for s in (live or {}).get("route", [])}


async def journey(p, pnr: str) -> dict:
    data = await p.pnr(pnr)
    t, j, chart = data["train"], data["journey"], data["charting"]
    board, dest = t["boardingPoint"]["code"], t["reservationUpto"]["code"]
    travel = date.fromisoformat(j["date"])
    sched, live, start = await load_run(p, t["number"], board, travel)
    route, seen = sched["route"], live_stops(live)
    b, d = find_stop(route, board), find_stop(route, dest)
    here = ((live or {}).get("currentLocation") or {}).get("stationCode")
    stops = []
    for i, s in enumerate(route):
        code = s["station"]["code"]
        lv = seen.get(code, {})
        arr, dep = s.get("arrival"), s.get("departure")
        halt = None
        if arr and dep:
            gap = at(start, dep) - at(start, arr)
            halt = int(gap.total_seconds() // 60) % 1440
        stops.append({
            "stationCode": code, "stationName": s["station"]["name"],
            "dayNumber": s.get("arrivalDay") or s.get("departureDay"),
            "distanceKm": s.get("distance"),
            "scheduledArrival": arr, "scheduledDeparture": dep,
            "expectedArrival": lv.get("actualArrival"), "expectedDeparture": lv.get("actualDeparture"),
            "delayMinutes": lv.get("delayArrival", lv.get("delayDeparture")),
            "platform": lv.get("platform") or s.get("platform"), "haltMinutes": halt,
            "segmentRole": "before_boarding" if i < b else "boarding" if i == b
                           else "in_journey" if i < d else "destination" if i == d else "after_destination",
            "isPassed": lv.get("status") == "departed", "isCurrentLocation": code == here,
        })
    people = [{
        "index": x["passengerNumber"], "bookingStatus": x["bookingStatus"],
        "currentStatus": x["currentStatus"], "coach": x.get("coach"),
        "berth": x.get("berthNumber"), "berthType": x.get("berthCode"),
    } for x in data["passengers"]]
    waiting = any(x.get("isWaitlisted") or x.get("isRAC") for x in data["passengers"])
    hours = (at(travel, route[b].get("departure") or "00:00") - datetime.now(IST)).total_seconds() / 3600
    done = stops[d]["isPassed"]
    refresh = None if done or not waiting else 900 if hours <= 24 else 21600
    return {
        "pnr": pnr,
        "train": {"number": t["number"], "name": t["name"], "journeyDate": j["date"], "travelClass": j["class"]},
        "journeyWindow": {"boardingStation": board, "destinationStation": dest,
                          "chartStatus": chart["status"], "chartPrepared": chart["isPrepared"]},
        "passengers": people, "route": stops,
        "coachOrder": (sched["train"].get("coachPosition") or "").split("-"),
        "_run": (sched, live, start, b, d),
        "meta": {"fetchedAt": datetime.now(IST).isoformat(), "liveStatusAvailable": live is not None,
                 "cacheTtlSeconds": 300, "refreshAfterSeconds": refresh},
    }
