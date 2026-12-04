"""Price indications from one snapshot of active offers on the same market."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from statistics import median
from unicodedata import normalize

MIN_COMPARABLES = 3
MEDIAN_BAND = Decimal("15")
CHEAPEST_BAND = Decimal("8")
EXACT_CHEAPER_BAND = Decimal("5")
COMMON_RARITY = Decimal("1")  # The parsers express rarity as a percentage.
SIMILAR_RARITY_RATIO = Decimal("1.25")


@dataclass(frozen=True, slots=True)
class ListingEstimate:
    state: str
    basis: str
    reason: str
    currency: str
    comparable_count: int = 0
    reference_price: Decimal | None = None
    nearest_price: Decimal | None = None
    cheapest_price: Decimal | None = None
    delta_percent: Decimal | None = None
    symbol_match: str | None = None


def _label(value: object) -> str:
    if not isinstance(value, str) or len(value) > 256:
        return ""
    return " ".join(normalize("NFKC", value).casefold().split())


def _decimal(value: object) -> Decimal | None:
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        raw = str(value).strip()
        parsed = Decimal(raw) if raw and len(raw) <= 64 else None
        return parsed if parsed is not None and parsed.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _price(value: object) -> Decimal | None:
    parsed = _decimal(value)
    return parsed if parsed is not None and Decimal("0.00000001") <= parsed <= Decimal("1000000000") else None


def _serial(value: object) -> str:
    if type(value) not in (int, str):
        return ""
    if isinstance(value, int) and not 0 < value < 10**18:
        return ""
    number = str(value).strip()
    if re.fullmatch(r"#?[0-9]{1,18}", number) is None:
        return ""
    return number.lstrip("#").lstrip("0")


def _ordinary_serial(number: str) -> bool:
    if not number or int(number) <= 100:
        return False
    if number.endswith("00") or number == number[::-1] or re.search(r"([0-9])\1\1", number):
        return False
    if any(number == number[:width] * (len(number) // width) for width in range(2, len(number) // 2 + 1)):
        return False
    steps = {(int(right) - int(left)) % 10 for left, right in zip(number, number[1:])}
    return steps not in ({1}, {9})


def _common_rarity(item: object, field: str) -> Decimal | None:
    rarity = _decimal(getattr(item, field, None))
    return rarity if rarity is not None and COMMON_RARITY <= rarity <= 100 else None


def _similar_symbol(candidate: object, rarity: Decimal | None) -> bool:
    other = _common_rarity(candidate, "symbol_rarity")
    return other is not None and rarity is not None and max(other, rarity) <= min(other, rarity) * SIMILAR_RARITY_RATIO


def _traits(lot: object) -> tuple[str, str, str, str, str]:
    return (
        _label(getattr(lot, "market", None)),
        _label(getattr(lot, "collection", None)),
        _label(getattr(lot, "model", None)),
        _label(getattr(lot, "backdrop", None)),
        _label(getattr(lot, "price_unit", None)).upper(),
    )


def _peer_prices(
    lot: object, peers: Iterable[object], traits: tuple[str, str, str, str, str], serial: str, symbol: str,
) -> tuple[list[Decimal], list[Decimal]]:
    rarity = _common_rarity(lot, "symbol_rarity")
    lot_id = getattr(lot, "id", None)
    observations: dict[str, tuple[Decimal, str] | None] = {}
    for candidate in peers:
        if _traits(candidate) != traits or (lot_id and getattr(candidate, "id", None) == lot_id):
            continue
        number = _serial(getattr(candidate, "number", None))
        if number == serial or len(number) != len(serial) or not _ordinary_serial(number):
            continue
        other_symbol = _label(getattr(candidate, "symbol", None))
        if not other_symbol or (other_symbol != symbol and not _similar_symbol(candidate, rarity)):
            continue
        price = _price(getattr(candidate, "price_ton", None))
        if price is None:
            continue
        observation = (price, other_symbol)
        if number not in observations:
            observations[number] = observation
        elif observations[number] != observation:
            # Conflicting asks for the same gift do not establish its current price.
            observations[number] = None

    exact: list[Decimal] = []
    similar: list[Decimal] = []
    for observation in observations.values():
        if observation is not None:
            price, other_symbol = observation
            (exact if other_symbol == symbol else similar).append(price)
    return exact, similar


def _percent(price: Decimal, against: Decimal) -> Decimal:
    return (price - against) * 100 / against


def estimate_from_listings(
    lot: object, comparable_lots: Iterable[object], *, floor: object = None,
) -> ListingEstimate:
    """Use active asks from the supplied snapshot. Pass a verified same-market collection floor.

    A negative delta means the current ask is lower than the reference. The reference
    is the peer median, a cheaper exact match when the sample is small, or the collection
    floor. Nearest is the peer price closest to the current ask. Asking prices alone
    show the current alternatives available to the buyer.
    """
    traits = _traits(lot)
    currency = traits[-1]
    price = _price(getattr(lot, "price_ton", None))
    serial = _serial(getattr(lot, "number", None))
    symbol = _label(getattr(lot, "symbol", None))
    if price is None or not serial or not symbol or not all(traits) or not re.fullmatch(r"[A-Z]{2,8}", currency):
        return ListingEstimate("insufficient", "none", "missing_lot_details", currency)
    if not _ordinary_serial(serial):
        return ListingEstimate("insufficient", "none", "special_serial", currency)

    exact, similar = _peer_prices(lot, comparable_lots, traits, serial, symbol)
    if 0 < len(exact) < MIN_COMPARABLES and _percent(price, min(exact)) >= EXACT_CHEAPER_BAND:
        cheapest = min(exact)
        return ListingEstimate(
            "wait", "comparable_listings", "cheaper_matching_listing", currency,
            comparable_count=len(exact), reference_price=cheapest,
            nearest_price=min(exact, key=lambda ask: (abs(price - ask), ask)),
            cheapest_price=cheapest, delta_percent=_percent(price, cheapest), symbol_match="exact",
        )

    prices = exact if len(exact) >= MIN_COMPARABLES else exact + similar
    cheapest = min(prices, default=None)
    nearest = min(prices, key=lambda ask: (abs(price - ask), ask), default=None)
    symbol_match = "similar_rarity" if similar and len(exact) < MIN_COMPARABLES else "exact"
    if len(prices) >= MIN_COMPARABLES:
        reference = median(prices)
        delta = _percent(price, reference)
        cheapest_delta = _percent(price, cheapest)
        state, reason = "wait", "comparable_listings_nearby"
        if delta <= -MEDIAN_BAND and cheapest_delta <= -CHEAPEST_BAND:
            state, reason = "consider", "discount_to_comparable_listings"
        elif delta >= MEDIAN_BAND and cheapest_delta >= CHEAPEST_BAND:
            state, reason = "above_market", "premium_to_comparable_listings"
        return ListingEstimate(
            state, "comparable_listings", reason, currency,
            comparable_count=len(prices), reference_price=reference, nearest_price=nearest,
            cheapest_price=cheapest, delta_percent=delta, symbol_match=symbol_match,
        )

    collection_floor = _price(floor)
    rarity_fields = ("model_rarity", "backdrop_rarity", "symbol_rarity")
    if collection_floor is not None and collection_floor <= price and all(_common_rarity(lot, field) is not None for field in rarity_fields):
        delta = _percent(price, collection_floor)
        cheaper_floor = delta >= MEDIAN_BAND
        return ListingEstimate(
            "wait" if cheaper_floor else "insufficient", "collection_floor",
            "collection_floor_cheaper" if cheaper_floor else "collection_floor_only", currency,
            comparable_count=len(prices), reference_price=collection_floor, nearest_price=nearest,
            cheapest_price=cheapest, delta_percent=delta, symbol_match=symbol_match if prices else None,
        )
    return ListingEstimate(
        "insufficient", "comparable_listings" if prices else "none", "too_few_comparables", currency,
        comparable_count=len(prices), nearest_price=nearest, cheapest_price=cheapest,
        symbol_match=symbol_match if prices else None,
    )
