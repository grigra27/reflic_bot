"""Synthetic history, callbacks and empty-state behaviour for the personal diary."""

import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.bot.handlers import habits as ui
from app.bot.keyboards import reply
from app.database.models import Habit, HabitLog, SleepLog, User
from app.database.session import session_scope
from app.services import habit_service as hs
from app.services.time_service import reflection_day
from tests.test_handlers import (
    FakeState,
    app_runtime,  # noqa: F401
    callback,
    user_message,
)
from tests.test_migrations import _alembic, _build_v111_db, _tables


def test_migrate_habits_keeps_previous_diary(tmp_path):
    db = tmp_path / "habits.db"
    _build_v111_db(db)
    _alembic(db, "upgrade", "0009_vitamin_catalog")
    old = _tables(db)
    with sqlite3.connect(db) as c:
        users = c.execute("SELECT * FROM users ORDER BY id").fetchall()
    _alembic(db, "upgrade", "0010_habits")
    assert _tables(db) - old == {"habits", "habit_logs", "sleep_logs"}
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT * FROM users ORDER BY id").fetchall() == users
        assert c.execute("SELECT count(*) FROM habits").fetchone() == (0,)
    _alembic(db, "downgrade", "0009_vitamin_catalog")
    assert _tables(db) == old


@pytest.mark.parametrize(
    "value,minutes",
    [("7:30", 450), (" 7,5 ", 450), ("7.25", 435), ("8", 480), ("0:45", 45), ("24:00", 1440)],
)
def test_sleep_duration(value, minutes):
    assert hs.parse_duration(value) == minutes


@pytest.mark.parametrize("value", ["0", "24:01", "-2", "7:79", "7:6", "nan", "92.4", "", "8 ч 70"])
def test_invalid_duration(value):
    with pytest.raises(hs.InputError):
        hs.parse_duration(value)


def test_habit_explicit_results_archiving_and_isolation(session, user):
    other = User(telegram_user_id=222)
    session.add(other)
    today = reflection_day(user.timezone)
    yesterday = today - timedelta(days=1)
    h = hs.add_habit(session, user, "  20 минут   прогулки ")
    assert h.name == "20 минут прогулки"
    assert hs.day_habits(session, user, today) == [(h, None)]
    for bad in (" ", "20 МИНУТ прогулки", "a" * 41, "/stats"):
        with pytest.raises(hs.InputError):
            hs.add_habit(session, user, bad)
    second = hs.add_habit(session, other, h.name)
    assert hs.day_habits(session, other, today) == [(second, None)]
    with pytest.raises(hs.InputError):
        hs.mark(session, other, today, h.id, False)
    hs.mark(session, user, yesterday, h.id, False)
    hs.mark(session, user, today, h.id, True)
    hs.mark(session, user, today, h.id, True)
    assert hs.week_marks(session, user, today, h.id) == [None] * 5 + [False, True]
    assert hs.week_marks(session, other, today, h.id) == [None] * 7
    hs.mark(session, user, today, h.id, False)
    assert hs.day_habits(session, user, today) == [(h, False)]
    hs.mark(session, user, today, h.id, None)
    assert hs.day_habits(session, user, today) == [(h, None)]
    h.is_active = False
    session.flush()
    assert hs.day_habits(session, user, yesterday) == [(h, False)]
    assert not hs.day_habits(session, user, today)
    with pytest.raises(hs.InputError):
        hs.mark(session, user, yesterday, h.id, True)
    with pytest.raises(hs.InputError):
        hs.add_habit(session, user, h.name)


def test_stale_buttons_and_sleep_corrections(session, user):
    today = reflection_day(user.timezone)
    h = hs.add_habit(session, user, "Чтение")
    for offset in (-2, 1):
        day = today + timedelta(days=offset)
        with pytest.raises(hs.InputError):
            hs.save_sleep(session, user, day, 430, 4)
        with pytest.raises(hs.InputError):
            hs.mark(session, user, day, h.id, True)
    log = hs.save_sleep(session, user, today, 420, 4)
    assert hs.save_sleep(session, user, today, 455, 5) is log
    for minutes, quality in [(0, 5), (1500, 3), (440, 0), (440, 6)]:
        with pytest.raises(hs.InputError):
            hs.save_sleep(session, user, today, minutes, quality)
    assert hs.get_sleep(session, user, today).minutes == 455
    other = User(telegram_user_id=222)
    session.add(other)
    session.flush()
    assert hs.get_sleep(session, other, today) is None
    hs.save_sleep(session, user, today - timedelta(days=1), 445, 3)
    text, _ = ui._sleep(session, user, today)
    assert "7 ч 30 мин" in text and "4,0/5" in text


async def tap(state, data, uid=111):
    cb = callback(data, user_id=uid)
    await ui.on_habit(cb, state)
    assert cb.answered == 1
    for markup in cb.message.edit_markups:
        assert all(
            len(b.callback_data.encode()) <= 64 for row in markup.inline_keyboard for b in row
        )
    return cb.message


def buttons(message):
    return {
        b.text: b.callback_data for row in message.edit_markups[-1].inline_keyboard for b in row
    }


async def test_habits_editor(app_runtime, session_factory):  # noqa: F811
    state = FakeState()
    home = await tap(state, "ha:home")
    await tap(state, buttons(home)["＋ Добавить"])
    assert state.state == ui.HabitInput.name
    await ui.submit_input(user_message(text="Читать"), state)
    assert state.state is None
    home = await tap(state, "ha:home")
    day = await tap(state, buttons(home)["← Вчера"])
    pick = await tap(state, buttons(day)["○ Читать"])
    yes = buttons(pick)["✅ Да"]
    marked = await tap(state, yes)
    assert "✅ Читать" in buttons(marked)
    other = await tap(state, yes, 222)
    assert not other.edits
    detail = await tap(state, buttons(marked)["✅ Читать"])
    assert "Снять отметку" in buttons(detail)
    confirm = await tap(state, buttons(detail)["В архив"])
    archived = await tap(state, buttons(confirm)["В архив"])
    assert "Архив" in buttons(archived)
    listing = await tap(state, buttons(archived)["Архив"])
    await tap(state, buttons(listing)["Вернуть · Читать"])
    with session_scope(session_factory) as s:
        assert s.scalars(select(Habit)).one().is_active
        assert s.scalars(select(HabitLog)).one().done
    for stale in ["ha:mark:junk:1:yes", "ha:remove", "ha:home:9999-12-31", "ha:sleep:2020-01-01"]:
        assert not (await tap(state, stale)).edits


async def test_sleep_quality_commits_once_for_chosen_day(app_runtime, session_factory):  # noqa: F811
    state = FakeState()
    prompt = await tap(state, "ha:sleep")
    assert state.state == ui.HabitInput.duration
    yesterday = await tap(state, buttons(prompt)["← Вчера"])
    quality = await tap(state, buttons(yesterday)["7 ч"])
    assert state.state is None
    with session_scope(session_factory) as s:
        assert not s.scalar(select(SleepLog))
    await tap(state, buttons(quality)["4"])
    await tap(state, buttons(quality)["4"])
    await ui.cmd_sleep(user_message(text="/sleep"), state)
    invalid = user_message(text="7:99")
    await ui.submit_input(invalid, state)
    assert invalid.answers and state.state == ui.HabitInput.duration
    entered = user_message(text="7,5")
    await ui.submit_input(entered, state)
    assert "7 ч 30 мин" in entered.answers[0]
    with session_scope(session_factory) as s:
        user = s.scalars(select(User)).one()
        sleep = s.scalars(select(SleepLog)).one()
        assert sleep.user_id == user.id
        assert sleep.sleep_date == reflection_day(user.timezone) - timedelta(days=1)
        assert sleep.minutes == 420 and sleep.quality == 4


def test_menu_bypasses_text_input():
    for label in (reply.BTN_TODAY, reply.BTN_SETTINGS, "/checkin", reply.BTN_MORNING):
        assert not ui._FREE_TEXT.resolve(user_message(text=label))
    assert ui._FREE_TEXT.resolve(user_message(text="Плавание"))


def test_many_habits_compact_pages(session, user):
    for i in range(9):
        hs.add_habit(session, user, f"Дело {i}")
    day = reflection_day(user.timezone)
    _, markup = ui._home(session, user, day, 1)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert "○ Дело 4" in labels and "○ Дело 8" not in labels
    assert "←" in labels and "→" in labels
    last = session.scalars(select(Habit).order_by(Habit.id.desc())).first()
    _, last_markup = ui._home(session, user, day, focus=last.id)
    assert "○ Дело 8" in [b.text for row in last_markup.inline_keyboard for b in row]


@pytest.mark.usefixtures("app_runtime")
async def test_habits_dispatcher_roundtrip_without_telegram(session_factory, monkeypatch):
    from datetime import UTC, datetime

    from aiogram import Bot, Dispatcher
    from aiogram.types import CallbackQuery, Chat, Message, Update
    from aiogram.types import User as TgUser

    from app.bot.handlers import build_root_router

    root = build_root_router()
    dispatcher = Dispatcher()
    dispatcher.include_router(root)
    bot = Bot("777:FAKE_TOKEN_FOR_TESTING")
    sent = []
    chat = Chat(id=111, type="private")
    owner = TgUser(id=111, is_bot=False, first_name="Test")
    sender = TgUser(id=777, is_bot=True, first_name="Bot")

    async def transport(bot, method, **kwargs):
        sent.append(method)
        return True

    monkeypatch.setattr(bot.session, "make_request", transport)

    async def feed(text=None, button=None):
        idx = len(sent) + 1
        msg = Message(
            message_id=idx,
            date=datetime.now(UTC),
            chat=chat,
            from_user=sender if button else owner,
            text=text or sent[-1].text,
        )
        if button is not None:
            data = next(
                b.callback_data
                for row in sent[-1].reply_markup.inline_keyboard
                for b in row
                if b.text == button
            )
            event = Update(
                update_id=idx,
                callback_query=CallbackQuery(
                    id=str(idx), from_user=owner, chat_instance="a", data=data, message=msg
                ),
            )
        else:
            event = Update(update_id=idx, message=msg)
        await dispatcher.feed_update(bot, event)
        assert len(sent) >= idx
        assert sent[-1].parse_mode is None

    try:
        await feed("/habits")
        await feed(button="＋ Добавить")
        await feed("Читать <20 минут")
        await feed(button="✅ Да")
        await feed(button="🌙 Записать сон")
        await feed("7:45")
        await feed(button="4")
        assert "7 ч 45 мин" in sent[-1].text
        with session_scope(session_factory) as db:
            assert db.scalar(select(User.telegram_user_id)) == 111
            assert db.scalar(select(SleepLog.minutes)) == 465
            assert db.scalar(select(HabitLog.done)) is True
    finally:
        # The project's routers are module singletons, shared with other dispatcher tests.
        for child in root.sub_routers:
            child._parent_router = None
        await dispatcher.storage.close()
        await bot.session.close()
