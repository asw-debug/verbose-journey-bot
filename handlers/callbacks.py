"""кнопки обычного пользователя: свои алерты. парсер трогают только админы."""

from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from parser import PortalsParser
from storage import Storage

from .access import is_staff, load_user
from .keyboards import control_keyboard, filter_keyboard, tracking_keyboard

router = Router(name="callbacks")


def _filter_text(filt) -> str:
    return (
        "<b>Твои фильтры подарков</b>\n"
        f"Подарок / модель: <b>{escape(filt.gift_label())}</b>\n"
        f"Фон: <b>{escape(filt.backdrop_label())}</b>\n"
        f"Макс. цена: <b>{escape(filt.price_label())}</b>\n\n"
        "выбрать все: любые nft, режет только цена."
    )


@router.callback_query(F.data == "usr:alerts")
async def toggle_alerts(callback: CallbackQuery, storage: Storage) -> None:
    user = await load_user(storage, callback.from_user.id if callback.from_user else None)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    user.is_active = not user.is_active
    await storage.save_user(user)
    text = "Алерты включены" if user.is_active else "Алерты выключены"
    await callback.answer(text)
    if not isinstance(callback.message, Message):
        return
    body = callback.message.text or ""
    if body.startswith("мои отслеживания"):
        new_text = (
            "<b>мои отслеживания</b>\n"
            f"алерты: <b>{'вкл' if user.is_active else 'выкл'}</b>\n"
            f"модель: <b>{escape(user.gift_label())}</b>\n"
            f"фон: <b>{escape(user.backdrop_label())}</b>\n"
            f"макс. цена: <b>{escape(user.price_label())}</b>"
        )
        markup = tracking_keyboard(user)
    else:
        new_text = (
            "<b>трекер</b>\n"
            f"режим: <b>{'все nft' if not user.filter_model and not user.filter_backdrop else 'свой фильтр'}</b>\n"
            f"алерты: <b>{'вкл' if user.is_active else 'выкл'}</b>\n"
            f"модель: <b>{escape(user.gift_label())}</b>\n"
            f"фон: <b>{escape(user.backdrop_label())}</b>\n"
            f"макс. цена: <b>{escape(user.price_label())}</b>\n\n"
            "выбрать все: любые подарки, ограничение только по цене.\n"
            "или задай модель и фон вручную."
        )
        markup = filter_keyboard(user)
    try:
        await callback.message.edit_text(new_text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest:
        await _edit_markup(callback, markup)


@router.callback_query(F.data == "usr:filter")
async def open_filters(callback: CallbackQuery, storage: Storage) -> None:
    user = await load_user(storage, callback.from_user.id if callback.from_user else None)
    if not user:
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            _filter_text(user),
            reply_markup=filter_keyboard(user),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "adm:parser")
async def toggle_parser(
    callback: CallbackQuery,
    parser: PortalsParser,
    storage: Storage,
) -> None:
    user = await load_user(storage, callback.from_user.id if callback.from_user else None)
    if not is_staff(user):
        await callback.answer("Только для админов", show_alert=True)
        return
    parser.enabled = not parser.enabled
    await storage.set_setting("enabled", "1" if parser.enabled else "0")
    await callback.answer("Парсер включён" if parser.enabled else "Парсер выключен")
    await _edit_markup(callback, control_keyboard(parser))


async def _edit_markup(callback: CallbackQuery, markup) -> None:
    if not isinstance(callback.message, Message):
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=markup)
    except TelegramBadRequest:
        pass
