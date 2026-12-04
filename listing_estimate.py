"""Price indications from one snapshot of active offers on the same market."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from statistics import median
from unicodedata import normalize

MIN_EXACT = 3
MIN_BROADER = 4
EXACT_MEDIAN_DISCOUNT = Decimal("8")
EXACT_MEDIAN_PREMIUM = Decimal("12")
EXACT_CHEAPER_BAND = Decimal("5")
BROAD_MEDIAN_DISCOUNT = Decimal("15")
BROAD_CHEAPEST_DISCOUNT = Decimal("10")
NEAR_FLOOR_BAND = Decimal("3")
COMMON_RARITY = Decimal("1")  # The parsers express rarity as a percentage.
SIMILAR_RARITY_RATIO = Decimal("1.5")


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
    number_match: str | None = None


@dataclass(frozen=True, slots=True)
class _Comparable:
    price: Decimal
    same_symbol: bool
    same_width: bool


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


def _nearby_serial(left: str, right: str) -> bool:
    if len(left) == len(right):
        return True
    if min(len(left), len(right)) < 4 or abs(len(left) - len(right)) != 1:
        return False
    low, high = sorted((int(left), int(right)))
    return high <= 3 * low


def _traits(lot: object) -> tuple[str, str, str, str, str]:
    return (
        _label(getattr(lot, "market", None)),
        _label(getattr(lot, "collection", None)),
        _label(getattr(lot, "model", None)),
        _label(getattr(lot, "backdrop", None)),
        _label(getattr(lot, "price_unit", None)).upper(),
    )


def _comparables(
    lot: object, peers: Iterable[object], traits: tuple[str, str, str, str, str], serial: str, symbol: str,
) -> list[_Comparable]:
    rarity = _common_rarity(lot, "symbol_rarity")
    lot_id = getattr(lot, "id", None)
    observations: dict[str, tuple[Decimal, str] | None] = {}
    for candidate in peers:
        if _traits(candidate) != traits or (lot_id and getattr(candidate, "id", None) == lot_id):
            continue
        number = _serial(getattr(candidate, "number", None))
        if number == serial or not _ordinary_serial(number) or not _nearby_serial(number, serial):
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

    return [
        _Comparable(observation[0], observation[1] == symbol, len(number) == len(serial))
        for number, observation in observations.items() if observation is not None
    ]


def _percent(price: Decimal, against: Decimal) -> Decimal:
    return (price - against) * 100 / against


def _active_result(
    price: Decimal, currency: str, peers: list[_Comparable], *, exact: bool,
) -> ListingEstimate | None:
    if not peers:
        return None
    prices = [peer.price for peer in peers]
    cheapest = min(prices)
    nearest = min(prices, key=lambda ask: (abs(price - ask), ask))
    reference = median(prices)
    delta = _percent(price, reference)
    from_cheapest = _percent(price, cheapest)
    count = len(prices)
    if exact:
        if count >= MIN_EXACT and delta >= EXACT_MEDIAN_PREMIUM:
            state, reason = "above_market", "premium_to_comparable_listings"
        elif from_cheapest >= EXACT_CHEAPER_BAND:
            state, reason, reference = "wait", "cheaper_matching_listing", cheapest
        elif count < MIN_EXACT:
            return None
        elif from_cheapest <= -EXACT_CHEAPER_BAND or (from_cheapest <= 0 and delta <= -EXACT_MEDIAN_DISCOUNT):
            state, reason = "consider", "discount_to_comparable_listings"
        else:
            state, reason = "neutral", "comparable_listings_nearby"
    else:
        if count < MIN_BROADER:
            return None
        if delta <= -BROAD_MEDIAN_DISCOUNT and from_cheapest <= -BROAD_CHEAPEST_DISCOUNT:
            state, reason = "consider", "discount_to_broader_listings"
        elif abs(delta) <= BROAD_MEDIAN_DISCOUNT:
            state, reason = "neutral", "broader_listings_nearby"
        else:
            state, reason = "insufficient", "broader_listings_inconclusive"
    return ListingEstimate(
        state, "comparable_listings", reason, currency,
        comparable_count=count, reference_price=reference, nearest_price=nearest,
        cheapest_price=cheapest, delta_percent=_percent(price, reference),
        symbol_match="exact" if all(peer.same_symbol for peer in peers) else "similar_rarity",
        number_match="same_width" if all(peer.same_width for peer in peers) else "nearby_width",
    )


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
    if price is None or not all(traits[:2]) or not re.fullmatch(r"[A-Z]{2,8}", currency):
        return ListingEstimate("insufficient", "none", "missing_lot_details", currency)

    ordinary = _ordinary_serial(serial)
    if serial and not ordinary:
        return ListingEstimate("insufficient", "none", "special_serial", currency)
    has_traits = bool(symbol and traits[2] and traits[3])
    peers = _comparables(lot, comparable_lots, traits, serial, symbol) if ordinary and has_traits else []
    exact = [peer for peer in peers if peer.same_symbol and peer.same_width]
    exact_result = _active_result(price, currency, exact, exact=True)
    if exact_result is not None:
        return exact_result

    same_width = [peer for peer in peers if peer.same_width]
    same_symbol = [peer for peer in peers if peer.same_symbol]
    broader = next((group for group in (same_width, same_symbol, peers) if len(group) >= MIN_BROADER), peers)
    broad_result = _active_result(price, currency, broader, exact=False)
    if broad_result is not None and broad_result.state != "insufficient":
        return broad_result

    collection_floor = _price(floor)
    if collection_floor is not None:
        delta = _percent(price, collection_floor)
        rarity_fields = ("model_rarity", "backdrop_rarity", "symbol_rarity")
        ordinary_traits = has_traits and all(_common_rarity(lot, field) is not None for field in rarity_fields)
        if ordinary and ordinary_traits and abs(delta) <= NEAR_FLOOR_BAND:
            return ListingEstimate(
                "consider", "collection_floor", "near_collection_floor", currency,
                comparable_count=len(peers), reference_price=collection_floor, delta_percent=delta,
            )
        if collection_floor <= price and broad_result is None:
            return ListingEstimate(
                "insufficient", "collection_floor", "collection_floor_only", currency,
                comparable_count=len(peers), reference_price=collection_floor,
            )

    if broad_result is not None:
        return broad_result
    reason = "too_few_comparables"
    if not serial or not has_traits:
        reason = "missing_lot_details"
    return ListingEstimate("insufficient", "none", reason, currency, comparable_count=len(peers))
