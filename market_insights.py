"""Optional exchange-rate, sale and observation details for listing alerts."""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import blake2s
from math import isfinite

from loguru import logger

from gram_rate import GramQuote, GramRate
from listing_estimate import ListingEstimate, estimate_from_listings
from listing_history import ListingHistory
from price_estimate import estimate
from sale_history import HistoryResult, SaleHistory


MOSCOW = timezone(timedelta(hours=3))
NATIVE_UNITS = {"TON", "GRAM"}
HISTORY_CACHE_SECONDS = 300
NO_HISTORY_CACHE_SECONDS = 60
MAX_LOOKUPS = 3
MAX_CACHE_ENTRIES = 512
ALERT_ENRICHMENT_WAIT = 0.8
SALE_ENRICHMENT_WAIT = 2.0
MAX_HISTORY_DETAILS = 3
LIVE_LISTING_TTL = 25.0
LIVE_REQUEST_SPACING = 10.0
ListingFetch = Callable[[object], Awaitable[list | None]]


@dataclass(frozen=True, slots=True)
class _LotDetails:
    lot: object
    previous: object
    sampled: tuple
    sampled_until: float
    fetch: ListingFetch | None


class MarketInsights:
    def __init__(
        self, rates: GramRate, sales: SaleHistory, listings: ListingHistory, *, has_sale_access: bool,
    ) -> None:
        self.rates = rates
        self.sales = sales
        self.listings = listings
        self.has_sale_access = has_sale_access
        self._quote: GramQuote | None = None
        self._quote_task: asyncio.Task | None = None
        self._next_quote_refresh = 0.0
        self._lookups: dict[tuple, asyncio.Task] = {}
        self._exact: OrderedDict = OrderedDict()
        self._similar: OrderedDict = OrderedDict()
        self._details: OrderedDict = OrderedDict()
        self._active_asks: OrderedDict = OrderedDict()
        self._ask_tasks: dict[tuple, asyncio.Task] = {}
        self._next_ask_by_market: dict[str, float] = {}
        self._recording_enabled = False

    async def open(self) -> None:
        try:
            await self.listings.open()
        except Exception as error:
            logger.warning("История выставлений недоступна ({})", type(error).__name__)
        else:
            self._recording_enabled = True
            logger.info("История наблюдаемых выставлений включена")
        logger.info("Оценка по активным выставлениям включена")
        self._schedule_quote()

    async def close(self) -> None:
        pending = [*self._lookups.values(), *self._ask_tasks.values()]
        if self._quote_task is not None:
            pending.append(self._quote_task)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.listings.close()

    async def annotate(
        self, lots: list, nearby: list, *, comparable_fetch: ListingFetch | None = None,
    ) -> dict[tuple[str, str], list[str]]:
        pending = []
        sale_tasks = []
        if lots:
            self._schedule_quote()
            if self._quote_task is not None and not self._quote_is_fresh():
                pending.append(self._quote_task)
            if self.has_sale_access:
                sale_tasks = self._schedule_sales(lots)
                pending.extend(sale_tasks)
            pending.extend(self._schedule_asks(lots, comparable_fetch))

        observed = {}
        if self._recording_enabled and (lots or nearby):
            try:
                observed = await self.listings.observe(lots + nearby, report_for=lots)
            except Exception as error:
                logger.debug("Не удалось сохранить выставления ({})", type(error).__name__)
        if pending:
            await asyncio.wait(pending, timeout=SALE_ENRICHMENT_WAIT if sale_tasks else ALERT_ENRICHMENT_WAIT)
        sampled = tuple(nearby)
        sampled_until = time.monotonic() + LIVE_LISTING_TTL
        for lot in lots:
            previous = observed.get((lot.market, lot.id))
            if previous is not None or ((self.has_sale_access or comparable_fetch) and lot.number and lot.collection):
                detail = _LotDetails(lot, previous, sampled, sampled_until, comparable_fetch)
                self._put(self._details, self._detail_key(lot), detail, 3600)
        return {
            (lot.market, lot.id): self._notes(lot, observed.get((lot.market, lot.id)), sampled)
            for lot in lots
        }

    def _schedule_asks(self, lots: list, fetch: ListingFetch | None) -> list[asyncio.Task]:
        if fetch is None:
            return []
        pending = []
        for lot in lots:
            if not (lot.collection and lot.model and lot.backdrop and _serial_class(lot.number)):
                continue
            key = self._ask_key(lot)
            if self._get(self._active_asks, key) is not None:
                continue
            task = self._ask_tasks.get(key)
            now = time.monotonic()
            if task is None and now >= self._next_ask_by_market.get(lot.market, 0.0):
                self._next_ask_by_market[lot.market] = now + LIVE_REQUEST_SPACING
                task = asyncio.create_task(self._refresh_asks(lot, key, fetch))
                self._ask_tasks[key] = task
            if task is not None:
                pending.append(task)
        return pending

    async def _refresh_asks(self, lot, key: tuple, fetch: ListingFetch) -> None:
        try:
            rows = await asyncio.wait_for(fetch(lot), timeout=3.5)
        except Exception as error:
            logger.debug("Оценка текущих выставлений недоступна ({})", type(error).__name__)
        else:
            if rows is not None:
                self._put(self._active_asks, key, tuple(rows), LIVE_LISTING_TTL)
        finally:
            self._ask_tasks.pop(key, None)

    def _schedule_quote(self) -> None:
        if time.monotonic() >= self._next_quote_refresh and (
            self._quote_task is None or self._quote_task.done()
        ):
            self._quote_task = asyncio.create_task(self._refresh_quote())

    async def _refresh_quote(self) -> None:
        try:
            quote = await self.rates.get_quote()
        except Exception as error:
            logger.debug("Курс GRAM недоступен ({})", type(error).__name__)
            quote = None
        self._next_quote_refresh = time.monotonic() + (300 if quote is not None else 60)
        if quote is not None:
            if self._quote is None:
                logger.info("Курс GRAM/RUB получен")
            self._quote = quote

    def _quote_is_fresh(self) -> bool:
        if self._quote is None:
            return False
        age = datetime.now(timezone.utc) - self._quote.as_of
        return -timedelta(minutes=2) <= age <= timedelta(minutes=20)

    def _schedule_sales(self, lots: list) -> list[asyncio.Task]:
        pending = []
        for lot in lots:
            if not lot.collection or not lot.number or lot.price_unit.upper() not in NATIVE_UNITS:
                continue
            exact_key = self._exact_key(lot)
            similar_key = self._similar_key(lot)
            if self._get(self._exact, exact_key) is not None:
                continue
            task = self._lookups.get(exact_key)
            if task is None and len(self._lookups) < MAX_LOOKUPS:
                task = asyncio.create_task(self._refresh_sales(lot, exact_key, similar_key))
                self._lookups[exact_key] = task
            if task is not None:
                pending.append(task)
        return pending

    async def _refresh_sales(self, lot, exact_key: tuple, similar_key: tuple) -> None:
        try:
            raw_id = lot.raw.get("collection_id") or lot.raw.get("collectionId") or ""
            if not re.fullmatch(r"[a-fA-F0-9-]{36}", str(raw_id)):
                raw_id = ""
            result = await self.sales.lookup(
                lot.collection, lot.number, model=lot.model, backdrop=lot.backdrop,
                portals_collection_id=str(raw_id),
            )
        except Exception as error:
            logger.debug("История продаж недоступна ({})", type(error).__name__)
        else:
            self._remember_sales(exact_key, similar_key, result)
        finally:
            self._lookups.pop(exact_key, None)

    def _remember_sales(self, exact_key: tuple, similar_key: tuple, result: HistoryResult) -> None:
        lifetime = NO_HISTORY_CACHE_SECONDS if result.warnings else HISTORY_CACHE_SECONDS
        self._put(self._exact, exact_key, result.exact, lifetime)
        if result.comparable or self._get(self._similar, similar_key) is None:
            self._put(self._similar, similar_key, result.comparable, lifetime)

    @staticmethod
    def _get(cache: OrderedDict, key: tuple):
        stored = cache.get(key)
        return stored[1] if stored and stored[0] > time.monotonic() else None

    @staticmethod
    def _put(cache: OrderedDict, key: tuple, value, lifetime: float) -> None:
        cache[key] = (time.monotonic() + lifetime, value)
        cache.move_to_end(key)
        while len(cache) > MAX_CACHE_ENTRIES:
            cache.popitem(last=False)

    @staticmethod
    def _exact_key(lot) -> tuple:
        return lot.collection.casefold(), str(lot.number)

    @staticmethod
    def _similar_key(lot) -> tuple:
        return lot.collection.casefold(), lot.model.casefold(), lot.backdrop.casefold()

    @staticmethod
    def _ask_key(lot) -> tuple:
        return (lot.market, *MarketInsights._similar_key(lot), lot.symbol.casefold())

    @staticmethod
    def _detail_key(lot) -> str:
        return blake2s(f"{lot.market}:{lot.id}".encode("utf-8"), digest_size=12).hexdigest()

    def detail_callback(self, lot) -> str | None:
        key = self._detail_key(lot)
        return f"sale:{key}" if self._get(self._details, key) is not None else None

    async def detail_text(self, key: str) -> str | None:
        context = self._get(self._details, key)
        if context is None:
            return None
        lot = context.lot
        previous = context.previous
        pending = self._schedule_asks([lot], context.fetch)
        if self.has_sale_access:
            pending.extend(self._schedule_sales([lot]))
        waiting = []
        if pending:
            _, waiting = await asyncio.wait(pending, timeout=5)

        text = [f"{lot.collection[:80]} #{str(lot.number)[:18]}"]
        sampled = context.sampled if context.sampled_until > time.monotonic() else ()
        if lot.price_ton is not None:
            text.append(f"Цена в алерте: {_amount(lot.price_ton)} {lot.price_unit}")
        text.append(self._verdict(lot, sampled))
        exact = self._get(self._exact, self._exact_key(lot)) or []
        similar = self._get(self._similar, self._similar_key(lot)) or []
        lines = []
        for title, sales in (("Продажи этого номера", exact), ("Продажи похожих подарков", similar)):
            eligible = [sale for sale in sales if sale.currency.upper() in NATIVE_UNITS][:MAX_HISTORY_DETAILS]
            if eligible:
                lines.append(title)
                lines.extend(
                    f"{_date(sale.sold_at)} · {_market_name(sale.market)} · "
                    f"#{sale.number} · {_amount(sale.price)} {sale.currency}"
                    for sale in eligible
                )
        if previous is not None:
            lines.append(
                f"Ранее выставляли · замечено {_date(previous.observed_at)} · "
                f"{_market_name(previous.market)} · {_amount(previous.price)} GRAM"
            )
        if waiting:
            lines.append("Источник ещё отвечает. Проверь историю через несколько секунд.")
        return "\n".join(text + lines)

    def _notes(self, lot, observed, sampled=()) -> list[str]:
        price = lot.price_ton
        if lot.price_unit.upper() not in NATIVE_UNITS or price is None or not isfinite(price) or price <= 0:
            return []
        lines = []
        if self._quote_is_fresh():
            lines.append(_rate_note(price, self._quote))

        exact = self._get(self._exact, self._exact_key(lot)) or []
        latest = max((sale for sale in exact if sale.currency.upper() in NATIVE_UNITS),
                     key=lambda sale: sale.sold_at, default=None)
        if latest is not None:
            lines.append(
                f"Продажа этого №: {_amount(latest.price)} {latest.currency} · "
                f"{_market_name(latest.market)} · {_date(latest.sold_at)}"
            )
        elif observed is not None:
            lines.append(f"Ранее выставляли: {_amount(observed.price)} GRAM · замечено {_date(observed.observed_at)}")

        lines.append(self._verdict(lot, sampled))
        return lines

    def _verdict(self, lot, sampled) -> str:
        comparable = self._get(self._similar, self._similar_key(lot)) or []
        if comparable and lot.model and lot.backdrop:
            serial_class = _serial_class(lot.number)
            rows = [
                {"price": sale.price, "currency": "GRAM", "sold_at": sale.sold_at,
                 "collection": sale.collection, "model": sale.model, "background": sale.backdrop,
                 "number": sale.number}
                for sale in comparable if sale.market.casefold() == lot.market.casefold()
                and sale.currency.upper() in NATIVE_UNITS and _serial_class(sale.number) == serial_class
            ]
            # The Portals listing price is what the buyer pays. Budget 2% for a later Portals sale.
            portals = lot.market.casefold() == "portals"
            result = estimate(
                lot.price_ton, "GRAM", rows, collection=lot.collection, model=lot.model,
                background=lot.backdrop,
                number=lot.number,
                purchase_fee=Decimal("0") if portals else None,
                resale_fee=Decimal("0.02") if portals else None,
            )
            note = _estimate_note(result)
            if note:
                return note

        fetched = self._get(self._active_asks, self._ask_key(lot))
        rows = fetched if fetched is not None else sampled
        return _listing_note(estimate_from_listings(lot, rows, floor=lot.floor_ton))


def _rate_note(price: float, quote: GramQuote) -> str:
    rubles = f"{price * quote.rate:,.0f}".replace(",", " ")
    trend = []
    if quote.rub_change_24h is not None:
        trend.append(f"24ч {quote.rub_change_24h:+.1f}%")
    if quote.rub_change_7d is not None:
        trend.append(f"7д {quote.rub_change_7d:+.1f}%")
    changes = f" · {' / '.join(trend)}" if trend else ""
    return f"≈ {rubles} ₽ · GRAM/RUB {quote.rate:.2f}{changes} (CoinGecko)"


def _estimate_note(result) -> str:
    labels = {"below_market": "Стоит рассмотреть", "wait": "Подождать", "above_market": "Дороже рынка"}
    label = labels.get(result.state)
    if label is None or result.reference_price is None:
        return ""
    delta = result.delta_percent
    adjusted = result.fee_adjusted_delta_percent
    detail = f"{delta:+.0f}% к медиане {_amount(result.reference_price)} GRAM"
    if adjusted is not None:
        detail += f" ({adjusted:+.0f}% при комиссии 2%)"
    return f"{label} · {detail} · {result.comparable_count} продаж за {result.window_days} дн."


def _listing_note(result: ListingEstimate) -> str:
    labels = {"consider": "Стоит рассмотреть", "wait": "Подождать",
              "above_market": "Пропустить по этой цене", "insufficient": "Подождать"}
    label = labels[result.state]
    if result.basis == "comparable_listings" and result.reference_price is not None:
        cheapest = _amount(result.cheapest_price)
        if result.reason == "cheaper_matching_listing":
            return f"{label} · есть похожий за {cheapest} {result.currency}"
        traits = "схожие узоры по редкости" if result.symbol_match == "similar_rarity" else "тот же узор"
        return (
            f"{label} · {result.delta_percent:+.0f}% к медиане выставлений · "
            f"{result.comparable_count} аналогов от {cheapest} {result.currency} · {traits}"
        )
    if result.basis == "collection_floor" and result.reference_price is not None:
        return f"{label} · флор коллекции {_amount(result.reference_price)} {result.currency} · мало аналогов"
    return f"{label} · мало сопоставимых лотов и продаж"


def _amount(value) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _date(value: datetime) -> str:
    return value.astimezone(MOSCOW).strftime("%d.%m %H:%M")


def _market_name(value: str) -> str:
    return "MRKT" if value.casefold() == "mrkt" else "Portals"


def _serial_class(value: object) -> str:
    number = str(value).strip().lstrip("#").lstrip("0")
    if not number or not number.isascii() or not number.isdigit() or len(number) > 18:
        return ""
    if int(number) <= 100:
        return "low"
    if len(set(number)) == 1 or number.endswith("00") or number == number[::-1]:
        return "pattern"
    return "regular"
