"""Settings management: prompt times, timezone (section 19), the v1.3 food
prompt times and rule set, and the v1.3.1 vitamin reminder.

Values are validated in the service layer; an invalid time or unknown timezone
is never persisted. On a successful change the user's scheduler jobs are
resynced to the new local time.
"""

from __future__ import annotations

from collections.abc import Callable

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.orm import Session

from app.bot import keyboards, texts
from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.states import SettingsStates
from app.database.models import User
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import food_service, settings_service, vitamin_service
from app.services.auth_service import authorize
from app.services.food_service import FoodValidationError
from app.services.settings_service import InvalidSettingError
from app.services.time_service import reflection_day

router = Router(name="settings")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())


def _settings_text(user: User) -> str:
    return (
        texts.settings_message(
            user.morning_time, user.checkin_time, user.reminder_time, user.timezone
        )
        + texts.food_settings_block(
            user.food_morning_time,
            user.food_evening_time,
            user.weight_time,
            len(food_service.active_rules(user)),
        )
        + texts.vitamin_settings_block(user.vitamin_reminder_enabled, user.vitamin_reminder_time)
    )


async def _render_settings(message: Message) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, message.from_user.id)
        text = _settings_text(user)
        enabled = user.vitamin_reminder_enabled
    await message.answer(text, reply_markup=keyboards.settings_keyboard(enabled))


@router.message(Command("settings"))
@router.message(F.text == keyboards.reply.BTN_SETTINGS)
async def cmd_settings(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _render_settings(message)


@router.callback_query(F.data == "se:morning")
async def ask_morning(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_morning_time)
    await cb.message.answer(texts.ASK_MORNING_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:checkin")
async def ask_checkin(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_checkin_time)
    await cb.message.answer(texts.ASK_CHECKIN_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:reminder")
async def ask_reminder(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_reminder_time)
    await cb.message.answer(texts.ASK_REMINDER_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:tz")
async def ask_tz(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_timezone)
    await cb.message.answer(texts.ASK_TIMEZONE)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:fdm")
async def ask_food_morning(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_food_morning_time)
    await cb.message.answer(texts.ASK_FOOD_MORNING_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:fde")
async def ask_food_evening(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_food_evening_time)
    await cb.message.answer(texts.ASK_FOOD_EVENING_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:wt")
async def ask_weight_time(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_weight_time)
    await cb.message.answer(texts.ASK_WEIGHT_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:vt")
async def ask_vitamin_time(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.set_state(SettingsStates.waiting_vitamin_time)
    await cb.message.answer(texts.ASK_VITAMIN_TIME)  # type: ignore[union-attr]


@router.callback_query(F.data == "se:vto")
async def toggle_vitamin_reminder(cb: CallbackQuery) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        # Identity from cb.from_user: cb.message was sent by the bot.
        user = authorize(session, runtime.settings, cb.from_user.id)
        user = settings_service.set_vitamin_reminder_enabled(
            session, user, not user.vitamin_reminder_enabled
        )
        text = _settings_text(user)
        enabled = user.vitamin_reminder_enabled
        user_pk = user.id
    if runtime.scheduler is not None:
        runtime.scheduler.reschedule_user(user_pk)
    await cb.answer()
    if cb.message is not None:
        await cb.message.edit_text(text, reply_markup=keyboards.settings_keyboard(enabled))


@router.callback_query(F.data == "se:fr")
async def show_food_rules(cb: CallbackQuery, state: FSMContext) -> None:
    await cb.answer()
    await state.clear()
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        markup = keyboards.food_rules_settings_keyboard(
            food_service.active_rules(user), food_service.RULE_CODES
        )
    await cb.message.answer(texts.FOOD_RULES_SETTINGS, reply_markup=markup)  # type: ignore[union-attr]


@router.callback_query(F.data.startswith("se:fr:"))
async def toggle_food_rule(cb: CallbackQuery) -> None:
    code = (cb.data or "").split(":", 2)[2]
    runtime = get_runtime()
    try:
        with session_scope(runtime.session_factory) as session:
            # Identity from cb.from_user: cb.message was sent by the bot.
            user = authorize(session, runtime.settings, cb.from_user.id)
            enabled = code not in food_service.active_rules(user)
            active = food_service.set_rule_enabled(session, user, code, enabled)
    except FoodValidationError:
        await cb.answer(texts.FOOD_LAST_RULE, show_alert=True)
        return
    await cb.answer()
    if cb.message is not None:
        await cb.message.edit_text(
            texts.FOOD_RULES_SETTINGS,
            reply_markup=keyboards.food_rules_settings_keyboard(active, food_service.RULE_CODES),
        )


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
        await state.clear()
        await message.answer(invalid_text)
        return

    await state.clear()
    if runtime.scheduler is not None:
        runtime.scheduler.reschedule_user(user_pk)
    await _render_settings(message)


@router.message(SettingsStates.waiting_morning_time, F.text)
async def set_morning(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_morning_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_checkin_time, F.text)
async def set_checkin(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_checkin_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_reminder_time, F.text)
async def set_reminder(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_reminder_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_timezone, F.text)
async def set_tz(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_timezone, texts.INVALID_TZ)


@router.message(SettingsStates.waiting_food_morning_time, F.text)
async def set_food_morning(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_food_morning_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_food_evening_time, F.text)
async def set_food_evening(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_food_evening_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_weight_time, F.text)
async def set_weight_time(message: Message, state: FSMContext) -> None:
    await _apply_entry(message, state, settings_service.set_weight_time, texts.INVALID_TIME)


@router.message(SettingsStates.waiting_vitamin_time, F.text)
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
            text = _settings_text(user)
            markup = keyboards.settings_keyboard(user.vitamin_reminder_enabled)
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
