"""Settings management: prompt times, timezone (section 19), the v1.3 food
prompt times and rule set, and the v1.3.1 vitamin reminder.

Values are validated in the service layer; an invalid time or unknown timezone
is never persisted. On a successful change the user's scheduler jobs are
resynced to the new local time.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.orm import Session

from app.bot import keyboards, texts
from app.bot import notification_views as views
from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.states import SettingsStates
from app.database.models import User
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import checkin_service, food_service, settings_service, vitamin_service
from app.services import notification_service as alerts
from app.services.auth_service import authorize
from app.services.food_service import FoodValidationError
from app.services.settings_service import InvalidSettingError
from app.services.time_service import reflection_day

router = Router(name="settings")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())


async def _render_settings(message: Message, kind: str | None = None) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, message.from_user.id)
        text, markup = views.detail(user, kind) if kind else views.home(user)
    await message.answer(text, reply_markup=markup)


async def _edit(cb: CallbackQuery, view: views.View) -> None:
    if cb.message is None:
        return
    text, markup = view
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.callback_query(F.data.startswith("nt:later:"))
async def snooze_reminder(cb: CallbackQuery) -> None:
    runtime = get_runtime()
    if runtime.scheduler is None:
        await cb.answer("Напоминания временно недоступны.")
        return
    try:
        day = date.fromisoformat((cb.data or "").split(":")[-1])
    except ValueError:
        await cb.answer("Кнопка устарела.")
        return

    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        done = checkin_service.get_entry(session, user, entry_date=day) is not None
        due = None if done else alerts.snooze(user, day)
    if done:
        await cb.answer("Итог уже сохранён.")
    elif due is None:
        await cb.answer("Сейчас отложить это напоминание нельзя.")
    else:
        runtime.scheduler.sync_snooze(user)
        local_due = due.astimezone(ZoneInfo(user.timezone))
        await cb.answer("Напоминание отложено")
        await _edit(
            cb,
            (
                f"⏰ Напомню в {local_due:%H:%M}, если итог ещё не записан.",
                keyboards.reminder_keyboard(),
            ),
        )


@router.callback_query(F.data == "se:home")
@router.callback_query(F.data.startswith("nt:"))
async def notification_menu(cb: CallbackQuery, state: FSMContext) -> None:
    runtime = get_runtime()
    action, _, key = (cb.data or "")[3:].partition(":")
    changed = False
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        if cb.data == "se:home":
            view = views.home(user)
        elif cb.data == "nt:home":
            view = views.schedule(user)
        elif cb.data == "nt:pause":
            view = views.vacation()
        elif action == "pause" and key in {str(d) for d in alerts.PAUSES}:
            alerts.set_pause(user, int(key))
            changed = True
            view = views.schedule(user)
        elif action in {"on", "off", "show"} and key in views.LABELS:
            if action != "show":
                alerts.set_enabled(user, key, action == "on")
                changed = True
            view = views.detail(user, key)
        elif action == "rules" and key in {
            str(i // views.PAGE_SIZE) for i in range(len(food_service.RULE_CODES))
        }:
            view = texts.FOOD_RULES_SETTINGS, views.rules_keyboard(user, int(key))
        else:
            await cb.answer("Кнопка устарела.")
            return
    if changed and runtime.scheduler is not None:
        runtime.scheduler.reschedule_user(user.id)
    await state.clear()
    await cb.answer()
    await _edit(cb, view)


@router.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _render_settings(message)


_PROMPTS = {
    "se:morning": (SettingsStates.waiting_morning_time, texts.ASK_MORNING_TIME),
    "se:checkin": (SettingsStates.waiting_checkin_time, texts.ASK_CHECKIN_TIME),
    "se:reminder": (SettingsStates.waiting_reminder_time, texts.ASK_REMINDER_TIME),
    "se:tz": (SettingsStates.waiting_timezone, texts.ASK_TIMEZONE),
    "se:fdm": (SettingsStates.waiting_food_morning_time, texts.ASK_FOOD_MORNING_TIME),
    "se:fde": (SettingsStates.waiting_food_evening_time, texts.ASK_FOOD_EVENING_TIME),
    "se:wt": (SettingsStates.waiting_weight_time, texts.ASK_WEIGHT_TIME),
    "se:vt": (SettingsStates.waiting_vitamin_time, texts.ASK_VITAMIN_TIME),
}


@router.callback_query(F.data.in_(set(_PROMPTS)))
async def ask_setting(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    waiting, text = _PROMPTS[cb.data]
    await state.clear()
    await state.set_state(waiting)
    back = "se:home" if cb.data == "se:tz" else "nt:home"
    await _edit(cb, (text, InlineKeyboardMarkup(inline_keyboard=[[views.button("Отмена", back)]])))


@router.callback_query(F.data == "se:vto")
async def toggle_vitamin_reminder(cb: CallbackQuery) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        # Identity from cb.from_user: cb.message was sent by the bot.
        user = authorize(session, runtime.settings, cb.from_user.id)
        user = settings_service.set_vitamin_reminder_enabled(
            session, user, not user.vitamin_reminder_enabled
        )
        view = views.detail(user, "vitamins")
        user_pk = user.id
    if runtime.scheduler is not None:
        runtime.scheduler.reschedule_user(user_pk)
    await cb.answer()
    await _edit(cb, view)


@router.callback_query(F.data == "se:fr")
async def show_food_rules(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        markup = views.rules_keyboard(user)
    await _edit(cb, (texts.FOOD_RULES_SETTINGS, markup))


@router.callback_query(F.data.startswith("se:fr:"))
async def toggle_food_rule(cb: CallbackQuery) -> None:
    code = (cb.data or "").split(":", 2)[2]
    runtime = get_runtime()
    try:
        with session_scope(runtime.session_factory) as session:
            # Identity from cb.from_user: cb.message was sent by the bot.
            user = authorize(session, runtime.settings, cb.from_user.id)
            enabled = code not in food_service.active_rules(user)
            food_service.set_rule_enabled(session, user, code, enabled)
            markup = views.rules_keyboard(
                user, food_service.RULE_CODES.index(code) // views.PAGE_SIZE
            )
    except FoodValidationError:
        await cb.answer(texts.FOOD_LAST_RULE, show_alert=True)
        return
    await cb.answer()
    await _edit(cb, (texts.FOOD_RULES_SETTINGS, markup))


async def _apply_entry(
    message: Message,
    state: FSMContext,
    setter: Callable[[Session, User, str], User],
    invalid_text: str,
) -> None:
    runtime = get_runtime()
    value = (message.text or "").strip()
    try:
        with session_scope(runtime.session_factory) as session:
            user = authorize(session, runtime.settings, message.from_user.id)
            setter(session, user, value)
            user_pk = user.id
    except InvalidSettingError:
        # Keep waiting so the user can immediately send the corrected value.
        back = "se:home" if setter == settings_service.set_timezone else "nt:home"
        await message.answer(
            invalid_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[views.button("Отмена", back)]]),
        )
        return

    await state.clear()
    if runtime.scheduler is not None:
        runtime.scheduler.reschedule_user(user_pk)
    kind = {
        settings_service.set_morning_time: "morning",
        settings_service.set_checkin_time: "checkin",
        settings_service.set_reminder_time: "reminder",
        settings_service.set_food_morning_time: "food_morning",
        settings_service.set_food_evening_time: "food_evening",
        settings_service.set_weight_time: "weight",
        settings_service.set_vitamin_reminder_time: "vitamins",
    }.get(setter)
    await _render_settings(message, kind)


_SETTING_INPUT = F.text & ~F.text.startswith("/") & (F.text != keyboards.reply.BTN_FOOD)


@router.message(SettingsStates.waiting_morning_time, _SETTING_INPUT)
async def set_morning(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_morning_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_checkin_time, _SETTING_INPUT)
async def set_checkin(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_checkin_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_reminder_time, _SETTING_INPUT)
async def set_reminder(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_reminder_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_timezone, _SETTING_INPUT)
async def set_tz(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_timezone, texts.INVALID_TZ)


@router.message(SettingsStates.waiting_food_morning_time, _SETTING_INPUT)
async def set_food_morning(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_food_morning_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_food_evening_time, _SETTING_INPUT)
async def set_food_evening(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_food_evening_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_weight_time, _SETTING_INPUT)
async def set_weight_time(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_weight_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_vitamin_time, _SETTING_INPUT)
async def set_vitamin_time(message: Message, state: FSMContext) -> None:
    await _apply_entry(
        message, state, settings_service.set_vitamin_reminder_time, texts.INVALID_TIME
    )


def _controls(*actions: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text, callback_data="vc:" + action)]
            for text, action in actions
        ]
    )


_BACK = ("↩️ К списку", "list")


def _catalog_view(user: User) -> tuple[str, InlineKeyboardMarkup]:
    items = vitamin_service.active_items(user)
    actions = [(label, "choose:" + code) for code, label in items]
    actions.append(("➕ Добавить витамин", "add"))
    if items:
        actions.append(("☑️ Отметить за сегодня", "today"))
    actions.append(("⚙️ Настройки", "settings"))
    text = (
        "Выбери витамин, чтобы заменить или убрать его."
        if items
        else "Список пуст. Напоминаний не будет, пока ты не добавишь витамин."
    )
    return "💊 Мои витамины\n" + text, _controls(*actions)


@router.callback_query(F.data.startswith("vc:"))
async def edit_catalog(cb: CallbackQuery, state: FSMContext) -> None:
    action, _, code = (cb.data or "")[3:].partition(":")
    runtime = get_runtime()
    if cb.message is None:
        await cb.answer()
        return
    await state.clear()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        items = vitamin_service.active_items(user)
        label = dict(items).get(code)
        text, markup = _catalog_view(user)
        if action == "settings":
            text, markup = views.home(user)
        elif action == "today" and items:
            day = reflection_day(user.timezone)
            taken = vitamin_service.get_taken_items(session, user, day)
            if len(taken) == len(items):
                text, markup = texts.VITAMIN_ALL_TAKEN, _controls(_BACK)
            else:
                text = texts.VITAMIN_REMINDER
                markup = keyboards.vitamin_reminder_keyboard(day, taken, items)
        elif action == "add" or (action == "replace" and label):
            await state.set_state(SettingsStates.waiting_vitamin_name)
            await state.update_data(vitamin_code=code if action == "replace" else None)
            text = "Пришли название витамина одним сообщением (до 40 символов)."
            if label:
                text += "\nСтарые отметки сохранят прежнее название."
            markup = _controls(("Отмена", "list"))
        elif label and action == "choose":
            text = label
            markup = _controls(
                ("✏️ Заменить", "replace:" + code), ("➖ Убрать", "remove:" + code), _BACK
            )
        elif label and action == "remove":
            text = f"Убрать «{label}» из списка? Старые отметки сохранятся."
            markup = _controls(("Да, убрать", "confirm:" + code), ("Отмена", "list"))
        elif label and action == "confirm":
            vitamin_service.change_item(user, code, None)
            text, markup = _catalog_view(user)
    await cb.answer()
    await cb.message.edit_text(
        text, reply_markup=markup, parse_mode="HTML" if action == "settings" else None
    )


@router.message(
    SettingsStates.waiting_vitamin_name,
    F.text & ~F.text.startswith("/") & (F.text != keyboards.reply.BTN_FOOD),
)
async def save_vitamin(message: Message, state: FSMContext) -> None:
    runtime = get_runtime()
    data = await state.get_data()
    code = data["vitamin_code"]
    try:
        with session_scope(runtime.session_factory) as session:
            user = authorize(session, runtime.settings, message.from_user.id)
            vitamin_service.change_item(user, code, message.text)
            text, markup = _catalog_view(user)
    except vitamin_service.VitaminItemError as exc:
        await message.answer(str(exc), reply_markup=_controls(("Отмена", "list")))
        return
    await state.clear()
    await message.answer("✅ Список сохранён.\n\n" + text, reply_markup=markup)
