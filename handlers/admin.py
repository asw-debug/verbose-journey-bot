"""команды владельца и админов: права, статистика, рассылка."""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from loguru import logger

from filters import ROLE_ADMIN, ROLE_USER
from parser import PortalsParser
from storage import Storage

from .access import is_staff, is_superadmin, load_user
from .keyboards import control_keyboard

router = Router(name="admin")

ADMIN_HELP = (
    "<b>админ-панель</b>\n"
    "/addadmin 123456 выдает админку\n"
    "/deladmin 123456 забирает админку\n"
    "/stats показывает сколько людей и активных фильтров\n"
    "/broadcast текст пишет всем зарегистрированным\n\n"
    "кнопка ниже включает/выключает парсер для всех."
)


def _parse_user_id(args: str | None) -> int | None:
    raw = (args or "").strip().split()
    if not raw:
        return None
    try:
        return int(raw[0])
    except ValueError:
        return None


@router.message(Command("admin"))
async def cmd_admin(
    message: Message,
    storage: Storage,
    parser: PortalsParser,
) -> None:
    user = await load_user(storage, message.from_user.id if message.from_user else None)
    if not is_staff(user):
        await message.answer("команда только для админов.")
        return
    await message.answer(ADMIN_HELP, reply_markup=control_keyboard(parser), parse_mode="HTML")


@router.message(Command("addadmin"))
async def cmd_addadmin(
    message: Message,
    command: CommandObject,
    storage: Storage,
) -> None:
    actor = await load_user(storage, message.from_user.id if message.from_user else None)
    if not is_superadmin(actor):
        await message.answer("выдать админку может только владелец.")
        return
    target_id = _parse_user_id(command.args)
    if not target_id:
        await message.answer("напиши так: /addadmin 1251795620")
        return
    target = await storage.get_user(target_id)
    if is_superadmin(target):
        await message.answer("этого человека нельзя перезаписать: он супер-админ.")
        return
    await storage.set_role(target_id, ROLE_ADMIN)
    await message.answer(f"админка выдана: <code>{target_id}</code>", parse_mode="HTML")


@router.message(Command("deladmin"))
async def cmd_deladmin(
    message: Message,
    command: CommandObject,
    storage: Storage,
) -> None:
    actor = await load_user(storage, message.from_user.id if message.from_user else None)
    if not is_superadmin(actor):
        await message.answer("забрать админку может только владелец.")
        return
    target_id = _parse_user_id(command.args)
    if not target_id:
        await message.answer("напиши так: /deladmin 1251795620")
        return
    target = await storage.get_user(target_id)
    if not target:
        await message.answer("такого пользователя в базе нет.")
        return
    if is_superadmin(target):
        await message.answer("супер-админа снять нельзя.")
        return
    await storage.set_role(target_id, ROLE_USER)
    await message.answer(f"админка снята: <code>{target_id}</code>", parse_mode="HTML")


@router.message(Command("stats"))
async def cmd_stats(message: Message, storage: Storage, parser: PortalsParser) -> None:
    actor = await load_user(storage, message.from_user.id if message.from_user else None)
    if not is_superadmin(actor) and not is_staff(actor):
        await message.answer("команда только для админов.")
        return
    data = await storage.stats()
    await message.answer(
        "<b>статистика бота</b>\n"
        f"всего пользователей: {data['total']}\n"
        f"активных (алерты вкл): {data['active']}\n"
        f"с настроенным фильтром: {data['filters']}\n"
        f"админов: {data['admins']}\n"
        f"проверок парсера: {parser.checks}\n"
        f"лотов под чей-то фильтр: {parser.found}",
        parse_mode="HTML",
    )


@router.message(Command("broadcast"))
async def cmd_broadcast(
    message: Message,
    command: CommandObject,
    storage: Storage,
    bot: Bot,
) -> None:
    actor = await load_user(storage, message.from_user.id if message.from_user else None)
    if not is_staff(actor):
        await message.answer("команда только для админов.")
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("напиши так: /broadcast привет, бот обновлён")
        return
    user_ids = await storage.list_user_ids()
    ok = 0
    fail = 0
    for uid in user_ids:
        try:
            await bot.send_message(uid, text)
            ok += 1
        except TelegramForbiddenError:
            fail += 1
            logger.info("рассылка: {} заблокировал бота", uid)
        except TelegramBadRequest:
            fail += 1
        except Exception as exc:
            fail += 1
            logger.warning("рассылка {} не ушла: {}", uid, type(exc).__name__)
    await message.answer(f"рассылка готова. доставлено: {ok}, не дошло: {fail}")
