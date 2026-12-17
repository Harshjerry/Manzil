import asyncio, os, time
from datetime import date
import httpx
from .base import ProviderError

BASE = "https://api.railradar.in/v1"


def pnr_ttl(d):
    """5 min close to travel, 15 min otherwise."""
    return 300 if (date.fromisoformat(d["journey"]["date"]) - date.today()).days <= 1 else 900


class RailRadar:
    """RailRadar adapter with an in-memory TTL cache and 429 backoff."""

    def __init__(self):
        self.client = httpx.AsyncClient(base_url=BASE, timeout=12)
        self.cache: dict = {}

    async def _get(self, path: str, ttl: int, **params) -> dict:
        key = (path, tuple(sorted(params.items())))
        hit = self.cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        api_key = os.getenv("RAILRADAR_API_KEY")
        if not api_key:
            raise ProviderError(500, "NO_API_KEY", "Set RAILRADAR_API_KEY in backend/.env")
        for attempt in range(3):
            try:
                r = await self.client.get(path, params=params, headers={"Authorization": f"Bearer {api_key}"})
            except httpx.TimeoutException:
                raise ProviderError(504, "UPSTREAM_TIMEOUT", "RailRadar took too long. Try again.")
            except httpx.HTTPError:
                raise ProviderError(502, "UPSTREAM_DOWN", "Could not reach RailRadar.")
            if r.status_code != 429 or attempt == 2:
                break
            wait = r.headers.get("retry-after", "")
            if wait.isdigit() and int(wait) > 8:
                break
            await asyncio.sleep(int(wait) if wait.isdigit() else 2 ** attempt)
        if r.status_code == 429:
            raise ProviderError(429, "RATE_LIMITED", "RailRadar limit reached. Wait and retry.")
        if r.status_code == 404:
            raise ProviderError(404, "NOT_FOUND", "Not found. A PNR may be flushed after the journey.")
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400 or not body.get("success"):
            raise ProviderError(502, "UPSTREAM_ERROR", f"RailRadar returned {r.status_code}.")
        self.cache[key] = (time.monotonic() + (ttl(body["data"]) if callable(ttl) else ttl), body["data"])
        return body["data"]

    async def pnr(self, pnr):
        return await self._get(f"/pnr/{pnr}", pnr_ttl)

    async def schedule(self, train):
        return await self._get(f"/trains/{train}", 86400, haltsOnly="true")

    async def live(self, train, start_date):
        return await self._get(f"/trains/{train}/live", 60, date=start_date, haltsOnly="true")

    async def between(self, src, dst, date):
        return await self._get(f"/trains/between/{src}/{dst}", 900, date=date)
