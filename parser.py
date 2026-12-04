"""живой парсер Portals: свежие лоты со статусом listed.

Два способа авторизации (переключается само или через API_MODE в .env):

1. Partners API — рекомендуемый.
   Ключ: мини-приложение Portals → профиль → Partner API
   или ссылка https://t.me/portals/market?startapp=to_partnerapi
   Заголовок: Authorization: partners <ключ>
   Адрес:     GET https://portal-market.com/partners/nfts/search

2. Токен мини-приложения (tma).
   web.telegram.org → @portals → F12 → Network → любой запрос к portal-market.com
   Заголовок Authorization целиком, начинается с «tma ».
   Живёт несколько дней, потом надо копировать заново.
   Адрес: GET https://portal-market.com/api/nfts/search
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from curl_cffi.requests import AsyncSession
from loguru import logger

import config
from links import clean_number, telegram_nft_url
from storage import Storage


AUTH_FAIL = (
    "[PORTALS] AUTH_TOKEN не принят. "
    "Открой Portals → профиль → Partner API "
    "(или https://t.me/portals/market?startapp=to_partnerapi), "
    "скопируй ключ целиком и вставь в .env в AUTH_TOKEN. "
    "Префикс «partners» писать не нужно. Перезапусти start.bat."
)
_COMPARABLE_LIMIT = 16
_COMPARABLE_TIMEOUT = 2.0
_COMPARABLE_COOLDOWN = 15.0
_COMPARABLE_CACHE_TTL = 20.0
_COMPARABLE_CACHE_SIZE = 64
_ACCOUNT_INTERVAL = 1.05
_BACKDROP_LIMIT = 50
_BACKDROP_TTL = 60.0
_DARK_FILTERS = {"Onyx": "Onyx Black", "Black": "Black"}
_DARK_BACKDROPS = {"onyx black": "Onyx", "onyx": "Onyx", "black": "Black"}


@dataclass
class Lot:
    """один лот с живого рынка. поля те же, что у MRKT, чтобы фильтры не менять."""

    id: str
    category: str
    title: str
    collection: str = ""
    number: str = ""
    model: str = ""
    backdrop: str = ""
    symbol: str = ""
    model_rarity: float | None = None
    backdrop_rarity: float | None = None
    symbol_rarity: float | None = None
    price_ton: float | None = None
    price_usdt: float | None = None
    price_stars: float | None = None
    floor_ton: float | None = None
    discount_percent: float | None = None
    photo_url: str | None = None
    webapp_url: str = ""
    nft_url: str = ""
    market: str = "Portals"
    # чем подписана price_ton. у Portals это GRAM, у MRKT — TON
    price_unit: str = "GRAM"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _ActiveSample:
    candidates: list[Lot]
    complete: bool
    truncated: bool


@dataclass(slots=True)
class _BackdropSnapshot:
    refresh_at: float
    prices: dict[str, tuple[float, float]]
    pending: tuple[str, ...]

    def fresh_prices(self, now: float) -> dict[str, float]:
        return {key: price for key, (price, expires) in self.prices.items() if now < expires}


@dataclass(frozen=True, slots=True)
class _ComparableSnapshot:
    refresh_at: float
    expires_at: float
    candidates: tuple[Lot, ...]


class PortalsParser:
    """ходит в portal-market.com и отдаёт только новые лоты."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.session: AsyncSession | None = None
        self.mode, self.token = _split_token(config.AUTH_TOKEN)
        self.enabled = True
        self.last_ping_ms: float | None = None
        self.last_ok_at: float | None = None
        self.last_lot_title = "ещё не было"
        self.last_error = ""
        self.checks = 0
        self.found = 0
        self.skipped_on_start = False
        self.latest: list[Lot] = []
        self._pause_until = 0.0
        self._auth_notice_at = 0.0
        self._feed_inflight = False
        self._last_feed_finished: float | None = None
        self._comparable_inflight = False
        self._next_comparable = 0.0
        self._comparable_cache: OrderedDict[tuple[str, ...], _ComparableSnapshot] = OrderedDict()
        self._backdrop_cache: OrderedDict[tuple[str, ...], _BackdropSnapshot] = OrderedDict()

    async def start(self) -> None:
        # chrome-отпечаток: у Portals тоже стоит защита от голых запросов
        self.session = AsyncSession(
            impersonate="chrome131", timeout=20, allow_redirects=False, trust_env=False
        )
        print("Мониторинг Portals запущен", flush=True)
        logger.info("Мониторинг Portals запущен, режим {}", self.mode)
        if not self.token:
            self._auth_fail()
            return
        await self._check_token()

    async def ready(self) -> bool:
        return time.time() >= self._pause_until

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    def headers(self) -> dict[str, str]:
        if self.mode == "web":
            auth = self.token if self.token.lower().startswith("tma ") else f"tma {self.token}"
        else:
            key = self.token
            if key.lower().startswith("partners "):
                key = key[9:].strip()
            auth = f"partners {key}"
        return {
            "accept": "application/json, text/plain, */*",
            "authorization": auth,
            "origin": "https://portal-market.com",
            "referer": "https://portal-market.com/",
        }

    def search_url(self) -> str:
        """свежие выставленные лоты. фильтры из .env дописываются сюда."""
        prefix = config.WEB_PREFIX if self.mode == "web" else config.PARTNERS_PREFIX
        params: list[tuple[str, str]] = [
            ("offset", "0"),
            ("limit", str(config.FETCH_COUNT)),
            ("status", "listed"),
            # новые сверху, как ordering=None у MRKT
            ("sort_by", "listed_at desc"),
        ]
        if config.MIN_PRICE_TON > 0:
            params.append(("min_price", _price_str(config.MIN_PRICE_TON)))
        if config.MAX_PRICE_TON > 0:
            params.append(("max_price", _price_str(config.MAX_PRICE_TON)))
        # uuid коллекций уходят в collection_ids, обычные имена — в name_filter по одному
        uuids = [name for name in config.COLLECTIONS if _looks_uuid(name)]
        names = [name for name in config.COLLECTIONS if not _looks_uuid(name)]
        if uuids:
            params.append(("collection_ids", ",".join(uuids)))
        if len(names) == 1:
            params.append(("name_filter", names[0]))
        elif names:
            # несколько имён API одним полем не принимает — режем уже у себя
            pass
        if config.MODELS:
            params.append(("filter_by_models", ",".join(config.MODELS)))
        if config.BACKDROPS:
            params.append(("filter_by_backdrops", ",".join(config.BACKDROPS)))
        if config.SYMBOLS:
            params.append(("filter_by_symbols", ",".join(config.SYMBOLS)))
        return f"{config.PORTALS_API}{prefix}/nfts/search?{urlencode(params)}"

    def _auth_fail(self) -> None:
        now = time.time()
        self._pause_until = now + 30
        if now - self._auth_notice_at < 60:
            return
        self._auth_notice_at = now
        self.last_error = AUTH_FAIL
        print(AUTH_FAIL, flush=True)
        logger.warning(AUTH_FAIL)

    def _parse_gifts(self, text: str) -> list[dict[str, Any]]:
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            logger.warning("Portals вернул не json")
            return []
        return _gift_rows(data) or []

    def _request_kwargs(self) -> dict[str, Any]:
        return {
            "headers": self.headers(),
            "impersonate": "chrome131",
        }

    async def _check_token(self) -> None:
        """короткая проверка ключа, чтобы сразу увидеть 401, а не ждать первый алерт."""
        assert self.session is not None
        prefix = config.WEB_PREFIX if self.mode == "web" else config.PARTNERS_PREFIX
        url = f"{config.PORTALS_API}{prefix}/users/wallets/"
        try:
            resp = await self.session.get(url, **self._request_kwargs())
        except Exception as exc:
            logger.warning("[PORTALS] не удалось проверить токен ({})", type(exc).__name__)
            return
        if resp.status_code == 200:
            print(f"[PORTALS] токен принят ({self.mode}), опрашиваю живые лоты", flush=True)
            logger.info("токен принят")
            return
        logger.warning("[PORTALS] проверка токена: HTTP {}", resp.status_code)
        if resp.status_code in (401, 403):
            self._auth_fail()

    async def _fetch_gifts(self) -> list[dict[str, Any]]:
        assert self.session is not None
        if not self.token:
            self._auth_fail()
            return []

        url = self.search_url()
        self._feed_inflight = True
        try:
            started = time.perf_counter()
            resp = await self.session.get(url, **self._request_kwargs())
            ping = (time.perf_counter() - started) * 1000
            text = resp.text or ""
        except Exception as exc:
            self.last_error = type(exc).__name__
            logger.warning("[PORTALS] ошибка запроса ({})", self.last_error)
            return []
        finally:
            self._last_feed_finished = time.monotonic()
            self._feed_inflight = False

        status = resp.status_code
        if status in (401, 403):
            logger.warning("[PORTALS] поиск: HTTP {}", status)
            self._auth_fail()
            return []
        if status == 429:
            wait = retry_after_seconds(
                resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset")
            )
            self._pause_until = time.time() + wait
            logger.warning("[PORTALS] лимит HTTP 429, пауза {} сек", wait)
            return []
        if not 200 <= status < 300:
            self.last_error = f"HTTP {status}"
            logger.warning("[PORTALS] поиск: {}", self.last_error)
            self._pause_until = time.time() + 15
            return []

        items = self._parse_gifts(text)
        self.last_ping_ms = ping
        self.last_ok_at = time.time()
        self.last_error = ""
        if self.checks <= 1:
            msg = f"[PORTALS] Запрос успешен: получено {len(items)} реальных лотов"
            print(msg, flush=True)
            logger.info(msg)
        return items

    async def comparable_listings(self, lot: Lot) -> list[Lot] | None:
        """Returns a recent sample of active listings with the same model and backdrop."""
        target = self._active_target(lot)
        if target is None or not target[3]:
            return None
        key = self._active_key(target)
        cached = self._comparable_cache.get(key)
        if cached:
            self._comparable_cache.move_to_end(key)
            if time.monotonic() < cached.refresh_at:
                return list(cached.candidates)
        sample = await self._active_listings(target, (target[3],), limit=_COMPARABLE_LIMIT)
        if sample is None:
            if cached and time.monotonic() < cached.expires_at:
                return list(cached.candidates)
            return None
        candidates = sample.candidates
        self._remember_comparables(key, candidates)
        return candidates

    async def backdrop_floors(self, lot: Lot) -> dict[str, float] | None:
        """Returns GRAM floors found for this model on Onyx Black, Black and its current backdrop."""
        target = self._active_target(lot)
        if target is None:
            return None
        key = self._active_key(target)
        cached = self._backdrop_cache.get(key)
        now = time.monotonic()
        if cached:
            self._backdrop_cache.move_to_end(key)
            if now < cached.refresh_at:
                if cached.pending and now >= self._next_comparable:
                    await self._recover_backdrop(target, key, cached)
                return cached.fresh_prices(time.monotonic())

        current = key[3]
        backdrops = tuple(_DARK_FILTERS.values())
        if current and current not in {"onyx black", "black"}:
            backdrops += (target[3],)
        sample = await self._active_listings(target, backdrops, limit=_BACKDROP_LIMIT)
        if sample is None:
            return (cached.fresh_prices(time.monotonic()) or None) if cached else None
        prices = self._backdrop_prices(sample.candidates, current)
        expires = time.monotonic() + _BACKDROP_TTL
        observed = cached.prices.copy() if cached and sample.truncated else {}
        observed.update({color: (price, expires) for color, price in prices.items()})
        pending = tuple(color for color in _DARK_FILTERS if color not in prices) if sample.truncated else ()
        cache = _BackdropSnapshot(expires, observed, pending)
        self._backdrop_cache[key] = cache
        self._backdrop_cache.move_to_end(key)
        if len(self._backdrop_cache) > _COMPARABLE_CACHE_SIZE:
            self._backdrop_cache.popitem(last=False)
        self._seed_backdrop_comparables(key, sample)
        return cache.fresh_prices(time.monotonic())

    async def _recover_backdrop(
        self, target: tuple[str, str, str, str], key: tuple[str, str, str, str], cached: _BackdropSnapshot,
    ) -> None:
        color, *remaining = cached.pending
        backdrop = _DARK_FILTERS[color]
        last_cooldown = self._next_comparable
        sample = await self._active_listings(target, (backdrop,), limit=_COMPARABLE_LIMIT)
        if sample is None:
            if self._next_comparable > last_cooldown:
                cached.pending = (*remaining, color)
            return

        prices = self._backdrop_prices(sample.candidates, key[3])
        expires = time.monotonic() + _BACKDROP_TTL
        is_current = _comparison_label(backdrop) == key[3]
        if color not in prices and sample.truncated:
            remaining.append(color)
        else:
            for label in (color, "Current") if is_current else (color,):
                if label in prices:
                    cached.prices[label] = prices[label], expires
                else:
                    cached.prices.pop(label, None)
        cached.pending = tuple(remaining)
        if is_current:
            self._seed_backdrop_comparables(key, sample)

    @staticmethod
    def _backdrop_prices(candidates: list[Lot], current: str) -> dict[str, float]:
        prices: dict[str, float] = {}
        for candidate in candidates:
            backdrop = _comparison_label(candidate.backdrop)
            amount = candidate.price_ton
            if amount is None:
                continue
            dark = _DARK_BACKDROPS.get(backdrop)
            if dark:
                prices.setdefault(dark, amount)
            if backdrop == current:
                prices.setdefault("Current", amount)
        return prices

    def _seed_backdrop_comparables(self, key: tuple[str, str, str, str], sample: _ActiveSample) -> None:
        current = key[3]
        if not current:
            return
        candidates = [lot for lot in sample.candidates if _comparison_label(lot.backdrop) == current]
        if not candidates and not sample.complete:
            return
        lifetime = _COMPARABLE_CACHE_TTL
        if not sample.complete and len(candidates) < _COMPARABLE_LIMIT:
            # Use valid partial rows through the cooldown, then allow an exact search.
            lifetime = min(lifetime, max(0.0, self._next_comparable - time.monotonic()))
        self._remember_comparables(key, candidates[:_COMPARABLE_LIMIT], lifetime=lifetime)

    def _remember_comparables(
        self, key: tuple[str, ...], candidates: list[Lot], *, lifetime: float = _COMPARABLE_CACHE_TTL,
    ) -> None:
        now = time.monotonic()
        self._comparable_cache[key] = _ComparableSnapshot(now + lifetime, now + _COMPARABLE_CACHE_TTL, tuple(candidates))
        self._comparable_cache.move_to_end(key)
        if len(self._comparable_cache) > _COMPARABLE_CACHE_SIZE:
            self._comparable_cache.popitem(last=False)

    def _active_target(self, lot: Lot) -> tuple[str, str, str, str] | None:
        if not self.enabled or not self.token or self.session is None:
            return None
        if time.time() < self._pause_until:
            return None

        collection_id = _collection_uuid(lot.raw) if lot.market == "Portals" else ""
        collection = (lot.collection or lot.title).strip()
        model = lot.model.strip()
        backdrop = lot.backdrop.strip()
        if not model or not (collection_id or collection):
            return None
        if any(len(label) > 160 for label in (collection, model, backdrop)):
            return None

        # parse_lot substitutes the title for a missing model in the regular feed.
        if lot.market == "Portals" and lot.raw and lot.model == lot.title and not _attribute(lot.raw, "model")[0]:
            return None
        return collection_id, collection, model, backdrop

    @staticmethod
    def _active_key(target: tuple[str, str, str, str]) -> tuple[str, str, str, str]:
        collection_id, collection, model, backdrop = target
        return collection_id, _comparison_label(collection), _comparison_label(model), _comparison_label(backdrop)

    async def _active_listings(
        self, target: tuple[str, str, str, str], backdrops: tuple[str, ...], *, limit: int,
    ) -> _ActiveSample | None:
        now = time.monotonic()
        if self._feed_inflight or self._comparable_inflight or now < self._next_comparable:
            return None

        feed_finished = self._last_feed_finished
        delay = max(0.0, feed_finished + _ACCOUNT_INTERVAL - now) if feed_finished is not None else 0.0
        # Leave space for the next regular feed request under the free account limit.
        if feed_finished is not None and now + delay + _ACCOUNT_INTERVAL > feed_finished + config.CHECK_INTERVAL:
            return None

        self._comparable_inflight = True
        try:
            if delay:
                await asyncio.sleep(delay)
            if not self.enabled or self._feed_inflight or self._last_feed_finished != feed_finished:
                return None
            if time.time() < self._pause_until:
                return None
            self._next_comparable = time.monotonic() + _COMPARABLE_COOLDOWN
            collection_id, collection, model, _ = target
            sample = await self._fetch_comparables(collection_id, collection, model, backdrops, limit=limit)
        finally:
            self._comparable_inflight = False
        if sample is None:
            return None
        rows, total_count = sample
        complete = total_count is not None and total_count <= min(len(rows), limit)
        truncated = not complete and (total_count is not None or len(rows) >= limit)
        backdrop_keys = {_comparison_label(value) for value in backdrops}
        candidates = self._match_active(rows[:limit], self._active_key(target), backdrop_keys)
        return _ActiveSample(candidates, complete, truncated)

    def _match_active(
        self, rows: list[dict[str, Any]], key: tuple[str, str, str, str], backdrop_keys: set[str],
    ) -> list[Lot]:
        collection_id, collection_key, model_key, _ = key
        candidates = []
        seen = set()
        for entry in rows:
            candidate_id = _collection_uuid(entry)
            if collection_id and candidate_id and candidate_id != collection_id:
                continue
            if entry.get("status", "listed") != "listed":
                continue
            if _comparison_label(_attribute(entry, "model")[0]) != model_key:
                continue
            if _comparison_label(_attribute(entry, "backdrop")[0]) not in backdrop_keys:
                continue
            amount = entry.get("price")
            try:
                candidate = self.parse_lot(entry)
                if candidate is None or candidate.id in seen:
                    continue
                # The Partners API publishes decimal GRAM, including large amounts.
                value = _as_float(amount) if self.mode == "partners" else candidate.price_ton
            except (OverflowError, TypeError, ValueError):
                continue
            if (not collection_id or not candidate_id) and _comparison_label(candidate.collection) != collection_key:
                continue
            if isinstance(amount, bool) or value is None or not math.isfinite(value) or value <= 0:
                continue
            candidate.price_ton = value
            candidate.price_unit = "GRAM"
            seen.add(candidate.id)
            candidates.append(candidate)
        candidates.sort(key=lambda item: item.price_ton)
        return candidates

    async def _fetch_comparables(
        self, collection_id: str, collection: str, model: str, backdrops: tuple[str, ...], *, limit: int,
    ) -> tuple[list[dict[str, Any]], int | None] | None:
        if self.session is None:
            return None
        params = {
            "offset": "0", "limit": str(limit), "status": "listed", "sort_by": "price asc",
            "filter_by_models": model, "filter_by_backdrops": ",".join(backdrops),
        }
        if collection_id:
            params["collection_ids" if self.mode == "web" else "collection_id"] = collection_id
        else:
            params["name_filter"] = collection
        prefix = "/api" if self.mode == "web" else "/partners"
        url = f"https://portal-market.com{prefix}/nfts/search?{urlencode(params)}"
        try:
            response = await self.session.get(
                url, **self._request_kwargs(), timeout=_COMPARABLE_TIMEOUT, allow_redirects=False,
            )
            if response.status_code == 429:
                delay = retry_after_seconds(response.headers.get("Retry-After") or response.headers.get("X-RateLimit-Reset"))
                self._next_comparable = max(self._next_comparable, time.monotonic() + delay)
                return None
            if response.status_code != 200 or len(response.content) > 512 * 1024:
                return None
            data = json.loads(response.content)
            rows = _gift_rows(data)
            if rows is None:
                return None
            count = data.get("total_count") if isinstance(data, dict) else None
            return rows, count if type(count) is int and count >= 0 else None
        except Exception as error:
            logger.debug("[PORTALS] аналоги временно недоступны ({})", type(error).__name__)
            return None

    def parse_lot(self, raw: dict[str, Any]) -> Lot | None:
        lot_id = _first(raw, "id", "nft_id", "nftId")
        if lot_id is None:
            return None
        lot_id = str(lot_id)

        title = str(_first(raw, "name", "title", "collection_name") or "без названия")
        collection = str(_first(raw, "collection_name", "collectionName") or title)
        number = clean_number(_first(raw, "external_collection_number", "number"))

        model, model_rarity = _attribute(raw, "model")
        backdrop, backdrop_rarity = _attribute(raw, "backdrop")
        symbol, symbol_rarity = _attribute(raw, "symbol")
        model = model or title

        # цена приходит строкой в GRAM, например "12.5". в поле price_ton кладём число,
        # чтобы личный фильтр «валюта TON/GRAM» из бота сравнивал ту же цифру.
        price = _money(raw, "price", "salePrice", "amount")
        floor = _money(raw, "floor_price", "floorPrice")
        discount = None
        if floor and price and floor > 0:
            discount = (floor - price) / floor * 100

        return Lot(
            id=lot_id,
            category="gifts",
            title=title,
            collection=collection,
            number=number,
            model=model,
            backdrop=backdrop,
            symbol=symbol,
            model_rarity=model_rarity,
            backdrop_rarity=backdrop_rarity,
            symbol_rarity=symbol_rarity,
            price_ton=price,
            price_usdt=_number(raw, "price_usdt", "priceUsdt"),
            price_stars=_number(raw, "stars", "price_stars", "priceStars"),
            floor_ton=floor,
            discount_percent=discount,
            photo_url=_photo_url(raw, collection, number),
            webapp_url=config.item_url(lot_id),
            nft_url=telegram_nft_url(collection=collection or title, number=number),
            market="Portals",
            price_unit=config.PRICE_UNIT or "GRAM",
            raw=raw,
        )

    def _passes_global(self, lot: Lot) -> bool:
        """общие рамки из .env. личные фильтры проверяются позже, в боте."""
        names = [name for name in config.COLLECTIONS if not _looks_uuid(name)]
        if len(names) > 1:
            if not any(_same_name(name, lot.title, lot.collection) for name in names):
                return False
        if config.MIN_PRICE_TON > 0 and (lot.price_ton is None or lot.price_ton < config.MIN_PRICE_TON):
            return False
        if config.MAX_PRICE_TON > 0 and (lot.price_ton is None or lot.price_ton > config.MAX_PRICE_TON):
            return False
        if config.MIN_FLOOR_DISCOUNT_PERCENT > 0:
            if lot.discount_percent is None or lot.discount_percent < config.MIN_FLOOR_DISCOUNT_PERCENT:
                return False
        return True

    async def poll_new(self) -> list[Lot]:
        self.checks += 1
        gifts = await self._fetch_gifts()
        lots: list[Lot] = []
        seen_now: set[str] = set()
        for raw in gifts:
            lot = self.parse_lot(raw)
            if not lot or lot.id in seen_now:
                continue
            if not self._passes_global(lot):
                continue
            seen_now.add(lot.id)
            lots.append(lot)

        if lots:
            self.last_lot_title = lots[0].title
            self.latest = lots[:5]

        # первый круг только запоминаем id, чтобы не заспамить старыми лотами
        if config.SKIP_EXISTING_ON_START and not self.skipped_on_start:
            if not lots:
                return []
            await self.storage.mark_many([lot.id for lot in lots])
            self.skipped_on_start = True
            logger.info("стартовый снимок: {} лотов, алерты со следующего круга", len(lots))
            return []

        fresh: list[Lot] = []
        for lot in lots:
            if not self.storage.is_new(lot.id):
                continue
            await self.storage.mark_seen(lot.id)
            fresh.append(lot)
        if fresh:
            msg = f"[PORTALS] новых лотов: {len(fresh)}"
            print(msg, flush=True)
            logger.info(msg)
        return fresh


def _gift_rows(data: Any) -> list[dict[str, Any]] | None:
    if isinstance(data, dict):
        results, nfts, gifts = (data.get(key) for key in ("results", "nfts", "gifts"))
        data = results or nfts or gifts
        if data is None and (isinstance(results, list) or isinstance(nfts, list)):
            return []
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def _collection_uuid(raw: dict[str, Any]) -> str:
    value = raw.get("collection_id") or raw.get("collectionId")
    if not isinstance(value, str):
        return ""
    try:
        return str(UUID(value))
    except ValueError:
        return ""


def _comparison_label(label: str) -> str:
    return " ".join(label.split()).casefold()


def retry_after_seconds(value: str | None) -> float:
    """Разбирает число секунд или дату HTTP из Retry-After."""
    if not value:
        return 3.0
    try:
        wait = float(value)
    except ValueError:
        try:
            wait = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            return 3.0
    return max(1.0, wait) if math.isfinite(wait) else 3.0


def _split_token(raw: str) -> tuple[str, str]:
    """возвращает (режим, токен). режим: partners или web."""
    token = (raw or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    forced = config.API_MODE
    low = token.lower()
    looks_web = low.startswith("tma ") or "query_id=" in token or "user=" in token and "hash=" in token
    if forced == "web" or (forced == "auto" and looks_web):
        if token and not low.startswith("tma "):
            token = f"tma {token}"
        return "web", token
    if low.startswith("partners "):
        token = token[9:].strip()
    return "partners", token


def _looks_uuid(value: str) -> bool:
    text = value.strip()
    if len(text) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in text):
        return True
    parts = text.split("-")
    return len(parts) == 5 and all(parts)


def _first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def _number(data: dict[str, Any], *keys: str) -> float | None:
    value = _first(data, *keys)
    return _as_float(value)


def _as_float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", ".").strip())
        except ValueError:
            return None
    return None


def _money(data: dict[str, Any], *keys: str) -> float | None:
    """GRAM приходит обычным числом. нано-тонны (как у MRKT) на всякий случай тоже понимаем."""
    value = _as_float(_first(data, *keys))
    if value is None:
        return None
    if value > 1_000_000:
        return value / 1_000_000_000
    return value


def _attribute(raw: dict[str, Any], kind: str) -> tuple[str, float | None]:
    attrs = raw.get("attributes")
    if isinstance(attrs, dict):
        value = attrs.get(kind) or attrs.get(f"{kind}Name") or ""
        rarity = _as_float(attrs.get(f"{kind}Rarity") or attrs.get(f"{kind}_rarity"))
        return str(value or ""), _as_percent(rarity)
    if isinstance(attrs, list):
        for item in attrs:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or item.get("trait_type") or "").lower()
            if item_type != kind:
                continue
            value = str(item.get("value") or item.get("name") or "")
            rarity = _as_float(
                item.get("rarity_per_mille")
                or item.get("rarity")
                or item.get("rarity_percent")
            )
            return value, _as_percent(rarity)
    return "", None


def _as_percent(value: float | None) -> float | None:
    """1.5 — уже проценты. 15 при шкале per-mille тоже проценты, если число маленькое.
    Число больше 100 считаем «на тысячу» и делим на 10, как у MRKT.
    """
    if value is None:
        return None
    if value > 100:
        return value / 10.0
    return value


def _photo_url(raw: dict[str, Any], collection: str, number: str) -> str | None:
    direct = _first(raw, "photo_url", "photo", "image", "preview", "previewUrl")
    if isinstance(direct, str) and direct.startswith("http"):
        return direct
    if collection and number:
        slug = "".join(ch for ch in collection.lower() if ch.isalnum())
        if slug:
            return f"https://nft.fragment.com/gift/{slug}-{number}.medium.jpg"
    return None


def _same_name(needle: str, *fields: str) -> bool:
    want = " ".join(needle.split()).casefold()
    return any(field and " ".join(str(field).split()).casefold() == want for field in fields)


def _price_str(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"
