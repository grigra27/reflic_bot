"""A rolling seven-day calendar and explicit corrections, separate from one-tap reminders."""

from __future__ import annotations

from datetime import date, timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select

from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.review_views import keyboard
from app.database.models import VitaminIntake, VitaminLog
from app.database.repositories import VitaminIntakeRepository
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import vitamin_service as vitamins
from app.services.auth_service import authorize
from app.services.time_service import reflection_day

router = Router(name="vitamin_history")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())
DAY = timedelta(days=1)
HISTORY = ("📆 Календарь", "vh:history")
STALE = "Отметки изменились. Открой /vitamins заново."


def calendar(session, user, today, offset=0, page=0):
    first = min(
        session.scalar(select(func.min(model.vitamin_date)).where(model.user_id == user.id))
        or today
        for model in (VitaminIntake, VitaminLog)
    )
    if not 0 <= offset <= max(0, (today - first).days // 7):
        raise ValueError
    end = today - 7 * offset * DAY
    start = end - 6 * DAY
    days = [start + i * DAY for i in range(7)]
    marks = {code: set() for code, _ in vitamins.active_items(user)}
    for code, day in session.execute(
        select(VitaminIntake.item_code, VitaminIntake.vitamin_date)
        .where(VitaminIntake.user_id == user.id, VitaminIntake.vitamin_date.between(start, end))
        .order_by(VitaminIntake.id)
    ):
        marks.setdefault(code, set()).add(day)
    legacy = set(
        session.scalars(
            select(VitaminLog.vitamin_date).where(
                VitaminLog.user_id == user.id, VitaminLog.vitamin_date.between(start, end)
            )
        )
    )
    if legacy:
        marks[None] = legacy
    if not 0 <= page <= max(0, (len(marks) - 1) // 6):
        raise ValueError
    lines = [f"💊 {start:%d.%m.%y} — {end:%d.%m.%y}", "🟢 есть отметка   ⚪ нет записи", ""]
    lines.append(" ".join(f"{d:%d}" for d in days))
    for code, taken in list(marks.items())[page * 6 : page * 6 + 6]:
        grid = " ".join("🟢" if d in taken else "⚪" for d in days)
        label = vitamins.item_label(user, code) if code else "Общая отметка"
        lines.append(f"{grid}  {label} · {len(taken)}")
    if not marks:
        lines.append("За эти дни нет отметок.")
    nav, more = [], []
    if first < start:
        nav.append(("‹ Раньше", f"vh:history:{offset + 1}:0"))
    if offset:
        nav.append(("Позже ›", f"vh:history:{offset - 1}:0"))
    if page:
        more.append(("‹ Назад", f"vh:history:{offset}:{page - 1}"))
    if (page + 1) * 6 < len(marks):
        more.append(("Ещё ›", f"vh:history:{offset}:{page + 1}"))
    return "\n".join(lines), keyboard(
        [
            more,
            nav,
            [("Вчера", "vh:yesterday"), ("Сегодня", "vh:today")],
            [("✏️ Изменить список", "vc:list")],
        ]
    )


def checklist(session, user, day, today):
    vitamins.check_date(user, day, today=today)
    taken = {
        row.item_code: row for row in VitaminIntakeRepository(session).list_for_day(user.id, day)
    }
    active = dict(vitamins.active_items(user))
    labels = {**active, **{code: vitamins.item_label(user, code) for code in taken}}
    rows = []
    for code, label in labels.items():
        row = taken.get(code)
        action = f"ask:{row.id}:{stamp(row)}" if row else f"add:{day}:{code}"
        rows.append([(f"{'✅' if row else '⬜'} {label}", "vh:" + action)])
    title = f"💊 {'Сегодня' if today == day else 'Вчера'}, {day:%d.%m}"
    hint = (
        "Нажми, чтобы отметить. Для снятия отметки попрошу подтверждение."
        if rows
        else "Добавь витамин в список."
    )
    switch = ("Вчера", "vh:yesterday") if day == today else ("Сегодня", "vh:today")
    return f"{title}\n{hint}", keyboard(
        [*rows, [switch, HISTORY], [("✏️ Изменить список", "vc:list")]]
    )


def stamp(row):
    # SQLite may reuse a deleted row id. Bind a removal to the exact original tap.
    return row.taken_at.strftime("%Y%m%d%H%M%S%f")


def view(tg_id, action):
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, tg_id)
        today = reflection_day(user.timezone)
        match action.split(":"):
            case ["history"]:
                return calendar(session, user, today)
            case ["history", offset, page]:
                return calendar(session, user, today, int(offset), int(page))
            case ["today"]:
                day = today
            case ["yesterday"]:
                day = today - DAY
            case ["add", raw, code]:
                day = date.fromisoformat(raw)
                vitamins.mark_item_taken(session, user, day, code)
            case ["ask" | "remove" as mode, pk, token]:
                row = session.scalar(
                    select(VitaminIntake).where(
                        VitaminIntake.id == int(pk), VitaminIntake.user_id == user.id
                    )
                )
                if not row or stamp(row) != token:
                    raise ValueError
                day = row.vitamin_date
                vitamins.check_date(user, day, today=today)
                if mode == "ask":
                    label = vitamins.item_label(user, row.item_code)
                    return f"Снять отметку «{label}» за {day:%d.%m}?", keyboard(
                        [
                            [
                                ("Снять", f"vh:remove:{pk}:{token}"),
                                ("Отмена", "vh:today" if day == today else "vh:yesterday"),
                            ]
                        ]
                    )
                session.delete(row)
                session.flush()
            case _:
                raise ValueError
        return checklist(session, user, day, today)


@router.message(Command("vitamins"))
async def vitamins_command(message: Message):
    text, markup = view(message.from_user.id, "today")
    await message.answer(text, reply_markup=markup, parse_mode=None)


@router.callback_query(F.data.startswith("vh:"))
async def vitamin_history(cb: CallbackQuery):
    try:
        text, markup = view(cb.from_user.id, cb.data[3:])
    except (ValueError, OverflowError):
        await cb.answer(STALE, show_alert=True)
        return
    await cb.answer()
    if cb.message:
        try:
            await cb.message.edit_text(text, reply_markup=markup, parse_mode=None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                raise
