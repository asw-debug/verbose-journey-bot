from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

import config
from filters import UserRecord
from parser import Lot, PortalsParser

BTN_SEARCH = "🔍 Поиск по рынку"
BTN_ADD = "➕ Добавить в трекер"
BTN_TRACK = "📋 Мои отслеживания"
BTN_CATALOG = "🔥 Каталог подарков"
BTN_HELP = "ℹ️ Инструкция и команды"
BTN_ALERTS = "🔕 Алерты"


def main_menu() -> ReplyKeyboardMarkup:
    """постоянное меню внизу чата."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_SEARCH), KeyboardButton(text=BTN_ADD)],
            [KeyboardButton(text=BTN_TRACK), KeyboardButton(text=BTN_CATALOG)],
            [KeyboardButton(text=BTN_ALERTS), KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="выбери пункт меню",
    )


def user_keyboard(user: UserRecord) -> InlineKeyboardMarkup:
    """кнопки обычного человека: свои алерты и фильтры."""
    toggle = "🔕 Выключить алерты" if user.is_active else "🔔 Включить алерты"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=toggle, callback_data="usr:alerts"))
    builder.row(InlineKeyboardButton(text="⚙️ Мои фильтры", callback_data="usr:filter"))
    return builder.as_markup()


def control_keyboard(parser: PortalsParser) -> InlineKeyboardMarkup:
    """глобальный парсер трогаем только из /admin."""
    toggle = "⏸ Выключить парсер" if parser.enabled else "▶️ Включить парсер"
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=toggle, callback_data="adm:parser"))
    return builder.as_markup()


def lot_keyboard(lot: Lot, private_chat: bool = False) -> InlineKeyboardMarkup:
    # прямая ссылка на конкретный лот, без общего меню маркета
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=f"⚡ Купить на {getattr(lot, 'market', 'Portals')}",
            url=lot.webapp_url,
        ),
    )
    return builder.as_markup()


def _alerts_button(user: UserRecord) -> InlineKeyboardButton:
    text = "Выключить алерты" if user.is_active else "Включить алерты"
    return InlineKeyboardButton(text=text, callback_data="usr:alerts")


def filter_keyboard(filt: UserRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_alerts_button(filt))
    builder.row(
        InlineKeyboardButton(
            text="🌐 Выбрать все (любые NFT)",
            callback_data="flt:all",
        )
    )
    builder.row(
        InlineKeyboardButton(text="Любая модель", callback_data="flt:any_model")
    )
    builder.row(
        InlineKeyboardButton(
            text=f"🎁 Подарок: {filt.gift_label()}",
            callback_data="flt:gift",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=f"🖼 Фон: {filt.backdrop_label()}",
            callback_data="flt:backdrop",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text=f"💰 Макс. цена: {filt.price_label()}",
            callback_data="flt:price",
        )
    )
    # кнопка TON в базе = цена маркета. у Portals это GRAM
    ton_mark = "• " if filt.currency == "ton" else ""
    stars_mark = "• " if filt.currency == "stars" else ""
    builder.row(
        InlineKeyboardButton(text=f"{ton_mark}{config.PRICE_UNIT}", callback_data="flt:cur:ton"),
        InlineKeyboardButton(text=f"{stars_mark}Stars", callback_data="flt:cur:stars"),
    )
    builder.row(
        InlineKeyboardButton(text="Сбросить на «любой»", callback_data="flt:reset"),
        InlineKeyboardButton(text="Готово", callback_data="flt:done"),
    )
    return builder.as_markup()


def filter_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="Отмена", callback_data="flt:cancel"))
    return builder.as_markup()


def tracking_keyboard(user: UserRecord | None = None) -> InlineKeyboardMarkup:
    """кнопки для экрана «мои отслеживания»."""
    builder = InlineKeyboardBuilder()
    if user is not None:
        builder.row(_alerts_button(user))
    builder.row(InlineKeyboardButton(text="🗑 Удалить", callback_data="trk:delete"))
    builder.row(InlineKeyboardButton(text="♻ Сбросить", callback_data="flt:reset"))
    return builder.as_markup()
