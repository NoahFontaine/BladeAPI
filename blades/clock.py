import asyncio
from datetime import UTC, datetime


class Clock:
    """The real time. Tests replace it with one they control."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
