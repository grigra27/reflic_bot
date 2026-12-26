"""Small persistent menu. Keep navigation separate from free-text answers."""

from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import keyboards, texts
from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.keyboards import reply
from app.bot.review_views import keyboard
from app.bot.states import WeightStates
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import (
    food_service,
    habit_service,
    insights_service,
    morning_service,
    vitamin_service,
)
from app.services.auth_service import authorize
from app.services.notification_service import pause_label
from app.services.time_service import reflection_day, week_start_date

router = Router(name="home")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())


def dashboard(session, user, day, intent, entry, lock):
    food = food_service.get_day(session, user, day)
    sleep = habit_service.get_sleep(session, user, day)
    habits = [
        (h, result) for h, result in habit_service.day_habits(session, user, day) if h.is_active
    ]
    weight = food_service.get_weight(session, user, week_start_date(day))
    items = vitamin_service.active_items(user)
    taken = vitamin_service.get_taken_items(session, user, day)
    lines = [
        texts.today_message(
            day,
            entry.day_score if entry else None,
            entry.mood_score if entry else None,
            entry.energy_score if entry else None,
            entry.reflection_text if entry else None,
            intent,
        ),
        "",
    ]
    if sleep:
        lines.append(
            f"🌙 Сон · {habit_service.duration_text(sleep.minutes)} · качество {sleep.quality}/5"
        )
    else:
        lines.append("🌙 Сон · пока без записи")
    if food_service.is_completed(food):
        lines.append(
            f"🍽 Питание · соблюдено {len(food_service.kept_rules(food))} из {len(food.results)}"
        )
    elif food and food.focus_rule:
        lines.append(f"🍽 Фокус · {texts.food_rule_label(food.focus_rule)}")
    else:
        lines.append("🍽 Питание · итог открыт")
    if items:
        lines.append(f"💊 Витамины · отмечено {len(taken)} из {len(items)}")
    answered = sum(value is not None for _, value in habits)
    if habits:
        done = sum(value is True for _, value in habits)
        lines.append(f"🌱 Привычки · выполнено {done}, ответов {answered} из {len(habits)}")
    if weight:
        lines.append(f"⚖️ Вес за неделю · {weight.weight_kg:g} кг")
    if pause := pause_label(user):
        lines.append(escape(pause))
    if hint := insights_service.today_hint(session, user, day):
        lines.extend(["", "💡 " + escape(hint)])

    action = None
    if lock is None:
        action = keyboards.MorningAction.EDIT if intent else keyboards.MorningAction.CREATE
    markup = keyboards.today_actions_keyboard(morning_action=action, has_evening=entry is not None)
    # No more than four additional shortcuts. Completed items move to the record menu.
    quick = []
    if not sleep:
        quick.append(("🌙 Сон", "ha:sleep"))
    if answered < len(habits):
        quick.append(("🌱 Привычки", "ha:home"))
    if not food_service.is_completed(food):
        quick.append(("🍽 Питание", f"fd:fill:{day}"))
    if len(taken) < len(items):
        quick.append(("💊 Витамины", "vh:today"))
    more = [quick[i : i + 2] for i in range(0, len(quick), 2)]
    more.append([("📖 Весь день", f"rv:d:{day}"), ("💡 Закономерности", "ins:patterns")])
    markup.inline_keyboard.extend(keyboard(more).inline_keyboard)
    return "\n".join(lines), markup


def menu(tg_id, section):
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, tg_id)
        day = reflection_day(user.timezone)
        if section == "reviews":
            return (
                "📊 Обзоры\nВыбери период или посмотри, что совпадало в твоих записях.",
                keyboard(
                    [
                        [("💡 Закономерности", "ins:patterns")],
                        [("Неделя", f"rv:w:{week_start_date(day)}"), ("Месяц", "ins:month")],
                        [("История", "rv:days:0"), ("Статистика", "st:30")],
                        [("💊 Календарь", "vh:history"), ("📤 Экспорт", "home:export")],
                    ]
                ),
            )
        first = []
        if morning_service.get_lock(session, user, intention_date=day) is None:
            if morning_service.get_intent(session, user, day):
                first.append(("✏️ Изменить утро", "mrn:edit"))
            else:
                first.append(("☀️ Фокус", "mrn:start"))
        first.append(("🌙 Итоги дня", "act:checkin"))
        return "✍️ Записи\nЧто хочешь отметить или изменить?", keyboard(
            [
                first,
                [("🍽 Питание", "fd:st:30"), ("💊 Витамины", "vh:today")],
                [("🌱 Привычки", "ha:home"), ("🌙 Сон", "ha:sleep")],
                [("⚖️ Вес", "home:weight")],
            ]
        )


@router.message(F.text == reply.BTN_TODAY)
async def today_button(message: Message):
    from app.bot.handlers.daily import cmd_today

    await cmd_today(message)


@router.message(F.text == reply.BTN_SETTINGS)
async def settings_button(message: Message, state: FSMContext):
    from app.bot.handlers.settings import cmd_settings

    await cmd_settings(message, state)


@router.message(F.text.in_({reply.BTN_RECORD, reply.BTN_REVIEWS}))
@router.message(Command("record"))
async def open_menu(message: Message, state: FSMContext):
    section = "reviews" if message.text == reply.BTN_REVIEWS else "record"
    if section == "record":
        await state.clear()
    text, markup = menu(message.from_user.id, section)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("home:"))
async def navigate(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if cb.message is None:
        return
    section = cb.data.split(":")[-1]
    if section == "today":
        from app.bot.handlers.daily import _show_today

        await _show_today(cb.message, cb.from_user.id, edit=True)
        return
    if section == "weight":
        await state.clear()
        await state.set_state(WeightStates.waiting_weight)
        await cb.message.answer(texts.WEIGHT_ASK)
        return
    if section == "export":
        text, markup = texts.EXPORT_PROMPT, keyboards.export_keyboard()
    else:
        text, markup = menu(cb.from_user.id, section)
    await cb.message.edit_text(text, reply_markup=markup)
