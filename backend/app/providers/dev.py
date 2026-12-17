from datetime import datetime, timedelta, timezone
from .base import RailwayProvider

IST = timezone(timedelta(hours=5, minutes=30))

# Dev-only PNR fixtures for testing engines without real RailRadar PNRs:
#   1111111111: Train 12951 (MMCT -> NDLS, delayed +45m, fresh live data)
#   2222222222: Train 12423 (NDLS -> GHY, safe connection, same station)
#   3333333333: Train 12302 (NDLS -> HWH, tight/missed connection, triggers alternatives)
#   4444444444: Train 12260 (NZM -> HWH, cross-station transfer NDLS -> NZM + WL/exception warnings)
DEV_PNRS = {
    "1111111111": ("12951", "MMCT", "NDLS", "2A", "CNF/B2/14", False, False),
    "2222222222": ("12423", "NDLS", "GHY", "3A", "CNF/B4/22", False, False),
    "3333333333": ("12302", "NDLS", "HWH", "2A", "CNF/A1/08", False, False),
    "4444444444": ("12260", "NZM", "HWH", "SL", "WL/12", True, False),
}

SCHEDULES = {
    "12951": {
        "train": {"coachPosition": "ENG-H1-A1-A2-B1-B2-PC"},
        "route": [
            {"station": {"code": "MMCT", "name": "Mumbai Central", "lat": 18.9696, "lng": 72.8193},
             "arrival": None, "departure": "17:00", "arrivalDay": 1, "departureDay": 1, "distance": 0, "platform": "1"},
            {"station": {"code": "NDLS", "name": "New Delhi", "lat": 28.6419, "lng": 77.2194},
             "arrival": "08:30", "departure": None, "arrivalDay": 2, "departureDay": 2, "distance": 1384, "platform": "3"},
        ],
    },
    "12423": {
        "train": {"coachPosition": "ENG-A1-B1-B2-B3-B4"},
        "route": [
            {"station": {"code": "NDLS", "name": "New Delhi", "lat": 28.6419, "lng": 77.2194},
             "arrival": None, "departure": "11:30", "arrivalDay": 1, "departureDay": 1, "distance": 0, "platform": "3"},
            {"station": {"code": "GHY", "name": "Guwahati", "lat": 26.1818, "lng": 91.7506},
             "arrival": "10:15", "departure": None, "arrivalDay": 2, "departureDay": 2, "distance": 1900, "platform": "2"},
        ],
    },
    "12302": {
        "train": {"coachPosition": "ENG-H1-A1-B1-B2"},
        "route": [
            {"station": {"code": "NDLS", "name": "New Delhi", "lat": 28.6419, "lng": 77.2194},
             "arrival": None, "departure": "09:10", "arrivalDay": 1, "departureDay": 1, "distance": 0, "platform": "5"},
            {"station": {"code": "HWH", "name": "Howrah Jn", "lat": 22.5839, "lng": 88.3426},
             "arrival": "09:50", "departure": None, "arrivalDay": 2, "departureDay": 2, "distance": 1447, "platform": "9"},
        ],
    },
    "12260": {
        "train": {"coachPosition": "ENG-S1-S2-B1-A1"},
        "route": [
            {"station": {"code": "NZM", "name": "Hazrat Nizamuddin", "lat": 28.5889, "lng": 77.2535},
             "arrival": None, "departure": "10:00", "arrivalDay": 1, "departureDay": 1, "distance": 0, "platform": "4"},
            {"station": {"code": "HWH", "name": "Howrah Jn", "lat": 22.5839, "lng": 88.3426},
             "arrival": "11:30", "departure": None, "arrivalDay": 2, "departureDay": 2, "distance": 1440, "platform": "7"},
        ],
    },
}

TRAIN_NAMES = {
    "12951": "Mumbai Rajdhani",
    "12423": "Dibrugarh Rajdhani",
    "12302": "Howrah Rajdhani",
    "12260": "Sealdah Duronto",
}


class DevProvider:
    """Development wrapper that serves mock fixtures for DEV_PNRS and delegates others."""

    def __init__(self, inner: RailwayProvider):
        self.inner = inner

    async def pnr(self, pnr: str) -> dict:
        if pnr not in DEV_PNRS:
            return await self.inner.pnr(pnr)
        train, board, dest, cls, status, is_wl, is_rac = DEV_PNRS[pnr]
        today = datetime.now(IST).date()
        jdate = (today - timedelta(days=1) if train == "12951" else today).isoformat()
        return {
            "train": {
                "number": train,
                "name": TRAIN_NAMES[train],
                "boardingPoint": {"code": board},
                "reservationUpto": {"code": dest},
            },
            "journey": {"date": jdate, "class": cls},
            "charting": {"status": "Chart Prepared", "isPrepared": True},
            "passengers": [{
                "passengerNumber": 1,
                "bookingStatus": status,
                "currentStatus": status,
                "coach": status.split("/")[1] if "/" in status and not is_wl else None,
                "berthNumber": int(status.split("/")[2]) if status.count("/") == 2 else None,
                "berthCode": "LB" if not is_wl else None,
                "isWaitlisted": is_wl,
                "isRAC": is_rac,
            }],
        }

    async def schedule(self, train: str) -> dict:
        if train in SCHEDULES:
            return SCHEDULES[train]
        return await self.inner.schedule(train)

    async def live(self, train: str, start_date: str) -> dict:
        if train not in SCHEDULES:
            return await self.inner.live(train, start_date)
        now = datetime.now(IST)
        stamp = (now - timedelta(minutes=2)).isoformat()
        if train == "12951":
            return {
                "lastUpdatedAt": stamp,
                "isLive": True,
                "delayMinutes": 45,
                "currentLocation": {"stationCode": "MMCT"},
                "route": [
                    {"stationCode": "MMCT", "status": "departed", "delayDeparture": 10, "platform": "1"},
                    {"stationCode": "NDLS", "status": "upcoming", "delayArrival": 45, "platform": "3"},
                ],
            }
        return {
            "lastUpdatedAt": stamp,
            "isLive": True,
            "delayMinutes": 0,
            "currentLocation": {"stationCode": SCHEDULES[train]["route"][0]["station"]["code"]},
            "exceptions": ["Rescheduled"] if train == "12260" else [],
            "route": [
                {"stationCode": SCHEDULES[train]["route"][0]["station"]["code"],
                 "status": "upcoming", "delayDeparture": 0,
                 "platform": SCHEDULES[train]["route"][0]["platform"]},
            ],
        }

    async def between(self, src: str, dst: str, date: str) -> dict:
        if (src, dst) in {("NDLS", "HWH"), ("NZM", "HWH")}:
            return {
                "trains": [
                    {"train": {"number": "12314", "name": "Sealdah Rajdhani"}, "from": {"departure": "16:30"}, "duration": 1050},
                    {"train": {"number": "12306", "name": "Kolkata Rajdhani"}, "from": {"departure": "16:50"}, "duration": 1080},
                ]
            }
        return await self.inner.between(src, dst, date)
