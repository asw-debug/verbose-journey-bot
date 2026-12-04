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

from gift_colors import GiftColors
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
ALERT_ENRICHMENT_WAIT = 2.3
MAX_HISTORY_DETAILS = 3
LIVE_LISTING_TTL = 25.0
BACKGROUND_FLOOR_TTL = 60.0
PARTIAL_FLOOR_TTL = 12.0
LIVE_REQUEST_SPACING = 8.0
ListingFetch = Callable[[object], Awaitable[list | None]]
FloorFetch = Callable[[object], Awaitable[dict[str, float] | None]]


@dataclass(frozen=True, slots=True)
class _LotDetails:
    lot: object
    previous: object
    sampled: tuple
    sampled_until: float
    fetch: ListingFetch | None
    floor_fetch: FloorFetch | None


class MarketInsights:
    def __init__(
        self, rates: GramRate, sales: SaleHistory, listings: ListingHistory, *, has_sale_access: bool,
        colors: GiftColors | None = None,
    ) -> None:
        self.rates = rates
        self.sales = sales
        self.listings = listings
        self.has_sale_access = has_sale_access
        self.colors = colors
        self._quote: GramQuote | None = None
        self._quote_task: asyncio.Task | None = None
        self._next_quote_refresh = 0.0
        self._lookups: dict[tuple, asyncio.Task] = {}
        self._exact: OrderedDict = OrderedDict()
        self._similar: OrderedDict = OrderedDict()
        self._details: OrderedDict = OrderedDict()
        self._active_asks: OrderedDict = OrderedDict()
        self._background_floors: OrderedDict = OrderedDict()
        self._ask_tasks: dict[tuple, asyncio.Task] = {}
        self._color_tasks: dict[str, asyncio.Task] = {}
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
        logger.info("Флоры Onyx и Black и анализ монохрома включены")
        self._schedule_quote()

    async def close(self) -> None:
        pending = [*self._lookups.values(), *self._ask_tasks.values(), *self._color_tasks.values()]
        if self._quote_task is not None:
            pending.append(self._quote_task)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self.listings.close()

    async def annotate(
        self, lots: list, nearby: list, *, comparable_fetch: ListingFetch | None = None,
        floor_fetch: FloorFetch | None = None,
    ) -> dict[tuple[str, str], list[str]]:
        pending = []
        if lots:
            self._schedule_quote()
            if self._quote_task is not None and not self._quote_is_fresh():
                pending.append(self._quote_task)
            if self.has_sale_access:
                pending.extend(self._schedule_sales(lots))
            pending.extend(self._schedule_asks(lots, comparable_fetch, floor_fetch))
            pending.extend(self._schedule_colors(lots))

        observed = {}
        if self._recording_enabled and (lots or nearby):
            try:
                observed = await self.listings.observe(lots + nearby, report_for=lots)
            except Exception as error:
                logger.debug("Не удалось сохранить выставления ({})", type(error).__name__)
        if pending:
            await asyncio.wait(pending, timeout=ALERT_ENRICHMENT_WAIT)
        sampled = tuple(nearby)
        sampled_until = time.monotonic() + LIVE_LISTING_TTL
        notes = {}
        for lot in lots:
            previous = observed.get((lot.market, lot.id))
            if previous is not None or (lot.number and lot.collection):
                detail = _LotDetails(lot, previous, sampled, sampled_until, comparable_fetch, floor_fetch)
                self._put(self._details, self._detail_key(lot), detail, 3600)
            notes[(lot.market, lot.id)] = await self._notes(lot, previous, sampled)
        return notes

    def _schedule_colors(self, lots: list) -> list[asyncio.Task]:
        if self.colors is None:
            return []
        pending = []
        for lot in lots:
            if not lot.nft_url or self.colors.note(lot):
                continue
            key = self._detail_key(lot)
            task = self._color_tasks.get(key)
            if task is None and len(self._color_tasks) < 2:
                task = asyncio.create_task(self._refresh_colors(lot, key))
                self._color_tasks[key] = task
            if task is not None:
                pending.append(task)
        return pending

    async def _refresh_colors(self, lot, key: str) -> None:
        try:
            await self.colors.lookup(lot)
        except Exception as error:
            logger.debug("Анализ монохрома недоступен ({})", type(error).__name__)
        finally:
            self._color_tasks.pop(key, None)

    def _schedule_asks(
        self, lots: list, fetch: ListingFetch | None, floor_fetch: FloorFetch | None,
    ) -> list[asyncio.Task]:
        if fetch is None and floor_fetch is None:
            return []
        pending = []
        for lot in lots:
            if not (lot.collection and lot.model and lot.backdrop):
                continue
            key = self._ask_key(lot)
            need_comparables = fetch is not None and self._get(self._active_asks, key) is None
            need_floors = floor_fetch is not None and self._get(self._background_floors, key) is None
            if not (need_comparables or need_floors):
                continue
            task = self._ask_tasks.get(key)
            now = time.monotonic()
            if task is None and now >= self._next_ask_by_market.get(lot.market, 0.0):
                self._next_ask_by_market[lot.market] = now + LIVE_REQUEST_SPACING
                task = asyncio.create_task(self._refresh_asks(
                    lot, key, fetch if need_comparables else None, floor_fetch if need_floors else None,
                ))
                self._ask_tasks[key] = task
            if task is not None:
                pending.append(task)
        return pending

    async def _refresh_asks(
        self, lot, key: tuple, fetch: ListingFetch | None, floor_fetch: FloorFetch | None,
    ) -> None:
        try:
            if floor_fetch is not None:
                try:
                    floors = await asyncio.wait_for(floor_fetch(lot), timeout=4.5)
                except Exception as error:
                    logger.debug("Флоры модели недоступны ({})", type(error).__name__)
                else:
                    if floors is not None:
                        complete = {"Onyx", "Black", "Current"} <= floors.keys()
                        lifetime = BACKGROUND_FLOOR_TTL if complete else PARTIAL_FLOOR_TTL
                        self._put(self._background_floors, key, floors, lifetime)
            if fetch is not None:
                try:
                    rows = await asyncio.wait_for(fetch(lot), timeout=3.0)
                    if rows is not None:
                        self._put(self._active_asks, key, tuple(rows), LIVE_LISTING_TTL)
                        if rows and self._recording_enabled:
                            await self.listings.observe(rows, report_for=[])
                except Exception as error:
                    logger.debug("Оценка текущих выставлений недоступна ({})", type(error).__name__)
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
        return (lot.market, *MarketInsights._similar_key(lot))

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
        pending = self._schedule_asks([lot], context.fetch, context.floor_fetch)
        pending.extend(self._schedule_colors([lot]))
        if self.has_sale_access:
            pending.extend(self._schedule_sales([lot]))
        waiting = []
        if pending:
            _, waiting = await asyncio.wait(pending, timeout=6)

        text = [f"{lot.collection[:80]} #{str(lot.number)[:18]}"]
        sampled = context.sampled if context.sampled_until > time.monotonic() else ()
        if lot.price_ton is not None:
            text.append(f"Цена в алерте: {_amount(lot.price_ton)} {lot.price_unit}")
        text.extend(await self._price_notes(lot, sampled))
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

    async def _notes(self, lot, observed, sampled=()) -> list[str]:
        price = lot.price_ton
        if lot.price_unit.upper() not in NATIVE_UNITS or price is None or not isfinite(price) or price <= 0:
            return []
        lines = await self._price_notes(lot, sampled)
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

        return lines

    async def _price_notes(self, lot, sampled) -> list[str]:
        floors = self._get(self._background_floors, self._ask_key(lot)) or {}
        notes = [await self._verdict(lot, sampled, floors.get("Current"))]
        if lot.model and lot.backdrop:
            notes.append(
                f"🌑 Флор модели · Onyx {_floor_value(floors.get('Onyx'), lot.price_unit)} · "
                f"Black {_floor_value(floors.get('Black'), lot.price_unit)}"
            )
        if self.colors is not None and lot.nft_url and lot.model and lot.backdrop:
            notes.append(self.colors.note(lot) or "🎨 Монохром · результат в «Цена и история»")
        return notes

    async def _verdict(self, lot, sampled, model_floor=None) -> str:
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

        fetched = self._get(self._active_asks, self._ask_key(lot)) or ()
        current_ids = {row.id for row in fetched}
        nearby = [row for row in sampled if row.id not in current_ids]
        current = estimate_from_listings(lot, (*nearby, *fetched), floor=lot.floor_ton)
        if current.basis == "comparable_listings" and current.state != "insufficient":
            return _listing_note(current)

        if self._recording_enabled and current.reason != "special_serial":
            try:
                older = await self.listings.comparable_asks(lot)
            except Exception as error:
                logger.debug("Сравнение с базой недоступно ({})", type(error).__name__)
            else:
                historic = estimate_from_listings(lot, older)
                if (historic.comparable_count >= 4 and historic.delta_percent is not None
                        and historic.reason != "cheaper_matching_listing"):
                    delta = historic.delta_percent
                    label = "🟡 Около прежних цен"
                    if historic.state == "consider" and delta <= -20:
                        label = "🟢 Стоит рассмотреть"
                    elif historic.state == "above_market" and delta >= 25:
                        label = "🔴 Выше прежних цен"
                    return (
                        f"{label} · {delta:+.0f}% к медиане базы "
                        f"({_amount(historic.reference_price)} {historic.currency}, "
                        f"{historic.comparable_count} выставлений за 14 дн.)"
                    )

        if model_floor and lot.price_ton is not None and isfinite(model_floor) and model_floor > 0:
            delta = (lot.price_ton / model_floor - 1) * 100
            label = "🟡 Ориентир по модели"
            if current.reason == "special_serial":
                label = "🟡 Особый номер · отдельная оценка"
            elif abs(delta) <= 3 and current.reason != "missing_lot_details":
                label = "🟢 У флора модели"
            return f"{label} · {delta:+.0f}% к флору этого фона ({_amount(model_floor)} {lot.price_unit})"
        return _listing_note(current)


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
    labels = {"below_market": "🟢 Стоит рассмотреть", "wait": "🟡 Около цен продаж",
              "above_market": "🔴 Дороже рынка"}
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
    labels = {"consider": "🟢 Стоит рассмотреть", "wait": "🟡 Есть дешевле",
              "neutral": "🟡 Около цены аналогов", "above_market": "🔴 Пропустить по этой цене",
              "insufficient": "⚪ Мало данных для оценки"}
    label = labels[result.state]
    if result.reason == "cheaper_matching_listing":
        return f"{label} · похожий лот {_floor_value(result.cheapest_price, result.currency)}"
    if result.basis == "comparable_listings" and result.delta_percent is not None:
        traits = "схожие узоры по редкости" if result.symbol_match == "similar_rarity" else "тот же узор"
        if result.number_match == "nearby_width":
            traits += ", близкие номера"
        return (
            f"{label} · {result.delta_percent:+.0f}% к медиане выставлений · "
            f"{result.comparable_count} аналогов от {_floor_value(result.cheapest_price, result.currency)} · {traits}"
        )
    if result.basis == "collection_floor" and result.reference_price is not None:
        label = "🟢 У флора коллекции" if result.state == "consider" else label
        return f"{label} · минимум {_floor_value(result.reference_price, result.currency)}"
    if result.reason == "special_serial":
        return "⚪ Особый номер · мало данных для оценки"
    if result.cheapest_price is not None:
        return f"{label} · аналог от {_floor_value(result.cheapest_price, result.currency)}"
    return label


def _floor_value(value, currency: str) -> str:
    return f"{_amount(value)} {currency}" if value is not None else "—"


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
