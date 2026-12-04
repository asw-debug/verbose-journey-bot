"""текст и отправка алерта по новому лоту."""

from __future__ import annotations

from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton
from loguru import logger

import config
from links import html_href
from parser import Lot


def format_lot(lot: Lot, notes: list[str] | None = None) -> str:
    title = _esc(lot.title)
    # заголовок сразу кликабельный — ведёт на конкретный лот в webapp
    market = getattr(lot, "market", "Portals")
    unit = getattr(lot, "price_unit", None) or config.PRICE_UNIT
    unit = _esc(unit)
    item_url = html_href(lot.webapp_url)
    lines = [f"<b>{_esc(market)}</b>", f'<b><a href="{item_url}">{title}</a></b>']
    if lot.collection and lot.collection.lower() != lot.title.lower():
        lines.append(f"коллекция: {_esc(lot.collection)}")
    if lot.number:
        lines.append(f"номер: #{_esc(lot.number)}")
    if lot.model:
        extra = f" ({lot.model_rarity:.1f}%)" if lot.model_rarity is not None else ""
        lines.append(f"модель: {_esc(lot.model)}{extra}")
    if lot.backdrop:
        extra = f" ({lot.backdrop_rarity:.1f}%)" if lot.backdrop_rarity is not None else ""
        lines.append(f"фон: {_esc(lot.backdrop)}{extra}")
    if lot.symbol:
        extra = f" ({lot.symbol_rarity:.1f}%)" if lot.symbol_rarity is not None else ""
        lines.append(f"узор: {_esc(lot.symbol)}{extra}")

    prices = []
    if lot.price_ton is not None:
        # число то же, подпись берём из .env. у Portals это GRAM
        price = f"{lot.price_ton:.4f}".rstrip("0").rstrip(".")
        prices.append(f"{price} {unit}")
    if lot.price_usdt is not None:
        prices.append(f"{lot.price_usdt:.2f} USDT")
    if lot.price_stars is not None:
        prices.append(f"{lot.price_stars:.0f} ⭐")
    if prices:
        lines.append(f"цена: <b>{' / '.join(prices)}</b>")
    if lot.floor_ton is not None:
        floor = f"{lot.floor_ton:.4f}".rstrip("0").rstrip(".")
        floor_line = f"флор коллекции: {floor} {unit}"
        if lot.discount_percent is not None:
            sign = "+" if lot.discount_percent < 0 else "−"
            floor_line += f" ({sign}{abs(lot.discount_percent):.1f}% к флору)"
        lines.append(floor_line)
    if notes:
        lines.extend(_esc(note) for note in notes)
    lines.append(f'<a href="{item_url}">открыть лот на {_esc(market)}</a>')
    nft_url = getattr(lot, "nft_url", "")
    if nft_url:
        lines.append(f'<a href="{html_href(nft_url)}">карточка подарка в Telegram</a>')
    return "\n".join(lines)


async def send_lot(
    bot: Bot, chat_id: int, lot: Lot, private_chat: bool, *,
    notes: list[str] | None = None, history_callback: str | None = None,
) -> bool:
    """true если ушло. false если человек заблокировал бота или чат недоступен."""
    from handlers.keyboards import lot_keyboard

    text = format_lot(lot, notes)
    kb = lot_keyboard(lot, private_chat=private_chat)
    if private_chat and history_callback:
        kb.inline_keyboard.append([InlineKeyboardButton(text="Цена и история", callback_data=history_callback)])
    try:
        if lot.photo_url and len(text.encode("utf-16-le")) // 2 <= 1024:
            try:
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=lot.photo_url,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return True
            except (TelegramForbiddenError, TelegramRetryAfter):
                raise
            except TelegramBadRequest:
                logger.debug("картинка не открылась, шлём текст")
            except Exception as exc:
                logger.debug("фото лота не ушло: {}", type(exc).__name__)
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return True
    except TelegramForbiddenError:
        logger.info("пользователь {} заблокировал бота, алерт пропускаем", chat_id)
        return False


def _esc(value: str) -> str:
    return escape(value, quote=False)
