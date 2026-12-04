"""Historical price indications from comparable, completed NFT sales."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from statistics import median
from unicodedata import normalize

WINDOW_DAYS = 30
RECENT_DAYS = 7
MIN_COMPARABLES = 5
MIN_RECENT = 2
PRICE_BAND = Decimal("10")
FEE_ADJUSTED_BAND = Decimal("5")
MIN_PRICE = Decimal("0.00000001")
MAX_PRICE = Decimal("1000000000")
EARLIEST_MEASUREMENT = datetime.min.replace(tzinfo=timezone.utc) + timedelta(days=WINDOW_DAYS)
COMPLETED_STATUSES = frozenset({"complete", "completed", "sold", "confirmed"})


@dataclass(frozen=True, slots=True)
class PriceEstimate:
    state: str
    currency: str
    comparable_count: int
    recent_count: int
    reason: str
    reference_price: Decimal | None = None
    delta_percent: Decimal | None = None
    fee_adjusted_delta_percent: Decimal | None = None
    window_days: int = WINDOW_DAYS


@dataclass(frozen=True, slots=True)
class _Sale:
    sold_at: datetime
    price: Decimal
    asset_id: str
    number: str


def _label(value: object) -> str:
    if not isinstance(value, str) or len(value) > 256:
        return ""
    return " ".join(normalize("NFKC", value).casefold().split())


def _currency(value: object) -> str:
    currency = _label(value).upper()
    return currency if re.fullmatch(r"[A-Z]{2,8}", currency) else ""


def _decimal(value: object) -> Decimal | None:
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        text = str(value).strip()
        if not text or len(text) > 64:
            return None
        result = Decimal(text)
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _price(value: object) -> Decimal | None:
    result = _decimal(value)
    return result if result is not None and MIN_PRICE <= result <= MAX_PRICE else None


def _timestamp(value: object) -> datetime | None:
    try:
        if isinstance(value, datetime):
            date = value
        elif type(value) in (float, int, Decimal):
            date = datetime.fromtimestamp(float(value), tz=timezone.utc)
        elif isinstance(value, str) and len(value) <= 64:
            value = value.strip()
            if re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", value):
                date = datetime.fromtimestamp(float(value), tz=timezone.utc)
            else:
                date = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
        else:
            return None
        return date.astimezone(timezone.utc) if date.utcoffset() is not None else None
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _asset_id(value: object) -> str:
    # A provider must normalize cross-market identities before calling estimate.
    if type(value) is int and value.bit_length() <= 63:
        value = str(value)
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[A-Za-z0-9:_.-]{1,128}", value):
            return value
    return ""


def _number(value: object) -> str:
    if type(value) is int:
        return str(value) if 0 < value < 10**18 else ""
    if not isinstance(value, str):
        return ""
    text = value.strip().removeprefix("#").strip()
    return str(int(text)) if re.fullmatch(r"[0-9]{1,18}", text) and int(text) > 0 else ""


def _fee(value: object) -> Decimal | None:
    decimal = _decimal(value)
    # Work in fractions, never guess a real fee from a displayed percentage.
    return decimal if decimal is not None and 0 <= decimal < 1 else None


def estimate(
    current_price: object,
    currency: str,
    sales: Iterable[Mapping],
    *,
    collection: str,
    model: str,
    background: str,
    asset_id: str | None = None,
    number: str | int | None = None,
    now: datetime | float | None = None,
    purchase_fee: object = None,
    resale_fee: object = None,
) -> PriceEstimate:
    """Use at most one recent sale per NFT from the given completed-sale feed.

    Sale keys are collection, model, background (or backdrop), price, currency,
    sold_at, plus at least one of asset_id or the collection serial number.
    Fee arguments are verified fractions, such as Decimal('0.05'). A negative
    delta indicates that the current ask is lower than the historical reference.
    """
    measured_at = datetime.now(timezone.utc) if now is None else _timestamp(now)
    price = _price(current_price)
    currency = _currency(currency)
    identity = (_label(collection), _label(model), _label(background))
    if measured_at is None or measured_at < EARLIEST_MEASUREMENT or price is None or not currency or not all(identity):
        return PriceEstimate("insufficient_data", currency, 0, 0, "invalid_input")

    oldest = measured_at - timedelta(days=WINDOW_DAYS)
    recent = measured_at - timedelta(days=RECENT_DAYS)
    current_asset = _asset_id(asset_id)
    current_number = _number(number)
    candidates: list[_Sale] = []
    for sale in sales:
        if not isinstance(sale, Mapping) or _currency(sale.get("currency")) != currency:
            continue
        trait = sale.get("background") or sale.get("backdrop")
        if (_label(sale.get("collection")), _label(sale.get("model")), _label(trait)) != identity:
            continue
        status = sale.get("status")
        if sale.get("completed") is False or (status is not None and _label(status) not in COMPLETED_STATUSES):
            continue
        sold_at = _timestamp(sale.get("sold_at"))
        paid = _price(sale.get("price"))
        if sold_at is None or paid is None or not oldest <= sold_at <= measured_at:
            continue
        serial, asset = _number(sale.get("number")), _asset_id(sale.get("asset_id"))
        if serial or asset:
            candidates.append(_Sale(sold_at, paid, asset, serial))

    # Serial numbers are stable within a collection. If a sale supplies only an
    # asset ID, link it to an observed serial before counting unique gifts.
    candidates.sort(key=lambda sale: (sale.sold_at, -sale.price), reverse=True)
    serials: dict[str, str] = {}
    for sale in candidates:
        if sale.asset_id and sale.number:
            serials.setdefault(sale.asset_id, sale.number)
    current_number = current_number or serials.get(current_asset, "")
    unique: dict[tuple[str, str], _Sale] = {}
    for sale in candidates:
        serial = serials.get(sale.asset_id) or sale.number
        if (current_asset and sale.asset_id == current_asset) or (current_number and serial == current_number):
            continue
        key = ("serial", serial) if serial else ("asset", sale.asset_id)
        unique.setdefault(key, sale)

    samples = list(unique.values())
    count = len(samples)
    recent_count = sum(sale.sold_at >= recent for sale in samples)
    if count < MIN_COMPARABLES:
        return PriceEstimate("insufficient_data", currency, count, recent_count, "too_few_sales")
    if recent_count < MIN_RECENT:
        return PriceEstimate("insufficient_data", currency, count, recent_count, "low_liquidity")

    reference = median(sale.price for sale in samples)
    delta = (price / reference - 1) * 100
    buy_fee, sell_fee = _fee(purchase_fee), _fee(resale_fee)
    adjusted = None
    if buy_fee is not None and sell_fee is not None:
        adjusted = (price * (1 + buy_fee) / (reference * (1 - sell_fee)) - 1) * 100

    if delta >= PRICE_BAND:
        state, reason = "above_market", "above_reference"
    elif delta <= -PRICE_BAND:
        if adjusted is not None and adjusted > -FEE_ADJUSTED_BAND:
            state, reason = "wait", "fees_reduce_discount"
        else:
            state, reason = "below_market", "below_reference"
    else:
        state, reason = "wait", "near_reference"
    return PriceEstimate(state, currency, count, recent_count, reason, reference, delta, adjusted)
