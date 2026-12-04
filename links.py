"""ссылки из алерта: куда ведёт кнопка покупки и карточка подарка."""

from __future__ import annotations

import re
from html import escape

# уже готовый адрес карточки: IceCream-12345
_READY_SLUG = re.compile(r"^([A-Za-z][A-Za-z0-9]*)-(\d+)$")


def clean_number(value: object) -> str:
    """номер коллекции без хвоста .0 и без решётки."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    text = str(value or "").strip().lstrip("#")
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def telegram_nft_url(name: str = "", collection: str = "", number: object = "") -> str:
    """карточка подарка в Telegram: https://t.me/nft/Имя-номер.

    У MRKT поле name часто уже равно IceCream-12345.
    Если его ещё раз склеить с номером, ссылка ломается.
    """
    ready = _READY_SLUG.match((name or "").strip())
    if ready:
        return f"https://t.me/nft/{ready.group(1)}-{ready.group(2)}"

    num = clean_number(number)
    if not num.isdigit():
        return ""
    base = (collection or name or "").strip()
    ready_base = _READY_SLUG.match(base)
    if ready_base:
        return f"https://t.me/nft/{ready_base.group(1)}-{num}"
    slug = "".join(ch for ch in base if ch.isalnum())
    if not slug:
        return ""
    return f"https://t.me/nft/{slug}-{num}"


def html_href(url: str) -> str:
    """в HTML-сообщении Telegram символ & в ссылке обязан быть &amp;."""
    return escape(url or "", quote=True)
