from typing import Protocol


class ProviderError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class RailwayProvider(Protocol):
    async def pnr(self, pnr: str) -> dict: ...
    async def schedule(self, train: str) -> dict: ...
    async def live(self, train: str, start_date: str) -> dict: ...
    async def between(self, src: str, dst: str, date: str) -> dict: ...
