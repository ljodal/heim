"""Pacing and retries for read-only requests during historical backfills."""

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx


async def backfill_delay() -> None:
    await asyncio.sleep(random.uniform(0.5, 2.0))


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return 0
    if value.isdecimal():
        return float(value)
    try:
        retry_at: datetime = parsedate_to_datetime(value)
        return (retry_at - datetime.now(UTC)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return 0


async def fetch_page[T, **P](
    backfill: bool,
    request: Callable[P, Awaitable[T]],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """Retry the current page only. Scheduled polls keep their single attempt."""
    if not backfill:
        return await request(*args, **kwargs)

    for delay in (1.0, 2.0, 4.0):
        try:
            return await request(*args, **kwargs)
        except httpx.HTTPStatusError as exc:
            response = exc.response
            if response.status_code not in (408, 429) and not response.is_server_error:
                raise
            delay = max(delay, _retry_after(response))
            # Long cooldowns should surface to the user immediately.
            if delay > 60:
                raise
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            pass
        await asyncio.sleep(delay + random.uniform(0, 0.5))

    return await request(*args, **kwargs)
