"""Personal ZIP contents and callback scope, with no Telegram or LLM traffic."""

import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from app.bot import keyboards, texts
from app.bot.handlers import export
from app.database.models import (
    DailyEntry,
    Habit,
    HabitLog,
    SleepLog,
    User,
    VitaminIntake,
    VitaminLog,
    WeeklyAnalysis,
    WeeklyReflection,
)
from app.services.export_service import export_user_csv, export_user_zip
from tests.test_handlers import (
    app_runtime,  # noqa: F401
    bot_message,
    callback,
    user_message,
)

DAY = date(2026, 12, 21)
PREV = DAY - timedelta(days=7)
UTC_NOW = datetime(2026, 12, 21, 18, 43, tzinfo=UTC)


def seed(session, owner, marker):
    owner.vitamin_catalog = {"-old": f"Бывший {marker}", "active": f"Текущий {marker}"}
    archived = Habit(user_id=owner.id, name=f"Читать, {marker}", is_active=False)
    session.add_all([archived, Habit(user_id=owner.id, name=f"Гулять {marker}")])
    session.flush()
    session.add_all(
        [
            DailyEntry(
                user_id=owner.id,
                entry_date=DAY,
                day_score=4,
                mood_score=4,
                energy_score=3,
                reflection_text=marker,
            ),
            SleepLog(user_id=owner.id, sleep_date=DAY, minutes=456, quality=5),
            HabitLog(user_id=owner.id, habit_id=archived.id, habit_date=PREV, done=False),
            HabitLog(user_id=owner.id, habit_id=archived.id, habit_date=DAY, done=True),
            VitaminLog(user_id=owner.id, vitamin_date=PREV, taken_at=UTC_NOW),
            VitaminIntake(
                user_id=owner.id, vitamin_date=DAY, item_code="opti_men", taken_at=UTC_NOW
            ),
            VitaminIntake(user_id=owner.id, vitamin_date=DAY, item_code="old", taken_at=UTC_NOW),
            WeeklyReflection(
                user_id=owner.id,
                week_start_date=DAY,
                best_event=f'Читаю; "{marker}"\n🛶',
                want_more="Сил",
            ),
            WeeklyAnalysis(
                user_id=owner.id,
                week_start=DAY,
                input_hash="private_hash",
                model="test-model",
                result_json=json.dumps({"question": marker}),
            ),
        ]
    )
    session.flush()
    return archived


def rows(archive, name):
    raw = archive.read(name)
    assert raw.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter=";"))


def test_zip_scoped_and_backward_compatible(session, user, tmp_path, monkeypatch):
    other = User(telegram_user_id=222)
    session.add(other)
    session.flush()
    seed(session, user, "Тест")
    foreign = seed(session, other, "Посторонний")
    future = DAY + timedelta(weeks=1)
    session.add_all(
        [
            # Even a malformed link to somebody else's habit must not leak its name.
            HabitLog(user_id=user.id, habit_id=foreign.id, habit_date=DAY, done=True),
            SleepLog(user_id=user.id, sleep_date=future, minutes=666, quality=2),
            WeeklyReflection(user_id=user.id, week_start_date=future, best_event="Из будущего"),
            WeeklyAnalysis(
                user_id=user.id,
                week_start=PREV,
                input_hash="old",
                model="legacy",
                result_json="ранний текст",
            ),
            VitaminIntake(
                user_id=user.id, vitamin_date=future, item_code="future_code", taken_at=UTC_NOW
            ),
        ]
    )
    session.commit()
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.iterdir())
    name, data = export_user_zip(session, user, today=DAY)
    assert name == "reflic_diary_2026-12-21.zip"
    assert set(tmp_path.iterdir()) == before
    with ZipFile(io.BytesIO(data)) as z:
        assert z.testzip() is None
        csv_name, csv_data = export_user_csv(session, user, scope="all", today=DAY)
        assert z.read(csv_name) == csv_data
        assert len(z.namelist()) == 9
        all_text = "\n".join(z.read(member).decode("utf-8-sig") for member in z.namelist())
        for marker in ("Посторонний", "Из будущего", "future_code", "private_hash"):
            assert marker not in all_text
        assert [r["Витамин"] for r in rows(z, "vitamins.csv")] == ["", "Opti-Men", "Бывший Тест"]
        assert rows(z, "vitamins.csv")[0]["Тип"] == "Общая отметка"
        assert any(row["Витамин"] == "Текущий Тест" for row in rows(z, "vitamin_catalog.csv"))
        assert rows(z, "weekly_reflections.csv")[0]["Лучшее событие"] == 'Читаю; "Тест"\n🛶'
        assert [r["Статус"] for r in rows(z, "habits.csv")] == ["В архиве", "Активна"]
        assert [r["Выполнено"] for r in rows(z, "habit_logs.csv")] == ["Нет", "Да"]
        assert [r["Сон в минутах"] for r in rows(z, "sleep.csv")] == ["456"]
        reviews = json.loads(z.read("weekly_analyses.json"))
        assert [r["review"] for r in reviews] == ["ранний текст", {"question": "Тест"}]


def test_empty_diary_has_headers_and_no_invented_intakes(session, user):
    _, data = export_user_zip(session, user, today=DAY)
    with ZipFile(io.BytesIO(data)) as z:
        assert not rows(z, "vitamins.csv")
        assert "Daily Vits" in [r["Витамин"] for r in rows(z, "vitamin_catalog.csv")]
        assert json.loads(z.read("weekly_analyses.json")) == []


@pytest.mark.usefixtures("app_runtime")
async def test_full_export_button(session, user, monkeypatch):
    seed(session, user, "Запись")
    session.commit()
    monkeypatch.setattr(export, "reflection_day", lambda _tz: DAY)
    message = user_message(text="/export")
    await export.cmd_export(message)
    assert message.answers == [texts.EXPORT_PROMPT]
    assert any(
        b.callback_data == "ex:full"
        for row in keyboards.export_keyboard().inline_keyboard
        for b in row
    )
    target = bot_message()
    target.answer_document = AsyncMock()
    cb = callback("ex:full", message=target)
    await export.cb_export(cb)
    assert cb.answered == 1
    target.answer_document.assert_awaited_once()
    upload = target.answer_document.await_args.kwargs["document"]
    assert upload.filename == "reflic_diary_2026-12-21.zip"
    with ZipFile(io.BytesIO(upload.data)) as z:
        assert "Запись" in z.read("weekly_analyses.json").decode()
    await export.cb_export(callback("ex:unknown", message=target))
    target.answer_document.assert_awaited_once()
