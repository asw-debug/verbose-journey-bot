"""Completed gift sales from the Portals and Swift Gifts partner APIs."""

from __future__ import annotations

import asyncio
import json
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from unicodedata import normalize
from uuid import UUID

import aiohttp

_PORTALS = "https://portal-market.com"
_SWIFT = "https://partners.swiftgifts.tg"
_REQUEST_SPACING = 1.05
_LIMIT = 20
_MAX_CACHE = 256
_MAX_RESPONSE_BYTES = 512 * 1024
_AUTH_BACKOFF_SECONDS = 120
_ENDPOINTS = {
    "catalog": ("GET", f"{_PORTALS}/partners/collections/preview", "collections", 900),
    "portals": ("GET", f"{_PORTALS}/partners/market/actions/", "actions", 90),
    "swift_portals": ("POST", f"{_SWIFT}/api/actions/services/portals", "markets", 90),
    "swift_mrkt": ("POST", f"{_SWIFT}/api/actions/services/mrkt", "markets", 90),
}


@dataclass(frozen=True)
class Sale:
    market: str
    collection: str
    number: int
    model: str
    backdrop: str
    price: Decimal
    currency: str
    sold_at: datetime
    source: str
    event_id: str = ""


@dataclass
class HistoryResult:
    exact: list[Sale] = field(default_factory=list)
    comparable: list[Sale] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    configured: bool = False


class _Unavailable(Exception):
    pass


def _label(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _name_key(value: str) -> str:
    return normalize("NFKC", value).casefold()


def _number(value: object) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
    if type(value) is int and 0 < value <= 2_147_483_647:
        return value
    return None


def _positive(value: object) -> Decimal | None:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and 0 < amount <= 1_000_000_000 else None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _objects(value: object):
    return (row for row in value if isinstance(row, dict)) if isinstance(value, list) else ()


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _portals_sales(rows: list) -> list[Sale]:
    result = []
    for row in _objects(rows):
        if row.get("type") != "purchase":
            continue
        gift = _as_dict(row.get("nft"))
        sold_at = _time(row.get("created_at"))
        number = _number(gift.get("external_collection_number"))
        price = _positive(row.get("amount"))
        name = _label(gift.get("name"))
        if not (sold_at and number and price is not None and name):
            continue
        attributes = {
            entry["type"]: _label(entry.get("value"))
            for entry in _objects(gift.get("attributes"))
            if entry.get("type") in ("model", "backdrop")
        }
        result.append(Sale("portals", name, number, attributes.get("model", ""),
                           attributes.get("backdrop", ""), price, "GRAM", sold_at,
                           "Portals Partners API"))
    return result


def _swift_sales(groups: list, market: str) -> list[Sale]:
    result = []
    for group in _objects(groups):
        if group.get("provider") != market:
            continue
        for row in _objects(group.get("data")):
            normalized = _as_dict(row.get("normalized"))
            gift = _as_dict(normalized.get("gift"))
            price_data = _as_dict(normalized.get("price"))
            venue = _as_dict(normalized.get("market"))
            if venue.get("provider") != market or price_data.get("basis") != "completed_sale":
                continue
            if price_data.get("currency") != "TON":
                continue
            sold_at = _time(row.get("date"))
            number = _number(gift.get("number"))
            price = _positive(price_data.get("ton"))
            name = _label(gift.get("collection"))
            if not (sold_at and number and price is not None and name):
                continue
            attributes = _as_dict(gift.get("attributes"))
            model = _label(_as_dict(attributes.get("model")).get("name"))
            backdrop = _label(_as_dict(attributes.get("backdrop")).get("name"))
            event_id = _label(venue.get("event_id"))
            result.append(Sale(market, name, number, model, backdrop, price, "TON",
                               sold_at, "Swift Gifts", event_id))
    return result


class _Feed:
    def __init__(self, session, headers: dict, label: str, endpoints: tuple[str, ...]):
        self._session = session
        self._headers = headers
        self.label = label
        self._endpoints = endpoints
        self._lock = asyncio.Lock()
        self._next_request = 0.0
        self._blocked_until = 0.0
        self._cache = OrderedDict()

    async def read(self, endpoint: str, *, params=None, body=None) -> list:
        if endpoint not in self._endpoints:
            raise RuntimeError("Unexpected history endpoint")
        method, url, field, ttl = _ENDPOINTS[endpoint]
        cache_key = (endpoint, tuple(sorted((params or {}).items())), json.dumps(body, sort_keys=True))
        clock = asyncio.get_running_loop().time
        try:
            async with self._lock:
                cached = self._cache.get(cache_key)
                if cached and cached[0] > clock():
                    self._cache.move_to_end(cache_key)
                    return cached[1]
                if self._blocked_until > clock():
                    raise _Unavailable(f"{self.label} временно ограничил доступ к истории.")
                await asyncio.sleep(max(0.0, self._next_request - clock()))
                self._next_request = clock() + _REQUEST_SPACING
                options = {"headers": self._headers, "params": params, "allow_redirects": False,
                           "timeout": aiohttp.ClientTimeout(total=5)}
                if body is not None:
                    options["json"] = body
                async with self._session.request(method, url, **options) as response:
                    if response.status == 429:
                        delays = (_positive(response.headers.get(header)) or Decimal(0)
                                  for header in ("Retry-After", "X-RateLimit-Reset"))
                        delay = float(min(max(delays), Decimal(300)))
                        self._blocked_until = clock() + max(_REQUEST_SPACING, delay)
                        raise _Unavailable(f"{self.label} временно ограничил частоту запросов.")
                    if response.status in (401, 402, 403):
                        self._blocked_until = clock() + _AUTH_BACKOFF_SECONDS
                        raise _Unavailable(f"{self.label} отклонил запрос истории. Проверьте доступ API.")
                    if response.status != 200:
                        raise _Unavailable(f"{self.label} временно не отвечает.")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise _Unavailable(f"{self.label} вернул слишком большой ответ.")
                        data.extend(chunk)
                    payload = _as_dict(json.loads(data))
                rows = payload.get(field)
                if not isinstance(rows, list) or _as_dict(payload.get("meta")).get("partial"):
                    raise _Unavailable(f"{self.label} не вернул полную страницу истории.")
                self._cache[cache_key] = (clock() + ttl, rows)
                self._cache.move_to_end(cache_key)
                if len(self._cache) > _MAX_CACHE:
                    self._cache.popitem(last=False)
                return rows
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            raise _Unavailable(f"{self.label} временно не отвечает.") from None


class SaleHistory:
    """Uses a dedicated aiohttp session without default auth, cookies, or proxies."""

    def __init__(self, session, swift_api_key: str = "", portals_auth: str = ""):
        swift = (swift_api_key or "").strip()
        partner = re.fullmatch(r"(?i:partners) +([!-~]+)", (portals_auth or "").strip())
        self._swift = (
            _Feed(session, {"X-API-KEY": swift}, "Swift Gifts", ("swift_mrkt", "swift_portals"))
            if re.fullmatch(r"[!-~]+", swift) else None
        )
        self._portals = (
            _Feed(session, {"Authorization": f"partners {partner[1]}"}, "Portals", ("catalog", "portals"))
            if partner else None
        )
        self.configured = self._swift is not None or self._portals is not None

    async def _portals_collection(self, collection: str, provided: str) -> str:
        if provided:
            try:
                return str(UUID(provided))
            except (ValueError, AttributeError):
                pass
        preview = await self._portals.read("catalog")
        requested = _name_key(collection)
        for row in _objects(preview):
            if requested in (_name_key(_label(row.get("name"))), _name_key(_label(row.get("short_name")))):
                try:
                    return str(UUID(str(row.get("id"))))
                except ValueError:
                    continue
        raise _Unavailable("Коллекция в каталоге Portals не найдена.")

    async def _fetch(self, endpoint, collection, number, model, backdrop, portals_collection_id):
        warnings = []
        exact = []
        comparable = []
        direct = endpoint == "portals"
        feed = self._portals if direct else self._swift
        market = endpoint.removeprefix("swift_")
        if direct:
            try:
                collection_id = await self._portals_collection(collection, portals_collection_id)
            except _Unavailable as error:
                return exact, comparable, [str(error)]
        for similar in (False, True):
            if similar and not (model or backdrop):
                continue
            try:
                if direct:
                    params = {"collection_id": collection_id, "action_types": "buy", "limit": _LIMIT}
                    if similar:
                        if model:
                            params["filter_by_models"] = model
                        if backdrop:
                            params["filter_by_backdrops"] = backdrop
                    else:
                        params["external_collection_number"] = number
                    sales = _portals_sales(await feed.read(endpoint, params=params))
                else:
                    body = {"type": "buy", "collections": [collection]}
                    if similar:
                        if model:
                            body["models"] = [model]
                        if backdrop:
                            body["backdrops"] = [backdrop]
                    else:
                        body["number"] = number
                    params = {"page": 0, "limit": _LIMIT}
                    sales = _swift_sales(await feed.read(endpoint, params=params, body=body), market)
            except _Unavailable as error:
                warnings.append(str(error))
                continue
            for sale in sales:
                if _name_key(sale.collection) != _name_key(collection):
                    continue
                if not similar and sale.number == number:
                    exact.append(sale)
                if (similar and sale.number != number
                    and (not model or _name_key(sale.model) == _name_key(model))
                    and (not backdrop or _name_key(sale.backdrop) == _name_key(backdrop))):
                    comparable.append(sale)
        return exact, comparable, warnings

    async def lookup(self, collection: str, number: int, *, model: str = "", backdrop: str = "",
                     portals_collection_id: str = "") -> HistoryResult:
        if not self.configured:
            return HistoryResult()
        collection, model, backdrop = map(_label, (collection, model, backdrop))
        number = _number(number)
        if not collection or len(collection) > 200 or number is None or max(len(model), len(backdrop)) > 200:
            return HistoryResult(warnings=["Недостаточно данных для запроса истории."], configured=True)
        endpoints = []
        if self._portals:
            endpoints.append("portals")
        if self._swift:
            endpoints.append("swift_mrkt")
            if not self._portals:
                endpoints.append("swift_portals")
        tasks = [asyncio.create_task(self._fetch(endpoint, collection, number, model, backdrop,
                                                 portals_collection_id)) for endpoint in endpoints]
        try:
            done, pending = await asyncio.wait(tasks, timeout=12)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        exact, comparable, warnings = [], [], []
        if pending:
            warnings.append("Один из источников истории не успел ответить.")
        for task in tasks:
            if task not in done:
                continue
            direct_sales, similar_sales, source_warnings = task.result()
            exact.extend(direct_sales)
            comparable.extend(similar_sales)
            warnings.extend(source_warnings)
        return HistoryResult(_unique(exact), _unique(comparable), list(dict.fromkeys(warnings)), True)


def _unique(sales: list[Sale]) -> list[Sale]:
    unique = {}
    for sale in sales:
        key = (sale.market, sale.event_id) if sale.event_id else (
            sale.market, sale.number, sale.sold_at, sale.price, sale.currency
        )
        unique[key] = sale
    return sorted(unique.values(), key=lambda sale: sale.sold_at, reverse=True)[:_LIMIT]
