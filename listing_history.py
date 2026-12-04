"""Price observations of exact numbered gifts, independently of sales."""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import aiosqlite


_RETENTION = 90 * 24 * 60 * 60
_PRUNE_INTERVAL = 30 * 60
_MAX_ROWS = 100_000
_COMPARABLE_RETENTION = 14 * 24 * 60 * 60
_MAX_COMPARABLES = 100
_URL_GIFT = re.compile(r"/nft/([a-zA-Z0-9]{1,80})-([0-9]{1,18})/?")
_SIMPLE_COLLECTION = re.compile(r"[a-zA-Z0-9]+(?:[ '._-]+[a-zA-Z0-9]+)*")
_NUMBER = re.compile(r"#?([0-9]{1,18})")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS listing_observations (
    gift_key TEXT NOT NULL,
    market TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    price REAL NOT NULL CHECK (price > 0),
    listed_at TEXT NOT NULL,
    last_seen REAL NOT NULL,
    PRIMARY KEY (gift_key, market, listing_id, price, listed_at)
);
CREATE INDEX IF NOT EXISTS listing_observations_gift_seen
    ON listing_observations(gift_key, last_seen DESC);
CREATE INDEX IF NOT EXISTS listing_observations_seen
    ON listing_observations(last_seen DESC);
CREATE TABLE IF NOT EXISTS comparable_asks (
    market TEXT NOT NULL,
    gift_key TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    collection TEXT NOT NULL,
    number TEXT NOT NULL,
    model TEXT NOT NULL,
    backdrop TEXT NOT NULL,
    symbol TEXT NOT NULL,
    symbol_rarity REAL,
    price_unit TEXT NOT NULL,
    price_ton REAL NOT NULL CHECK (price_ton > 0),
    last_seen REAL NOT NULL,
    PRIMARY KEY (market, gift_key)
);
CREATE INDEX IF NOT EXISTS comparable_asks_traits
    ON comparable_asks(market, collection, model, backdrop, last_seen DESC);
CREATE INDEX IF NOT EXISTS comparable_asks_seen ON comparable_asks(last_seen DESC);
"""

_PREVIOUS = """
SELECT market, listing_id, price, listed_at, last_seen
FROM listing_observations
WHERE gift_key = ? AND last_seen >= ? AND last_seen < ?
  AND (listed_at = '' OR ? = '' OR listed_at <= ?)
  AND (listing_id != ? OR price != ? OR (listed_at != '' AND ? != '' AND listed_at != ?))
ORDER BY last_seen DESC, rowid DESC
LIMIT 1
"""

_SAVE = """
INSERT INTO listing_observations (gift_key, market, listing_id, price, listed_at, last_seen)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(gift_key, market, listing_id, price, listed_at)
DO UPDATE SET last_seen = MAX(listing_observations.last_seen, excluded.last_seen)
"""

_SAVE_COMPARABLE = """
INSERT INTO comparable_asks (market, gift_key, listing_id, collection, number, model, backdrop,
                             symbol, symbol_rarity, price_unit, price_ton, last_seen)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(market, gift_key) DO UPDATE SET
    listing_id = excluded.listing_id, symbol = excluded.symbol,
    symbol_rarity = excluded.symbol_rarity, price_unit = excluded.price_unit,
    price_ton = excluded.price_ton, last_seen = excluded.last_seen
WHERE excluded.last_seen >= comparable_asks.last_seen
"""


class _Lot(Protocol):
    market: str
    id: str
    nft_url: str
    collection: str
    number: str
    price_unit: str
    price_ton: float | None
    raw: Mapping


@dataclass(frozen=True, slots=True)
class ListingObservation:
    market: str
    listing_id: str
    price: float
    currency: str
    observed_at: datetime
    listed_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Sample:
    gift_key: str
    market: str
    listing_id: str
    price: float
    listed_at: str


@dataclass(frozen=True, slots=True)
class ComparableAsk:
    market: str
    id: str
    collection: str
    number: str
    model: str
    backdrop: str
    symbol: str
    symbol_rarity: float | None
    price_unit: str
    price_ton: float


class ListingHistory:
    """Stores sampled listing prices for 90 days, with a periodic row cap."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._db: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._next_prune = 0.0

    async def open(self) -> None:
        async with self._lock:
            if self._db is not None:
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            db = await aiosqlite.connect(self._path, timeout=2)
            try:
                async with db.execute("PRAGMA journal_mode = WAL") as cursor:
                    await cursor.fetchone()
                await db.executescript(_SCHEMA)
                await self._prune(db, time.time())
                await db.commit()
            except BaseException:
                await db.close()
                raise
            self._db = db
            self._next_prune = time.monotonic() + _PRUNE_INTERVAL

    async def close(self) -> None:
        async with self._lock:
            if self._db is not None:
                await self._db.close()
                self._db = None

    async def observe(
        self, lots: Sequence[_Lot], *, report_for: Sequence[_Lot],
    ) -> dict[tuple[str, str], ListingObservation]:
        """Looks up prior prices first, then records all valid observations in this batch."""
        reports = [sample for sample in map(_sample, report_for) if sample is not None]
        samples = dict.fromkeys(reports)
        comparable = {}
        for lot in (*lots, *report_for):
            sample = _sample(lot)
            if sample is None:
                continue
            samples[sample] = None
            traits = _comparable_fields(lot, sample)
            if traits is not None:
                comparable[(sample.market, sample.gift_key)] = traits
        if not samples:
            return {}

        async with self._lock:
            db = self._db
            if db is None:
                raise RuntimeError("Listing history has not been opened.")
            previous = {}
            now = time.time()
            should_prune = time.monotonic() >= self._next_prune
            try:
                await db.execute("BEGIN IMMEDIATE")
                for sample in reports:
                    row = await self._previous(db, sample, now)
                    if row is not None:
                        previous[(sample.market, sample.listing_id)] = row
                await db.executemany(
                    _SAVE,
                    ((item.gift_key, item.market, item.listing_id, item.price, item.listed_at, now) for item in samples),
                )
                await db.executemany(_SAVE_COMPARABLE, ((*fields, now) for fields in comparable.values()))
                if should_prune:
                    await self._prune(db, now)
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            if should_prune:
                self._next_prune = time.monotonic() + _PRUNE_INTERVAL
            return previous

    async def comparable_asks(self, lot: _Lot) -> list[ComparableAsk]:
        """Return the last observed ask per gift from the same model and backdrop."""
        sample = _sample(lot)
        if sample is None:
            return []
        fields = _comparable_fields(lot, sample)
        if fields is None:
            return []
        parameters = (fields[0], fields[3], fields[5], fields[6], sample.gift_key,
                      time.time() - _COMPARABLE_RETENTION, _MAX_COMPARABLES)
        async with self._lock:
            if self._db is None:
                return []
            async with self._db.execute(
                """SELECT market, listing_id, collection, number, model, backdrop,
                          symbol, symbol_rarity, price_unit, price_ton
                   FROM comparable_asks
                   WHERE market = ? AND collection = ? AND model = ? AND backdrop = ?
                     AND gift_key != ? AND last_seen >= ?
                   ORDER BY last_seen DESC LIMIT ?""",
                parameters,
            ) as cursor:
                return [ComparableAsk(*row) for row in await cursor.fetchall()]

    @staticmethod
    async def _previous(db: aiosqlite.Connection, sample: _Sample, now: float) -> ListingObservation | None:
        listed_at = sample.listed_at
        parameters = (
            sample.gift_key, now - _RETENTION, now, listed_at, listed_at,
            sample.listing_id, sample.price, listed_at, listed_at,
        )
        async with db.execute(_PREVIOUS, parameters) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        market, listing_id, price, explicit_time, last_seen = row
        return ListingObservation(
            market, listing_id, price, "GRAM", datetime.fromtimestamp(last_seen, timezone.utc),
            datetime.fromisoformat(explicit_time) if explicit_time else None,
        )

    @staticmethod
    async def _prune(db: aiosqlite.Connection, now: float) -> None:
        await db.execute("DELETE FROM listing_observations WHERE last_seen < ?", (now - _RETENTION,))
        await db.execute(
            """DELETE FROM listing_observations WHERE rowid IN (
                SELECT rowid FROM listing_observations
                ORDER BY last_seen DESC, rowid DESC LIMIT -1 OFFSET ?
            )""",
            (_MAX_ROWS,),
        )
        await db.execute("DELETE FROM comparable_asks WHERE last_seen < ?", (now - _COMPARABLE_RETENTION,))
        await db.execute(
            """DELETE FROM comparable_asks WHERE rowid IN (
                SELECT rowid FROM comparable_asks ORDER BY last_seen DESC LIMIT -1 OFFSET ?
            )""",
            (_MAX_ROWS,),
        )


def _number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    match = _NUMBER.fullmatch(str(value).strip())
    return match[1].lstrip("0") if match else ""


def _nft_identity(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    try:
        url = urlsplit(value)
        if url.scheme != "https" or url.netloc.lower() != "t.me":
            return None
    except ValueError:
        return None
    match = _URL_GIFT.fullmatch(url.path)
    if match:
        number = _number(match[2])
        if number:
            return match[1].lower(), number
    return None


def _gift_key(lot: _Lot) -> str:
    number = _number(lot.number)
    linked_gift = _nft_identity(lot.nft_url)
    if linked_gift is not None:
        slug, linked_number = linked_gift
        return f"{slug}-{linked_number}" if not number or number == linked_number else ""
    if not number or not isinstance(lot.collection, str):
        return ""
    collection = lot.collection.strip()
    if len(collection) > 100 or not _SIMPLE_COLLECTION.fullmatch(collection):
        return ""
    slug = re.sub(r"[^a-zA-Z0-9]", "", collection).lower()
    return f"{slug}-{number}"


def _listed_at(raw: object) -> str:
    if not isinstance(raw, Mapping):
        return ""
    for key in ("listed_at", "listedAt"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is not None:
                return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (OverflowError, ValueError):
            pass
    return ""


def _sample(lot: _Lot) -> _Sample | None:
    if not isinstance(lot.market, str) or lot.market.casefold() not in {"portals", "mrkt"}:
        return None
    if not isinstance(lot.id, str) or not lot.id.strip() or len(lot.id) > 200:
        return None
    if not isinstance(lot.price_unit, str) or lot.price_unit.strip().upper() not in {"GRAM", "TON"}:
        return None
    amount = lot.price_ton
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None
    try:
        price = float(amount)
    except OverflowError:
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    key = _gift_key(lot)
    if not key:
        return None
    return _Sample(key, lot.market, lot.id, price, _listed_at(lot.raw))


def _trait(lot: _Lot, name: str) -> str:
    value = getattr(lot, name, None)
    if not isinstance(value, str) or len(value) > 256:
        return ""
    return " ".join(value.casefold().split())


def _comparable_fields(lot: _Lot, sample: _Sample) -> tuple | None:
    collection = _trait(lot, "collection")
    number = _number(lot.number)
    model = _trait(lot, "model")
    backdrop = _trait(lot, "backdrop")
    symbol = _trait(lot, "symbol")
    if not all((collection, number, model, backdrop, symbol)):
        return None
    rarity = getattr(lot, "symbol_rarity", None)
    if type(rarity) not in (float, int) or not 0 < rarity <= 100:
        rarity = None
    return (sample.market, sample.gift_key, sample.listing_id, collection, number, model,
            backdrop, symbol, rarity, lot.price_unit.strip().upper(), sample.price)
