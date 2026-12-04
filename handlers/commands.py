"""команды обычного пользователя: /start, /status, /filter открывается отдельно."""

from html import escape

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from parser import PortalsParser
from storage import Storage

from .access import is_staff
from .keyboards import main_menu

router = Router(name="commands")


@router.message(CommandStart())
async def start(message: Message, parser: PortalsParser, storage: Storage) -> None:
    if not message.from_user:
        return
    user = await storage.ensure_user(message.from_user.id)
    extra = ""
    if is_staff(user):
        extra = "\nадмин-команды: /admin, /stats, /broadcast, /addadmin, /deladmin"
    await message.answer(
        f"привет. это общий парсер лотов Portals и MRKT.\n"
        f"парсер сейчас: <b>{'вкл' if parser.enabled else 'выкл'}</b>\n"
        f"твои алерты: <b>{'вкл' if user.is_active else 'выкл'}</b>\n\n"
        "меню внизу: трекер, каталог и инструкция.\n"
        "добавить в трекер: модель, фон, цена.\n"
        "выбрать все: любые nft, режет только цена.\n"
        "кнопка «Алерты» выключает сообщения только тебе."
        f"{extra}",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@router.message(Command("info"))
async def info(message: Message) -> None:
    await message.answer(
        'Бот разработан командой <a href="https://t.me/nx_studio">@nx_studio</a>',
        parse_mode="HTML",
    )


@router.message(Command("status"))
async def status(message: Message, parser: PortalsParser, storage: Storage) -> None:
    if not message.from_user:
        return
    user = await storage.ensure_user(message.from_user.id)
    ping = f"{parser.last_ping_ms:.0f} мс" if parser.last_ping_ms is not None else "нет данных"
    await message.answer(
        "<b>Твои настройки</b>\n"
        f"Алерты: {'вкл' if user.is_active else 'выкл'}\n"
        f"Модель: {escape(user.gift_label())}\n"
        f"Фон: {escape(user.backdrop_label())}\n"
        f"Макс. цена: {escape(user.price_label())}\n"
        f"Роль: {escape(user.role)}\n\n"
        f"Парсер: {'вкл' if parser.enabled else 'выкл'}, пинг {ping}",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
