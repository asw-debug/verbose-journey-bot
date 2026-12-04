"""кнопки главного меню внизу чата."""

from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from parser import PortalsParser
from storage import Storage

from .keyboards import (
    BTN_ADD,
    BTN_ALERTS,
    BTN_CATALOG,
    BTN_HELP,
    BTN_SEARCH,
    BTN_TRACK,
    filter_keyboard,
    main_menu,
    tracking_keyboard,
)

router = Router(name="menu")

HELP_TEXT = (
    "<b>как работает бот</b>\n\n"
    "бот смотрит Portals и MRKT и присылает только новые лоты под твой фильтр.\n"
    "одна максимальная цена: для Portals это GRAM, для MRKT это TON.\n\n"
    "<b>меню</b>\n"
    "поиск и каталог показывают последние лоты и кнопку покупки\n"
    "добавить в трекер: модель, фон и макс. цена\n"
    "выбрать все: любые nft, режет только цена\n"
    "мои отслеживания: что сейчас включено, сброс или удаление\n"
    "кнопка «Алерты» внизу выключает сообщения только тебе\n\n"
    "<b>команды</b>\n"
    "/start открывает меню\n"
    "/filter открывает трекер\n"
    "/status показывает твои настройки\n"
    "/admin /stats /addadmin /deladmin для владельца"
)


def _filter_text(filt) -> str:
    mode = "все nft" if not filt.filter_model and not filt.filter_backdrop else "свой фильтр"
    return (
        "<b>трекер</b>\n"
        f"режим: <b>{mode}</b>\n"
        f"алерты: <b>{'вкл' if filt.is_active else 'выкл'}</b>\n"
        f"модель: <b>{escape(filt.gift_label())}</b>\n"
        f"фон: <b>{escape(filt.backdrop_label())}</b>\n"
        f"макс. цена: <b>{escape(filt.price_label())}</b>\n\n"
        "выбрать все: любые подарки, ограничение только по цене.\n"
        "или задай модель / фон вручную."
    )


@router.message(F.text == BTN_ADD)
async def menu_add(message: Message, storage: Storage, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(message.from_user.id)
    await message.answer(
        _filter_text(user),
        reply_markup=filter_keyboard(user),
        parse_mode="HTML",
    )


@router.message(F.text == BTN_TRACK)
async def menu_track(message: Message, storage: Storage, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(message.from_user.id)
    await message.answer(
        "<b>мои отслеживания</b>\n"
        f"алерты: <b>{'вкл' if user.is_active else 'выкл'}</b>\n"
        f"модель: <b>{escape(user.gift_label())}</b>\n"
        f"фон: <b>{escape(user.backdrop_label())}</b>\n"
        f"макс. цена: <b>{escape(user.price_label())}</b>",
        reply_markup=tracking_keyboard(user),
        parse_mode="HTML",
    )


@router.message(F.text.in_({BTN_SEARCH, BTN_CATALOG}))
async def menu_catalog(message: Message, parser: PortalsParser, state: FSMContext) -> None:
    await state.clear()
    lots = parser.latest[:5]
    if not lots:
        await message.answer(
            "каталог ещё пуст. подожди несколько секунд.",
            reply_markup=main_menu(),
        )
        return
    await message.answer(f"актуальные лоты ({len(lots)}):", reply_markup=main_menu())
    # импорт внутри функции, чтобы не крутить alerts ↔ handlers
    from alerts import send_lot

    for lot in lots:
        await send_lot(message.bot, message.chat.id, lot, private_chat=True)


@router.message(F.text == BTN_ALERTS)
async def menu_alerts(message: Message, storage: Storage, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(message.from_user.id)
    user.is_active = not user.is_active
    await storage.save_user(user)
    state_text = "включены" if user.is_active else "выключены"
    await message.answer(
        f"алерты {state_text}.",
        reply_markup=main_menu(),
    )


@router.message(F.text == BTN_HELP)
async def menu_help(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(HELP_TEXT, reply_markup=main_menu(), parse_mode="HTML")
