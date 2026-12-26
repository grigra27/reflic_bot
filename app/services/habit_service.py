"""Personal, opt-in habit and sleep records keyed to the user's Reflection Day."""

from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.database.models import Habit, HabitLog, SleepLog, User
from app.services.time_service import reflection_day


class InputError(ValueError):
    """A short, user-facing reason for refusing a change."""


def check_day(user: User, day: date) -> None:
    today = reflection_day(user.timezone)
    if not today - timedelta(days=1) <= day <= today:
        raise InputError("Изменить можно только сегодня и вчера. Открой /habits.")


def day_habits(session: Session, user: User, day: date) -> list[tuple[Habit, bool | None]]:
    """Keep archived entries visible on recorded days. Never infer a negative."""
    rows = session.execute(
        select(Habit, HabitLog.done)
        .outerjoin(
            HabitLog,
            and_(
                HabitLog.habit_id == Habit.id,
                HabitLog.user_id == user.id,
                HabitLog.habit_date == day,
            ),
        )
        .where(Habit.user_id == user.id, or_(Habit.is_active, HabitLog.id.is_not(None)))
        .order_by(Habit.id)
    )
    return [(habit, done) for habit, done in rows]


def add_habit(session: Session, user: User, label: str) -> Habit:
    name = " ".join(label.split())
    if not 1 <= len(name) <= 40 or name.startswith("/") or not any(c.isalnum() for c in name):
        raise InputError("Напиши название до 40 символов с буквами или цифрами.")
    for other in session.scalars(select(Habit).where(Habit.user_id == user.id)):
        if other.name.casefold() == name.casefold():
            if not other.is_active:
                raise InputError("Уже есть в архиве. Верни её из архива в /habits.")
            raise InputError("Такая привычка уже есть. Введи другое название.")
    habit = Habit(user_id=user.id, name=name)
    session.add(habit)
    session.flush()
    return habit


def get_habit(session: Session, user: User, habit_id: int, *, active: bool = True) -> Habit:
    habit = session.scalar(
        select(Habit).where(
            Habit.id == habit_id, Habit.user_id == user.id, Habit.is_active == active
        )
    )
    if habit is None:
        raise InputError("Эта кнопка устарела. Открой /habits.")
    return habit


def mark(session: Session, user: User, day: date, habit_id: int, done: bool | None) -> None:
    check_day(user, day)
    get_habit(session, user, habit_id)
    log = session.scalar(
        select(HabitLog).where(
            HabitLog.user_id == user.id, HabitLog.habit_id == habit_id, HabitLog.habit_date == day
        )
    )
    if done is None:
        if log is not None:
            session.delete(log)
    elif log is None:
        session.add(HabitLog(user_id=user.id, habit_id=habit_id, habit_date=day, done=done))
    else:
        log.done = done
    session.flush()


def week_marks(session: Session, user: User, day: date, habit_id: int) -> list[bool | None]:
    start = day - timedelta(days=6)
    results = dict(
        session.execute(
            select(HabitLog.habit_date, HabitLog.done).where(
                HabitLog.user_id == user.id,
                HabitLog.habit_id == habit_id,
                HabitLog.habit_date.between(start, day),
            )
        ).all()
    )
    return [results.get(start + timedelta(days=i)) for i in range(7)]


def get_sleep(session: Session, user: User, day: date) -> SleepLog | None:
    return session.scalar(
        select(SleepLog).where(SleepLog.user_id == user.id, SleepLog.sleep_date == day)
    )


def duration_text(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    return " ".join(filter(None, (f"{hours} ч" if hours else "", f"{rest} мин" if rest else "")))


def parse_duration(text: str) -> int:
    """Interpret hh:mm as duration, decimal hours as fractions of an hour."""
    raw = text.strip().replace(",", ".")
    if re.fullmatch(r"[0-9]{1,2}:[0-5][0-9]", raw):
        h, m = raw.split(":")
        minutes = int(h) * 60 + int(m)
    elif re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,2})?", raw):
        minutes = round(float(raw) * 60)
    else:
        minutes = 0
    if not 1 <= minutes <= 1440:
        raise InputError(
            "Сколько ты спал? Укажи длительность от 0:01 до 24:00, например 7:30 или 7,5."
        )
    return minutes


def save_sleep(session: Session, user: User, day: date, minutes: int, quality: int) -> SleepLog:
    check_day(user, day)
    if not 1 <= minutes <= 1440 or not 1 <= quality <= 5:
        raise InputError("Проверь длительность сна и оценку от 1 до 5.")
    log = get_sleep(session, user, day)
    if log is None:
        log = SleepLog(user_id=user.id, sleep_date=day)
        session.add(log)
    log.minutes = minutes
    log.quality = quality
    session.flush()
    return log
