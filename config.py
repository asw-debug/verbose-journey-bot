"""Настройки облачной сборки Portals и MRKT.

Переменные задаются в панели хостинга:
  AUTH_TOKEN      ключ Portals
  CHECK_INTERVAL  как часто спрашивать рынок (секунды)
  MIN_PRICE_TON   общая нижняя цена, 0 = без лимита
  MAX_PRICE_TON   общая верхняя цена, 0 = без лимита
  COLLECTIONS     имена коллекций через запятую, пусто = все
  MODELS          модели через запятую
  BACKDROPS       фоны через запятую
  SYMBOLS         узоры через запятую

Личные фильтры каждого человека живут в боте (кнопки трекера), не здесь.
"""

from __future__ import annotations

import math
import re
from os import environ
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _env(name: str, default: str = "") -> str:
    return environ.get(name, default).strip()


def _env_int(name: str, default: int = 0) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float = 0.0) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _csv(name: str) -> list[str]:
    raw = _env(name)
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


# обязательные поля для запуска интерфейса бота
BOT_TOKEN = _env("BOT_TOKEN")
ADMIN_IDS = {int(x) for x in _csv("ADMIN_IDS") if re.fullmatch(r"[0-9]+", x)}
ALERT_CHAT_IDS = {int(x) for x in _csv("ALERT_CHAT_ID") if re.fullmatch(r"-?[0-9]+", x)}
ALERT_CHAT_ID = next(iter(ALERT_CHAT_IDS), 0)
# владелец: SUPERADMIN_ID или ADMIN_ID — одно и то же
SUPERADMIN_ID = (
    _env_int("SUPERADMIN_ID")
    or _env_int("ADMIN_ID")
    or next(iter(ADMIN_IDS), 0)
)

# как часто спрашивать маркет.
# бесплатный ключ Portals Partners API — 1 запрос в секунду, поэтому не ставь меньше 1.5
CHECK_INTERVAL = _env_float("CHECK_INTERVAL", 0.0) or _env_float("POLL_INTERVAL", 2.5)
CHECK_INTERVAL = max(1.0, CHECK_INTERVAL)
POLL_INTERVAL = CHECK_INTERVAL

FETCH_COUNT = min(50, max(1, _env_int("FETCH_COUNT", 20)))
SKIP_EXISTING_ON_START = _env_bool("SKIP_EXISTING_ON_START", True)

# ссылка на лот в мини-приложении Portals.
# {id} — uuid без дефисов, {raw} — uuid как пришёл из API.
ITEM_URL_TEMPLATE = _env("ITEM_URL_TEMPLATE") or "https://t.me/portals/market?startapp=gift_{raw}"

# ключ Portals. AUTH_TOKEN оставлен как раньше, чтобы текущий .env не переписывать.
PORTALS_TOKEN = _env("PORTALS_TOKEN") or _env("AUTH_TOKEN") or _env("BEARER_TOKEN")
AUTH_TOKEN = PORTALS_TOKEN
# ключ MRKT, отдельно. это uuid из заголовка authorization у @mrkt.
# пусто — парсер MRKT просто не стартует, Portals работает как раньше.
MRKT_TOKEN = _env("MRKT_TOKEN")
MRKT_ITEM_URL_TEMPLATE = _env("MRKT_ITEM_URL_TEMPLATE") or "https://t.me/mrkt/app?startapp={id}"

# Отдельные ключи источников истории и котировок. Сессионные ключи маркетов здесь не используются.
COINGECKO_DEMO_API_KEY = _env("COINGECKO_DEMO_API_KEY")
PORTALS_HISTORY_API_KEY = _env("PORTALS_HISTORY_API_KEY")
SWIFT_HISTORY_API_KEY = _env("SWIFT_HISTORY_API_KEY")

# partners — официальный ключ (рекомендуется).
# web — заголовок tma из мини-приложения, живёт несколько дней.
# auto — сами поймём по виду токена.
API_MODE = (_env("API_MODE", "auto") or "auto").lower()

# общие фильтры рынка. пустой список = не режем на стороне API.
# личные фильтры в боте работают поверх этого.
COLLECTIONS = _csv("COLLECTIONS")
MODELS = _csv("MODELS")
BACKDROPS = _csv("BACKDROPS")
SYMBOLS = _csv("SYMBOLS")

# цены в GRAM — так Portals отдаёт лоты в Partners API.
# имена MIN_PRICE_TON / MAX_PRICE_TON оставлены как в MRKT, чтобы .env был привычным.
# 0 = лимит выключен.
MIN_PRICE_TON = _env_float("MIN_PRICE_TON", 0.0)
MAX_PRICE_TON = _env_float("MAX_PRICE_TON", 0.0)
MIN_PRICE_STARS = _env_float("MIN_PRICE_STARS", 0.0)
MAX_PRICE_STARS = _env_float("MAX_PRICE_STARS", 0.0)
MIN_FLOOR_DISCOUNT_PERCENT = _env_float("MIN_FLOOR_DISCOUNT_PERCENT", 0.0)

# подпись валюты в алертах и кнопках. Portals считает цену в GRAM.
PRICE_UNIT = _env("PRICE_UNIT", "GRAM") or "GRAM"

DATA_DIR = Path(_env("DATA_DIR") or ROOT / "data")
DB_PATH = Path(_env("DB_PATH") or DATA_DIR / "seen.db")
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH

# официальный Partners API и запасной адрес мини-приложения
PORTALS_API = "https://portal-market.com"
PARTNERS_PREFIX = "/partners"
WEB_PREFIX = "/api"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def item_url(item_id: str) -> str:
    """ссылка, которая открывает лот в Portals."""
    raw = str(item_id)
    compact = raw.replace("-", "")
    return ITEM_URL_TEMPLATE.format(id=compact, raw=raw)


def validate() -> None:
    """Проверяет обязательные поля до запуска и сетевых запросов."""
    missing = []
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if SUPERADMIN_ID <= 0:
        missing.append("SUPERADMIN_ID (положительный Telegram ID)")
    if not (AUTH_TOKEN or MRKT_TOKEN):
        missing.append("AUTH_TOKEN или MRKT_TOKEN")
    if missing:
        raise SystemExit(
            "В переменных окружения не хватает: " + ", ".join(missing)
        )
    if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", BOT_TOKEN):
        raise SystemExit("Проверь формат BOT_TOKEN в панели хостинга.")
