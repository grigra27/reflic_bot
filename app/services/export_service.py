"""Scope-limited CSV and an all-time personal archive built in memory.

One row = one calendar date, unioning that user's MorningIntent and DailyEntry
rows: morning-only, evening-only and both-date rows all appear, with empty
cells on the missing side. Outcomes are exported as the stored canonical
values (``done`` / ``partial`` / ``not_done``) rather than their emoji labels,
and a day closed before v1.2 simply has empty outcome cells. Produces UTF-8
(with BOM so Excel renders Russian text correctly) CSV using the standard
``csv`` module, which handles commas and newlines inside texts via proper
quoting. Exports contain only the requesting user's rows. Temporary files are
avoided entirely — the CSV is built in memory and sent as a Telegram upload, so
nothing accumulates on disk.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from datetime import date, timedelta
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import (
    DailyEntry,
    FoodDay,
    Habit,
    HabitLog,
    MorningIntent,
    SleepLog,
    User,
    VitaminIntake,
    VitaminLog,
    WeeklyAnalysis,
    WeeklyReflection,
    WeightLog,
)
from app.database.repositories import (
    DailyEntryRepository,
    FoodDayRepository,
    MorningIntentRepository,
    WeightLogRepository,
)
from app.services import food_service, vitamin_service

FIELDS = [
    "date",
    "morning_main_intention",
    "morning_main_outcome",
    "morning_secondary_intention",
    "morning_secondary_outcome",
    "morning_created_at",
    "day_score",
    "mood_score",
    "energy_score",
    "reflection_text",
    "evening_created_at",
    "evening_updated_at",
    # v1.3 food reflection: rule codes joined with ";" (codes, not labels).
    "food_focus",
    "food_completed",
    "food_kept_rules",
    "food_broken_rules",
    "food_triggers",
    "weight_kg",
]

SCOPES = ("30d", "90d", "year", "all")


def _fmt_dt(value: date | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _scope_start(scope: str, today: date) -> date | None:
    if scope == "all":
        return None
    if scope == "year":
        return date(today.year, 1, 1)
    if scope == "90d":
        return today - timedelta(days=89)
    if scope == "30d":
        return today - timedelta(days=29)
    raise ValueError(f"unknown export scope: {scope}")


def build_csv(
    mornings: list[MorningIntent],
    entries: list[DailyEntry],
    *,
    scope: str,
    today: date,
    food_days: list[FoodDay] | None = None,
    weights: list[WeightLog] | None = None,
) -> bytes:
    start = _scope_start(scope, today)
    by_date_food = {
        d.food_date: d for d in food_days or [] if start is None or d.food_date >= start
    }
    by_date_weight = {
        w.logged_date: w for w in weights or [] if start is None or w.logged_date >= start
    }
    by_date_morning = {
        m.intention_date: m for m in mornings if start is None or m.intention_date >= start
    }
    by_date_entry = {e.entry_date: e for e in entries if start is None or e.entry_date >= start}
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(FIELDS)
    all_dates = set(by_date_morning) | set(by_date_entry) | set(by_date_food) | set(by_date_weight)
    for day in sorted(all_dates):
        if day > today:
            continue
        m = by_date_morning.get(day)
        e = by_date_entry.get(day)
        f = by_date_food.get(day)
        w = by_date_weight.get(day)
        done = food_service.is_completed(f)
        writer.writerow(
            [
                day.isoformat(),
                m.main_intention if m else "",
                (m.main_outcome or "") if m else "",
                (m.secondary_intention or "") if m else "",
                (m.secondary_outcome or "") if m else "",
                _fmt_dt(m.created_at) if m else "",
                e.day_score if e else "",
                e.mood_score if e else "",
                e.energy_score if e else "",
                e.reflection_text or "" if e else "",
                _fmt_dt(e.created_at) if e else "",
                _fmt_dt(e.updated_at) if e else "",
                (f.focus_rule or "") if f else "",
                ("yes" if done else "no") if f else "",
                ";".join(food_service.kept_rules(f)) if done else "",
                ";".join(food_service.violations(f)) if done else "",
                ";".join(food_service.triggers_of(f)) if done else "",
                w.weight_kg if w else "",
            ]
        )
    # utf-8-sig adds a BOM, which makes Excel and Google Sheets decode
    # Cyrillic text correctly while staying fully compatible with pandas.
    return buffer.getvalue().encode("utf-8-sig")


def export_user_csv(session: Session, user: User, *, scope: str, today: date) -> tuple[str, bytes]:
    if scope not in SCOPES:
        raise ValueError(f"unknown export scope: {scope}")
    mornings = MorningIntentRepository(session).list_all(user.id)
    entries = DailyEntryRepository(session).list_all(user.id)
    food_days = FoodDayRepository(session).list_all(user.id)
    weights = WeightLogRepository(session).list_all(user.id)
    filename = f"reflection_export_{today.isoformat()}.csv"
    return filename, build_csv(
        mornings, entries, scope=scope, today=today, food_days=food_days, weights=weights
    )


_ARCHIVE_GUIDE = """Мой дневник

reflection_export_*.csv — обычная выгрузка за всё время. Планы, оценки, заметки, питание и вес.
vitamins.csv — отметки приёма. Старые общие ответы не уточняют состав.
vitamin_catalog.csv — текущие и прежние названия витаминов.
weekly_reflections.csv — ответы на три вопроса недели.
habits.csv — список привычек, в том числе архивных.
habit_logs.csv — только явные ответы «Да» или «Нет». Отсутствие записи означает, что ответа нет.
sleep.csv — сон за день пробуждения. Оценка от 1 до 5.
weekly_analyses.json — сохранённые ИИ-обзоры. Выгрузка не запускает новый анализ.

День дневника начинается в 05:00 по местному времени. Даты в формате ГГГГ-ММ-ДД.
Время сохранения указано в UTC. Файлы CSV записаны в UTF-8 с BOM.
В основной выгрузке разделитель — запятая, в остальных таблицах — точка с запятой.
В Excel для свободного текста выбери текстовый формат столбцов при импорте.
"""


def _sheet(archive: ZipFile, filename: str, headers: tuple, rows: Iterable[tuple]) -> None:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerow(headers)
    writer.writerows(rows)
    archive.writestr(filename, buffer.getvalue().encode("utf-8-sig"))


def _vitamins(archive: ZipFile, session: Session, user: User, today: date) -> None:
    active = dict(vitamin_service.active_items(user))
    catalog = {k.removeprefix("-"): name for k, name in (user.vitamin_catalog or active).items()}
    rows = []
    for model in (VitaminLog, VitaminIntake):
        for entry in session.scalars(
            select(model).where(model.user_id == user.id, model.vitamin_date <= today)
        ):
            code = label = ""
            if isinstance(entry, VitaminIntake):
                code = entry.item_code
                label = vitamin_service.item_label(user, code)
                catalog.setdefault(code, label)
            kind = "По позиции" if code else "Общая отметка"
            rows.append((entry.vitamin_date, _fmt_dt(entry.taken_at), kind, label, code))
    _sheet(
        archive,
        "vitamins.csv",
        ("Дата", "Время отметки UTC", "Тип", "Витамин", "Код"),
        sorted(rows),
    )
    _sheet(
        archive,
        "vitamin_catalog.csv",
        ("Код", "Витамин", "Статус"),
        (
            (code, label, "В списке" if code in active else "В архиве")
            for code, label in catalog.items()
        ),
    )


def _analysis(row: WeeklyAnalysis) -> dict:
    # Keep even a malformed legacy cache entry readable without discarding the diary.
    try:
        result = json.loads(row.result_json)
    except json.JSONDecodeError:
        result = row.result_json
    return {
        "week_start": row.week_start.isoformat(),
        "created_at_utc": _fmt_dt(row.created_at),
        "model": row.model,
        "review": result,
    }


def export_user_zip(session: Session, user: User, *, today: date) -> tuple[str, bytes]:
    """One personal archive through the current Reflection Day. No files or model calls."""
    uid = user.id
    output = io.BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", _ARCHIVE_GUIDE.encode("utf-8-sig"))
        archive.writestr(*export_user_csv(session, user, scope="all", today=today))
        _vitamins(archive, session, user, today)

        habits = session.scalars(select(Habit).where(Habit.user_id == uid).order_by(Habit.id))
        _sheet(
            archive,
            "habits.csv",
            ("Привычка", "Статус", "Создана UTC"),
            (
                (h.name, "Активна" if h.is_active else "В архиве", _fmt_dt(h.created_at))
                for h in habits
            ),
        )
        logs = session.execute(
            select(HabitLog, Habit.name)
            .join(Habit, Habit.id == HabitLog.habit_id)
            .where(HabitLog.user_id == uid, Habit.user_id == uid, HabitLog.habit_date <= today)
            .order_by(HabitLog.habit_date, Habit.id)
        )
        _sheet(
            archive,
            "habit_logs.csv",
            ("Дата", "Привычка", "Выполнено", "Обновлено UTC"),
            (
                (log.habit_date, name, "Да" if log.done else "Нет", _fmt_dt(log.updated_at))
                for log, name in logs
            ),
        )

        sleep = session.scalars(
            select(SleepLog)
            .where(SleepLog.user_id == uid, SleepLog.sleep_date <= today)
            .order_by(SleepLog.sleep_date)
        )
        _sheet(
            archive,
            "sleep.csv",
            ("Дата", "Сон в минутах", "Качество из 5", "Обновлено UTC"),
            ((s.sleep_date, s.minutes, s.quality, _fmt_dt(s.updated_at)) for s in sleep),
        )
        weeks = session.scalars(
            select(WeeklyReflection)
            .where(WeeklyReflection.user_id == uid, WeeklyReflection.week_start_date <= today)
            .order_by(WeeklyReflection.week_start_date)
        )
        _sheet(
            archive,
            "weekly_reflections.csv",
            (
                "Начало недели",
                "Лучшее событие",
                "Что забрало энергию",
                "Чего хочется больше",
                "Обновлено UTC",
            ),
            (
                (
                    w.week_start_date,
                    w.best_event,
                    w.energy_drainer,
                    w.want_more,
                    _fmt_dt(w.updated_at),
                )
                for w in weeks
            ),
        )
        reviews = session.scalars(
            select(WeeklyAnalysis)
            .where(WeeklyAnalysis.user_id == uid, WeeklyAnalysis.week_start <= today)
            .order_by(WeeklyAnalysis.week_start)
        )
        archive.writestr(
            "weekly_analyses.json",
            json.dumps([_analysis(r) for r in reviews], ensure_ascii=False, indent=2),
        )
    return f"reflic_diary_{today.isoformat()}.zip", output.getvalue()
