"""Personal habits and sleep. Buttons carry a date. No automated questions."""

from __future__ import annotations

from datetime import date, timedelta
from statistics import mean

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.keyboards import reply
from app.bot.review_views import keyboard
from app.database.models import Habit, SleepLog, User
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import habit_service as habits
from app.services.auth_service import authorize
from app.services.time_service import reflection_day

router = Router(name="habits")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())

Screen = tuple[str, InlineKeyboardMarkup]
PAGE_SIZE = 4
MARK = {None: "○", True: "✅", False: "➖"}
BACK = ("← Привычки", "ha:home")
STALE = "Кнопка устарела. Открой /habits."
_MENU = {label for key, label in vars(reply).items() if key.startswith("BTN_")}
_FREE_TEXT = F.text & ~F.text.startswith("/") & ~F.text.in_(_MENU)


class HabitInput(StatesGroup):
    name = State()
    duration = State()


def _date_switch(user: User, day: date, action: str) -> tuple[str, str]:
    if day == reflection_day(user.timezone):
        return ("← Вчера", f"ha:{action}:{day - timedelta(days=1)}")
    return ("Сегодня →", f"ha:{action}")


def _page(rows: list, page: int, prefix: str) -> list:
    page = min(max(0, page), max(0, (len(rows) - 1) // PAGE_SIZE))
    start = page * PAGE_SIZE
    result = rows[start : start + PAGE_SIZE]
    nav = []
    if page:
        nav.append(("←", f"{prefix}:{page - 1}"))
    if start + PAGE_SIZE < len(rows):
        nav.append(("→", f"{prefix}:{page + 1}"))
    if nav:
        result.append(nav)
    return result


def _home(
    session: Session, user: User, day: date, page: int = 0, *, focus: int | None = None
) -> Screen:
    sleep = habits.get_sleep(session, user, day)
    sleep_label = "🌙 Записать сон"
    if sleep:
        sleep_label = f"🌙 {habits.duration_text(sleep.minutes)} · {sleep.quality}/5"
    active = [(h, v) for h, v in habits.day_habits(session, user, day) if h.is_active]
    if focus is not None:
        page = next((i // PAGE_SIZE for i, (h, _) in enumerate(active) if h.id == focus), 0)
    title = f"🌱 Привычки · {day:%d.%m}"
    if active:
        pending = sum(value is None for _, value in active)
        if pending:
            title += f"\nБез отметки · {pending} из {len(active)}. Нажми на привычку."
        else:
            title += (
                "\nВсе ответы записаны. Нажми на привычку для исправления или просмотра недели."
            )
    else:
        title += "\nНачни с одного действия, например «Прогулка 20 минут»."
    rows = [[(f"{MARK[value]} {h.name}", f"ha:habit:{day}:{h.id}")] for h, value in active]
    actions = [("＋ Добавить", f"ha:add:{day}")]
    archived = session.scalar(
        select(Habit.id).where(Habit.user_id == user.id, Habit.is_active.is_(False)).limit(1)
    )
    if archived:
        actions.append(("Архив", "ha:archive:0"))
    return title, keyboard(
        [
            [(sleep_label, f"ha:sleep:{day}")],
            *_page(rows, page, f"ha:home:{day}"),
            actions,
            [_date_switch(user, day, "home"), ("📅 Мой день", "home:today")],
        ]
    )


def _habit(session: Session, user: User, day: date, habit_id: int) -> Screen:
    habit = habits.get_habit(session, user, habit_id)
    marks = habits.week_marks(session, user, day, habit.id)
    strip = " ".join(MARK[value] for value in marks)
    text = (
        f"{habit.name} · {day:%d.%m}\n\n"
        f"{day - timedelta(days=6):%d.%m}  {strip}  {day:%d.%m}\n"
        f"✅ Да {marks.count(True)}   ➖ Нет {marks.count(False)}   ○ Без отметки {marks.count(None)}"
    )
    prefix = f"ha:mark:{day}:{habit.id}"
    rows = [[("✅ Да", prefix + ":yes"), ("➖ Нет", prefix + ":no")]]
    if marks[-1] is not None:
        rows.append([("Снять отметку", prefix + ":clear")])
    rows.append([("← Назад", f"ha:back:{day}:{habit.id}"), ("В архив", f"ha:hide:{habit.id}")])
    return text, keyboard(rows)


def _archive(session: Session, user: User, page: int) -> Screen:
    inactive = session.scalars(
        select(Habit)
        .where(Habit.user_id == user.id, Habit.is_active.is_(False))
        .order_by(Habit.id.desc())
    )
    rows = [[(f"Вернуть · {h.name}", f"ha:restore:{h.id}")] for h in inactive]
    return "Архив привычек", keyboard([*_page(rows, page, "ha:archive"), [BACK]])


def _sleep(session: Session, user: User, day: date) -> Screen:
    logs = session.scalars(
        select(SleepLog)
        .where(
            SleepLog.user_id == user.id, SleepLog.sleep_date.between(day - timedelta(days=6), day)
        )
        .order_by(SleepLog.sleep_date.desc())
    ).all()
    lines = [f"🌙 Сон · пробуждение {day:%d.%m}"]
    if logs and logs[0].sleep_date == day:
        lines.append(f"Записано {habits.duration_text(logs[0].minutes)} · {logs[0].quality}/5")
    if len(logs) > 1:
        avg = habits.duration_text(round(mean(log.minutes for log in logs)))
        score = f"{mean(log.quality for log in logs):.1f}".replace(".", ",")
        lines.append(f"За 7 дней в среднем {avg} · {score}/5 (записей {len(logs)})")
    lines.append("\nСколько ты спал? Выбери или напиши длительность, например 7:30 или 7,5.")
    return "\n".join(lines), keyboard(
        [
            [(f"{h} ч", f"ha:duration:{day}:{h * 60}") for h in (6, 7, 8, 9)],
            [_date_switch(user, day, "sleep"), ("Отмена", f"ha:home:{day}")],
        ]
    )


def _quality(day: date, minutes: int) -> Screen:
    if not 1 <= minutes <= 1440:
        raise habits.InputError(STALE)
    return (
        (
            f"🌙 {day:%d.%m} · {habits.duration_text(minutes)}\n"
            "Как ты выспался? 1 — плохо, 5 — отлично."
        ),
        keyboard(
            [
                [(str(q), f"ha:quality:{day}:{minutes}:{q}") for q in range(1, 6)],
                [("← Длительность", f"ha:sleep:{day}"), ("Отмена", f"ha:home:{day}")],
            ]
        ),
    )


async def _wait(state: FSMContext, step: State, day: date) -> None:
    await state.clear()
    await state.update_data(habit_day=day.isoformat())
    await state.set_state(step)


@router.message(Command("sleep"))
async def cmd_sleep(message: Message, state: FSMContext) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, message.from_user.id)
        day = reflection_day(user.timezone)
        text, markup = _sleep(session, user, day)
    await _wait(state, HabitInput.duration, day)
    await message.answer(text, reply_markup=markup, parse_mode=None)


@router.message(Command("habits"))
async def cmd_habits(message: Message, state: FSMContext) -> None:
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, message.from_user.id)
        text, markup = _home(session, user, reflection_day(user.timezone))
    await state.clear()
    await message.answer(text, reply_markup=markup, parse_mode=None)


@router.message(HabitInput.name, _FREE_TEXT)
@router.message(HabitInput.duration, _FREE_TEXT)
async def submit_input(message: Message, state: FSMContext) -> None:
    text = message.text or ""
    runtime = get_runtime()
    data = await state.get_data()
    step = await state.get_state()
    try:
        with session_scope(runtime.session_factory) as session:
            user = authorize(session, runtime.settings, message.from_user.id)
            day = date.fromisoformat(data["habit_day"])
            habits.check_day(user, day)
            if step == HabitInput.name.state:
                habit = habits.add_habit(session, user, text)
                body, markup = _habit(session, user, day, habit.id)
            else:
                body, markup = _quality(day, habits.parse_duration(text))
    except habits.InputError as exc:
        await message.answer(str(exc), reply_markup=keyboard([[("Отмена", "ha:home")]]))
        return
    await state.clear()
    await message.answer(body, reply_markup=markup, parse_mode=None)


async def _handle(session: Session, user: User, state: FSMContext, args: list[str]) -> Screen:
    today = reflection_day(user.timezone)
    match args:
        case ["archive", page]:
            return _archive(session, user, int(page))
        case ["hide", key]:
            h = habits.get_habit(session, user, int(key))
            return f"Убрать «{h.name}» в архив? Все отметки сохранятся.", keyboard(
                [[("В архив", f"ha:retire:{h.id}"), ("Отмена", "ha:home")]]
            )
        case ["retire" | "restore" as action, key]:
            h = habits.get_habit(session, user, int(key), active=action == "retire")
            h.is_active = action == "restore"
            session.flush()
            return _home(session, user, today, focus=h.id)
    day = date.fromisoformat(args[1]) if len(args) > 1 else today
    habits.check_day(user, day)
    match args:
        case ["add", _]:
            await _wait(state, HabitInput.name, day)
            return "Что хочешь отмечать? Напиши название до 40 символов.", keyboard(
                [[("Отмена", f"ha:home:{day}")]]
            )
        case ["home"] | ["home", _]:
            return _home(session, user, day)
        case ["home", _, page]:
            return _home(session, user, day, int(page))
        case ["back", _, key]:
            return _home(session, user, day, focus=int(key))
        case ["habit", _, key]:
            return _habit(session, user, day, int(key))
        case ["mark", _, key, choice]:
            value = {"yes": True, "no": False, "clear": None}[choice]
            habits.mark(session, user, day, int(key), value)
            return _home(session, user, day, focus=int(key))
        case ["sleep"] | ["sleep", _]:
            await _wait(state, HabitInput.duration, day)
            return _sleep(session, user, day)
        case ["duration", _, minutes]:
            return _quality(day, int(minutes))
        case ["quality", _, minutes, quality]:
            log = habits.save_sleep(session, user, day, int(minutes), int(quality))
            text, markup = _home(session, user, day)
            return (
                f"Сон сохранён · {habits.duration_text(log.minutes)} · {log.quality}/5\n\n{text}",
                markup,
            )
    raise habits.InputError(STALE)


@router.callback_query(F.data.startswith("ha:"))
async def on_habit(cb: CallbackQuery, state: FSMContext) -> None:
    runtime = get_runtime()
    if cb.message is None:
        await cb.answer()
        return
    if await state.get_state() in HabitInput.__all_states_names__:
        await state.clear()
    try:
        with session_scope(runtime.session_factory) as session:
            user = authorize(session, runtime.settings, cb.from_user.id)
            text, markup = await _handle(session, user, state, (cb.data or "").split(":")[1:])
    except (ValueError, KeyError, OverflowError) as exc:
        await cb.answer(str(exc) if isinstance(exc, habits.InputError) else STALE, show_alert=True)
        return
    await cb.answer()
    try:
        await cb.message.edit_text(text, reply_markup=markup, parse_mode=None)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
