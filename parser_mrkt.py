"""живой парсер MRKT. тот же запрос, что был в отдельном боте: POST /gifts/saling.

Токен берётся только из MRKT_TOKEN. Ключ Portals сюда не подставляется.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from curl_cffi.requests import AsyncSession
from loguru import logger

import config
from links import clean_number, telegram_nft_url
from parser import retry_after_seconds
from storage import Storage

# у MRKT цена в нано-TON, 1 TON = 1_000_000_000
NANO = 1_000_000_000

SALE_URL = "https://api.tgmrkt.io/api/v1/gifts/saling"
ME_URL = "https://api.tgmrkt.io/api/v1/me"
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
AUTH_FAIL = (
    "[MRKT] MRKT_TOKEN не принят. Проверьте токен в .env и перезапустите бота."
)


@dataclass
class Lot:
    """один лот с живого рынка."""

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
    market: str = "MRKT"
    price_unit: str = "TON"
    raw: dict[str, Any] = field(default_factory=dict)


class MRKTParser:
    """ходит в api.tgmrkt.io и отдаёт только новые лоты."""

    def __init__(self, storage: Storage, *, proxy: str | None = None) -> None:
        self.storage = storage
        self.proxy = proxy
        self.session: AsyncSession | None = None
        token = (config.MRKT_TOKEN or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        self.token = token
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

    async def start(self) -> None:
        if not UUID_RE.fullmatch(self.token):
            self._auth_fail()
            return
        # chrome-отпечаток без подмены ua: иначе cloudflare режет post
        self.session = AsyncSession(
            impersonate="chrome131", timeout=20, allow_redirects=False,
            trust_env=False, verify=True, proxy=self.proxy,
        )
        logger.info("[MRKT] Мониторинг запущен")
        await self._check_token()

    async def ready(self) -> bool:
        return self.session is not None and time.time() >= self._pause_until

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    def headers(self) -> dict[str, str]:
        token = self.token
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return {
            "accept": "application/json, text/plain, */*",
            "authorization": token,
            "content-type": "application/json",
            "origin": "https://cdn.tgmrkt.io",
            "referer": "https://cdn.tgmrkt.io/",
            "cookie": f"access_token={token}",
        }

    def _payload(self) -> dict[str, Any]:
        # как шлёт webapp + поля из рабочих клиентов
        return {
            "count": config.FETCH_COUNT,
            "cursor": "",
            "collectionNames": [],
            "modelNames": [],
            "backdropNames": [],
            "symbolNames": [],
            "minPrice": None,
            "maxPrice": None,
            "number": None,
            "isPremarket": None,
            "isNew": None,
            "luckyBuy": None,
            "luckybuyCashback": None,
            "giftType": None,
            "craftable": None,
            "isCrafted": None,
            "tgCanBeCraftedFrom": None,
            "removeSelfSales": None,
            "isTransferable": None,
            "availableForStaking": None,
            "forGame": None,
            "mintable": None,
            "promotedFirst": False,
            # None = по времени выставления, новые сверху. Price даёт одни и те же дешёвые лоты
            "ordering": "None",
            "lowToHigh": False,
            "query": None,
        }

    def _auth_fail(self) -> None:
        now = time.time()
        self._pause_until = now + 30
        if now - self._auth_notice_at < 60:
            return
        self._auth_notice_at = now
        self.last_error = AUTH_FAIL
        logger.warning(AUTH_FAIL)

    def _parse_gifts(self, text: str) -> list[dict[str, Any]]:
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError:
            logger.warning("маркет вернул не json")
            return []
        gifts: Any = data
        if isinstance(data, dict):
            gifts = data.get("gifts") or data.get("items") or []
        if not isinstance(gifts, list):
            return []
        return [item for item in gifts if isinstance(item, dict)]

    def _request_kwargs(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "headers": self.headers(),
            "impersonate": "chrome131",
        }
        if extra:
            kwargs.update(extra)
        return kwargs

    async def _check_token(self) -> None:
        assert self.session is not None
        try:
            resp = await self.session.get(ME_URL, **self._request_kwargs())
            text = resp.text or ""
        except Exception as exc:
            logger.warning("[MRKT] не удалось проверить токен ({})", type(exc).__name__)
            return
        if "GUEST_CAPTCHA" in text or resp.status_code in (401, 403, 404):
            logger.warning("[MRKT] проверка токена: HTTP {}", resp.status_code)
            self._auth_fail()
            return
        if resp.status_code == 200:
            logger.info("[MRKT] токен принят")
            return
        logger.warning("[MRKT] проверка токена: HTTP {}", resp.status_code)

    async def _fetch_gifts(self) -> list[dict[str, Any]]:
        if not UUID_RE.fullmatch(self.token):
            self._auth_fail()
            return []
        assert self.session is not None

        try:
            started = time.perf_counter()
            resp = await self.session.post(
                SALE_URL, **self._request_kwargs({"json": self._payload()})
            )
            ping = (time.perf_counter() - started) * 1000
            text = resp.text or ""
        except Exception as exc:
            self.last_error = type(exc).__name__
            logger.warning("[MRKT] ошибка запроса ({})", self.last_error)
            return []

        status = resp.status_code
        if status in (401, 403, 404) or "GUEST_CAPTCHA" in text:
            logger.warning("[MRKT] поиск: HTTP {}", status)
            self._auth_fail()
            return []
        if status == 429:
            wait = retry_after_seconds(resp.headers.get("Retry-After"))
            self._pause_until = time.time() + wait
            logger.warning("[MRKT] лимит HTTP 429, пауза {} сек", wait)
            return []
        if not 200 <= status < 300:
            self.last_error = f"HTTP {status}"
            logger.warning("[MRKT] поиск: {}", self.last_error)
            self._pause_until = time.time() + 15
            return []

        items = self._parse_gifts(text)
        self.last_ping_ms = ping
        self.last_ok_at = time.time()
        self.last_error = ""
        if self.checks <= 1:
            msg = f"[MRKT] Запрос успешен: получено {len(items)} реальных лотов"
            print(msg, flush=True)
            logger.info(msg)
        return items

    def parse_lot(self, raw: dict[str, Any]) -> Lot | None:
        attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
        lot_id = _first(raw, "item_id", "itemId", "id", "giftId", "giftIdString")
        if lot_id is None:
            return None
        lot_id = str(lot_id)

        raw_name = str(_first(raw, "name") or "")
        collection = str(_first(raw, "collectionName", "collectionTitle", "collection") or "")
        number = clean_number(_first(raw, "number", "giftNumber") or _first(attrs, "number"))
        model = str(_first(raw, "modelName", "modelTitle", "model") or _first(attrs, "model") or "")
        title = collection or model or raw_name or "без названия"
        model = model or title
        backdrop = str(
            _first(raw, "backdropName", "backdrop")
            or _first(attrs, "backdrop", "backdropName", "background")
            or ""
        )
        symbol = str(_first(raw, "symbolName", "symbol") or _first(attrs, "symbol") or "")

        price_nano = _number(raw, "salePrice", "price", "amount", "priceNanoTONs")
        price_ton = None
        if price_nano is not None:
            price_ton = price_nano / NANO if price_nano > 1000 else float(price_nano)

        floor = _number(raw, "floorPriceNanoTONsByCollection", "floorPriceNanoTons", "floorPrice")
        floor_ton = floor / NANO if floor and floor > 1000 else None
        discount = None
        if floor_ton and price_ton and floor_ton > 0:
            discount = (floor_ton - price_ton) / floor_ton * 100

        return Lot(
            id=lot_id,
            category="gifts",
            title=title,
            collection=collection,
            number=number,
            model=model,
            backdrop=backdrop,
            symbol=symbol,
            model_rarity=_rarity_percent(raw, "modelRarityPerMille", "modelRarity"),
            backdrop_rarity=_rarity_percent(raw, "backdropRarityPerMille", "backdropRarity"),
            symbol_rarity=_rarity_percent(raw, "symbolRarityPerMille", "symbolRarity"),
            price_ton=price_ton,
            price_usdt=_number(raw, "priceUsdt", "priceUSDT", "usdPrice"),
            price_stars=_number(raw, "stars", "starsPrice", "priceStars", "salePriceStars"),
            floor_ton=floor_ton,
            discount_percent=discount,
            photo_url=_photo_url(raw, collection or title, number),
            webapp_url=_mrkt_url(lot_id),
            nft_url=telegram_nft_url(name=raw_name, collection=collection or title, number=number),
            market="MRKT",
            price_unit="TON",
            raw=raw,
        )

    async def poll_new(self) -> list[Lot]:
        self.checks += 1
        gifts = await self._fetch_gifts()
        lots: list[Lot] = []
        seen_now: set[str] = set()
        for raw in gifts:
            lot = self.parse_lot(raw)
            if not lot or lot.id in seen_now:
                continue
            seen_now.add(lot.id)
            lots.append(lot)

        if lots:
            self.last_lot_title = lots[0].title
            self.latest = lots[:5]

        # первый круг только запоминаем id, чтобы не заспамить старыми лотами
        if not self.skipped_on_start:
            if not lots:
                return []
            await self.storage.mark_many([_seen_key(lot.id) for lot in lots])
            self.skipped_on_start = True
            logger.info("стартовый снимок: {} лотов, алерты со следующего круга", len(lots))
            return []

        fresh: list[Lot] = []
        for lot in lots:
            if not self.storage.is_new(_seen_key(lot.id)):
                continue
            await self.storage.mark_seen(_seen_key(lot.id))
            fresh.append(lot)
        if fresh:
            msg = f"[MRKT] новых лотов: {len(fresh)}"
            print(msg, flush=True)
            logger.info(msg)
        return fresh


def _seen_key(lot_id: str) -> str:
    """в общей базе id MRKT и Portals не должны сталкиваться."""
    return f"mrkt:{lot_id}"


def _mrkt_url(item_id: str) -> str:
    raw = str(item_id)
    compact = raw.replace("-", "")
    return config.MRKT_ITEM_URL_TEMPLATE.format(id=compact, raw=raw)


def _first(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def _number(data: dict[str, Any], *keys: str) -> float | None:
    value = _first(data, *keys)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(",", "."))
        except ValueError:
            return None
    return None


def _rarity_percent(data: dict[str, Any], mille_key: str, alt_key: str) -> float | None:
    mille = _number(data, mille_key)
    if mille is not None:
        return mille / 10.0
    return _number(data, alt_key)


def _photo_url(raw: dict[str, Any], collection: str, number: str) -> str | None:
    direct = _first(raw, "photo", "image", "preview", "previewUrl", "photoUrl", "imageUrl", "thumbnail")
    if isinstance(direct, str) and direct.startswith("http"):
        return direct
    key = _first(raw, "modelStickerThumbnailKey", "modelStickerKey")
    if isinstance(key, str) and key.startswith("http"):
        return key
    if collection and number:
        slug = "".join(ch for ch in collection.lower() if ch.isalnum())
        if slug:
            return f"https://nft.fragment.com/gift/{slug}-{number}.medium.jpg"
    return None
