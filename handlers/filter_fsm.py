"""команда /filter: каждый настраивает свои модель, фон и цену."""

from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from storage import Storage

from .keyboards import filter_cancel_keyboard, filter_keyboard, main_menu, tracking_keyboard

router = Router(name="filters")


class FilterFSM(StatesGroup):
    gift = State()
    backdrop = State()
    price = State()


def _filter_text(filt) -> str:
    mode = "все nft" if not filt.filter_model and not filt.filter_backdrop else "свой фильтр"
    return (
        "<b>трекер</b>\n"
        f"режим: <b>{mode}</b>\n"
        f"алерты: <b>{'вкл' if filt.is_active else 'выкл'}</b>\n"
        f"модель: <b>{escape(filt.gift_label())}</b>\n"
        f"фон: <b>{escape(filt.backdrop_label())}</b>\n"
        f"макс. цена: <b>{escape(filt.price_label())}</b>\n\n"
        "выбрать все: любые подарки, ограничение только по цене."
    )


@router.message(Command("filter"))
async def cmd_filter(message: Message, storage: Storage, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(message.from_user.id)
    await message.answer(_filter_text(user), reply_markup=filter_keyboard(user), parse_mode="HTML")


@router.callback_query(F.data == "flt:all")
async def select_all(callback: CallbackQuery, storage: Storage, state: FSMContext) -> None:
    # модель и фон пустые — ловим все nft, режет только цена
    if not callback.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(callback.from_user.id)
    user.gift_name = ""
    user.backdrop = ""
    user.is_active = True
    await storage.save_user(user)
    await callback.answer("следим за всеми nft")
    await _redraw(callback, user)


@router.callback_query(F.data == "flt:any_model")
async def any_model(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.from_user:
        return
    user = await storage.ensure_user(callback.from_user.id)
    user.gift_name = ""
    user.is_active = True
    await storage.save_user(user)
    await callback.answer("любая модель")
    await _redraw(callback, user)


@router.callback_query(F.data == "trk:delete")
async def delete_tracking(callback: CallbackQuery, storage: Storage, state: FSMContext) -> None:
    if not callback.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(callback.from_user.id)
    user.gift_name = ""
    user.backdrop = ""
    user.max_price = 0
    user.is_active = False
    await storage.save_user(user)
    await callback.answer("отслеживание удалено")
    await _redraw(callback, user, tracking=True)


@router.callback_query(F.data == "flt:gift")
async def ask_gift(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(FilterFSM.gift)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "напиши название подарка или модели.\n"
            "примеры: <code>Plush Pepe</code>, <code>Heart</code>, <code>любой</code>",
            reply_markup=filter_cancel_keyboard(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "flt:backdrop")
async def ask_backdrop(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(FilterFSM.backdrop)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "напиши фон.\n"
            "примеры: <code>Black</code>, <code>Onyx Black</code>, <code>любой</code>",
            reply_markup=filter_cancel_keyboard(),
            parse_mode="HTML",
        )


@router.callback_query(F.data == "flt:price")
async def ask_price(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(FilterFSM.price)
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "напиши максимальную цену числом.\n"
            "0 или «любой» значит без лимита. цена Portals в GRAM, кнопка слева.",
            reply_markup=filter_cancel_keyboard(),
        )


@router.callback_query(F.data.startswith("flt:cur:"))
async def set_currency(callback: CallbackQuery, storage: Storage) -> None:
    if not callback.from_user:
        return
    currency = "stars" if (callback.data or "").endswith("stars") else "ton"
    user = await storage.ensure_user(callback.from_user.id)
    user.currency = currency
    await storage.save_user(user)
    await callback.answer("Stars" if currency == "stars" else "TON")
    await _redraw(callback, user)


@router.callback_query(F.data == "flt:reset")
async def reset_filter(callback: CallbackQuery, storage: Storage, state: FSMContext) -> None:
    if not callback.from_user:
        return
    await state.clear()
    user = await storage.ensure_user(callback.from_user.id)
    user.gift_name = ""
    user.backdrop = ""
    user.max_price = 0
    await storage.save_user(user)
    await callback.answer("Фильтры сброшены")
    await _redraw(callback, user)


@router.callback_query(F.data == "flt:done")
async def done_filter(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Сохранено")
    if callback.message:
        await callback.message.answer(
            "фильтры записаны. новые лоты буду слать, только если они подходят.",
            reply_markup=main_menu(),
        )


@router.callback_query(F.data == "flt:cancel")
async def cancel_filter(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Отмена")
    if callback.message:
        await callback.message.answer("ок, ничего не менял.", reply_markup=main_menu())


@router.message(StateFilter(FilterFSM.gift))
async def save_gift(message: Message, storage: Storage, state: FSMContext) -> None:
    user = await storage.ensure_user(message.from_user.id)
    user.gift_name = (message.text or "").strip()
    await storage.save_user(user)
    await state.clear()
    await message.answer(_filter_text(user), reply_markup=filter_keyboard(user), parse_mode="HTML")


@router.message(StateFilter(FilterFSM.backdrop))
async def save_backdrop(message: Message, storage: Storage, state: FSMContext) -> None:
    user = await storage.ensure_user(message.from_user.id)
    user.backdrop = (message.text or "").strip()
    await storage.save_user(user)
    await state.clear()
    await message.answer(_filter_text(user), reply_markup=filter_keyboard(user), parse_mode="HTML")


@router.message(StateFilter(FilterFSM.price))
async def save_price(message: Message, storage: Storage, state: FSMContext) -> None:
    user = await storage.ensure_user(message.from_user.id)
    text = (message.text or "").strip().lower().replace(",", ".")
    if text in {"любой", "any", "без лимита", "-"}:
        user.max_price = 0
    else:
        try:
            user.max_price = max(0.0, float(text))
        except ValueError:
            await message.answer("Нужно число, например 12.5 или 0")
            return
    await storage.save_user(user)
    await state.clear()
    await message.answer(_filter_text(user), reply_markup=filter_keyboard(user), parse_mode="HTML")


async def _redraw(callback: CallbackQuery, filt, tracking: bool = False) -> None:
    if not callback.message:
        return
    markup = tracking_keyboard(filt) if tracking else filter_keyboard(filt)
    try:
        await callback.message.edit_text(
            _filter_text(filt),
            reply_markup=markup,
            parse_mode="HTML",
        )
    except TelegramBadRequest:
        pass
