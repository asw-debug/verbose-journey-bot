"""Cached GRAM/RUB quotes for the TON blockchain's native currency."""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import aiohttp


_ENDPOINT = "https://api.coingecko.com/api/v3/coins/markets"
_COIN_ID = "the-open-network"
_PARAMS = {
    "ids": _COIN_ID,
    "vs_currency": "rub",
    "price_change_percentage": "24h,7d",
}
_RESPONSE_LIMIT = 64 * 1024
_TIMEOUT = aiohttp.ClientTimeout(total=5)


@dataclass(frozen=True, slots=True)
class GramQuote:
    """The price of one GRAM in RUB and percent changes in that currency."""

    rate: float
    rub_change_24h: float | None
    rub_change_7d: float | None
    as_of: datetime


class GramRate:
    """Fetches a quote on demand with one in-flight request per instance.

    The caller owns the session. Use an unauthenticated session without
    credentials for other APIs. A dedicated CoinGecko demo key is optional.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        demo_api_key: str | None = None,
        ttl: float = 300,
        failure_ttl: float = 60,
    ) -> None:
        if not (math.isfinite(ttl) and math.isfinite(failure_ttl) and ttl > 0 and failure_ttl > 0):
            raise ValueError("Quote cache durations must be positive and finite.")
        self._session = session
        self._headers = {"Accept": "application/json"}
        if demo_api_key and demo_api_key.strip():
            self._headers["x-cg-demo-api-key"] = demo_api_key.strip()
        self._ttl = ttl
        self._failure_ttl = failure_ttl
        self._lock = asyncio.Lock()
        self._quote: GramQuote | None = None
        self._expires_at = -math.inf

    async def get_quote(self) -> GramQuote | None:
        """Returns a cached or current quote, or None if unavailable."""
        if time.monotonic() < self._expires_at:
            return self._quote
        async with self._lock:
            if time.monotonic() < self._expires_at:
                return self._quote
            self._quote = await self._fetch()
            duration = self._ttl if self._quote is not None else self._failure_ttl
            self._expires_at = time.monotonic() + duration
            return self._quote

    async def _fetch(self) -> GramQuote | None:
        try:
            async with self._session.get(
                _ENDPOINT, params=_PARAMS, headers=self._headers,
                timeout=_TIMEOUT, allow_redirects=False, raise_for_status=False,
            ) as response:
                if response.status != 200:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(data) + len(chunk) > _RESPONSE_LIMIT:
                        return None
                    data.extend(chunk)
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError):
            return None

        try:
            payload = json.loads(data)
        except (ValueError, RecursionError):
            return None
        return _parse_quote(payload)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_quote(payload: object) -> GramQuote | None:
    if not isinstance(payload, list) or len(payload) != 1:
        return None
    row = payload[0]
    if not isinstance(row, dict) or row.get("id") != _COIN_ID:
        return None
    rate = _number(row.get("current_price"))
    updated = row.get("last_updated")
    if rate is None or rate <= 0 or not isinstance(updated, str):
        return None
    try:
        instant = datetime.fromisoformat(updated)
        if instant.tzinfo is None:
            return None
        instant = instant.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return GramQuote(
        rate=rate,
        rub_change_24h=_number(row.get("price_change_percentage_24h_in_currency")),
        rub_change_7d=_number(row.get("price_change_percentage_7d_in_currency")),
        as_of=instant,
    )
