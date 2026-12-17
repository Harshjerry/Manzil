"""Decide when to alert, and keep re-checking watched connections.
Local stand-in for EventBridge (loop), DynamoDB (dict) and SNS (optional)."""
import asyncio, logging, os, uuid
from datetime import datetime
from ..providers.base import ProviderError
from .engine import check
from .journey import IST

WATCHES: dict = {}
BAD = {"at_risk": 1, "missed": 2}


def decide(st: dict, r: dict, now: datetime):
    level, margin, sent = r["level"], r["marginMinutes"], st.get("sent")
    if level in BAD:
        # Weak data must be confirmed: a new update, or 10 minutes of the same picture.
        if r["freshness"] != "fresh" and margin >= -r["uncertaintyMinutes"]:
            since, stamp = st.setdefault("suspect", (now, r["dataStamp"]))
            if stamp == r["dataStamp"] and (now - since).total_seconds() < 600:
                return None
        st.pop("suspect", None)
        if BAD[level] > BAD.get(sent, 0) or margin <= st.get("margin", margin) - 15:
            st.update(sent=level, margin=margin)
            head = "You will likely miss your connection" if level == "missed" else "Your connection is at risk"
            return f"{head}: {margin} min spare after the transfer."
        return None
    st.pop("suspect", None)
    if sent and level == "safe":
        st.pop("sent"), st.pop("margin")
        return f"Back on track: {margin} min spare."
    if r["freshness"] in ("stale", "none") and 0 < r["minutesToArrival"] < 90 and margin < 45 and not st.get("blind"):
        st["blind"] = True
        return "Live updates are stale near your change. Check the station boards."


def interval(minutes: int) -> int:
    """Seconds to the next check: tighter as arrival nears."""
    return 21600 if minutes > 1440 else 3600 if minutes > 360 else 1800 if minutes > 120 else 600 if minutes > 45 else 300


def publish(message: str):
    topic = os.getenv("SNS_TOPIC_ARN")
    if topic:
        import boto3
        boto3.client("sns").publish(TopicArn=topic, Message=message, Subject="SaveGap alert")


def add(pnr1, pnr2) -> str:
    wid = uuid.uuid4().hex
    WATCHES[wid] = {"pnrs": (pnr1, pnr2), "state": {}, "events": [], "next": 0, "active": True, "level": None}
    return wid


async def run(provider):
    while True:
        for w in list(WATCHES.values()):
            now = datetime.now(IST)
            if not w["active"] or now.timestamp() < w["next"]:
                continue
            try:
                r = await check(provider, *w["pnrs"])
                message = decide(w["state"], r, now)
                w["level"] = r["level"]
                gone = (datetime.fromisoformat(r["departure"]) - now).total_seconds() < -3600
                w["active"] = not gone
                w["next"] = now.timestamp() + interval(r["minutesToArrival"])
                if message:
                    w["events"].append({"at": now.isoformat(), "message": message})
                    await asyncio.to_thread(publish, message)
            except ProviderError as e:
                w["active"] = e.status != 404
                w["next"] = now.timestamp() + 600
            except Exception:
                logging.exception("watch check failed")
                w["next"] = now.timestamp() + 600
        await asyncio.sleep(20)
