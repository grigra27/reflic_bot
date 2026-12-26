"""Reply (main) keyboard shown after /start."""

from __future__ import annotations

from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

BTN_MORNING = "☀️ Утренний фокус"
BTN_CHECKIN = "🌙 Итоги дня"
BTN_TODAY = "📅 Сегодня"
BTN_STATS = "📊 Статистика"
BTN_EXPORT = "📤 Экспорт"
BTN_SETTINGS = "⚙️ Настройки"
BTN_FOOD = "🍽 Питание"
BTN_WEEK = "📊 Неделя"
BTN_HISTORY = "📖 История"


BTN_RECORD = "✍️ Записи"
BTN_REVIEWS = "📊 Обзоры"


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_TODAY), KeyboardButton(text=BTN_RECORD)],
            [KeyboardButton(text=BTN_REVIEWS), KeyboardButton(text=BTN_SETTINGS)],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери действие",
    )
