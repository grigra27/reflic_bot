"""Compact drill-down views for the seven existing scheduled prompts."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import keyboards, texts
from app.database.models import User
from app.services import food_service
from app.services import notification_service as alerts

PAGE_SIZE = 6
LABELS = {
    "morning": ("☀️ Утренний фокус", "se:morning"),
    "food_morning": ("🍽 Питание утром", "se:fdm"),
    "weight": ("⚖️ Вес по воскресеньям", "se:wt"),
    "checkin": ("🌙 Итоги дня", "se:checkin"),
    "vitamins": ("💊 Витамины", "se:vt"),
    "food_evening": ("🍽 Питание вечером", "se:fde"),
    "reminder": ("🔔 Повтор итогов дня", "se:reminder"),
}

View = tuple[str, InlineKeyboardMarkup]


def button(label: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=action)


def home(user: User) -> View:
    count = sum(alerts.enabled(user, key) for key in LABELS)
    status = alerts.pause_label(user) or f"🔔 Уведомления включены · {count} из {len(LABELS)}"
    if not count and not alerts.pause_label(user):
        status = "🔕 Все уведомления выключены"
    text = f"⚙️ <b>Настройки</b>\n{status}\n🌍 {user.timezone}"
    return text, keyboards.settings_keyboard()


def schedule(user: User) -> View:
    pause = alerts.pause_label(user)
    text = "🔔 <b>Уведомления</b>\nВыбери, что включить, выключить или перенести."
    if pause:
        text += "\n\n" + pause
    rows = []
    for key, (label, _) in LABELS.items():
        status = getattr(user, alerts.TIMES[key]) if alerts.enabled(user, key) else "выкл"
        rows.append([button(f"{label} · {status}", f"nt:show:{key}")])
    rows.append(
        [
            button("▶️ Возобновить", "nt:pause:0") if pause else button("⏸ Пауза", "nt:pause"),
            button("‹ Настройки", "se:home"),
        ]
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def detail(user: User, key: str) -> View:
    label, edit_time = LABELS[key]
    enabled = alerts.enabled(user, key)
    time = getattr(user, alerts.TIMES[key])
    if key == "vitamins":
        text = texts.vitamin_settings_block(enabled, time).strip()
    else:
        status = "включено" if enabled else "выключено"
        text = f"{label} · {status}\nВремя — {time}"
    if key == "reminder":
        text += "\nТолько если итоги дня ещё не записаны."
    if key == "food_morning":
        text += "\nВключает напоминание о вчерашнем питании."
    if pause := alerts.pause_label(user):
        text += "\n" + pause
    rows = [
        [
            button("🕒 Изменить время", edit_time),
            button(
                "Выключить" if enabled else "Включить", f"nt:{'off' if enabled else 'on'}:{key}"
            ),
        ],
        [button("‹ Уведомления", "nt:home")],
    ]
    if key == "vitamins":
        rows.insert(1, [button("✏️ Изменить список витаминов", "vc:list")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def vacation() -> View:
    return (
        (
            "⏸ <b>Пауза для всех уведомлений</b>\n"
            "Сегодня считается первым днём. Бот сам вернётся к расписанию. "
            "Дневник останется доступен."
        ),
        InlineKeyboardMarkup(
            inline_keyboard=[
                [button("До завтра", "nt:pause:1"), button("3 дня", "nt:pause:3")],
                [button("7 дней", "nt:pause:7"), button("14 дней", "nt:pause:14")],
                [button("‹ Уведомления", "nt:home")],
            ]
        ),
    )


def rules_keyboard(user: User, page: int = 0) -> InlineKeyboardMarkup:
    size = PAGE_SIZE
    start = page * size
    codes = food_service.RULE_CODES[start : start + size]
    markup = keyboards.food_rules_settings_keyboard(food_service.active_rules(user), codes)
    nav = []
    if page:
        nav.append(button("←", f"nt:rules:{page - 1}"))
    nav.append(button("‹ Настройки", "se:home"))
    if start + size < len(food_service.RULE_CODES):
        nav.append(button("→", f"nt:rules:{page + 1}"))
    markup.inline_keyboard.append(nav)
    return markup
