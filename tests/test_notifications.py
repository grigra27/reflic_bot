"""Notification preferences, temporary pauses and persistent deferred check-in."""

import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from app.bot import notification_views
from app.bot.handlers import settings
from app.database.models import User
from app.database.session import session_scope
from app.scheduler.scheduler import ReflectionScheduler
from app.services import checkin_service, food_service, time_service
from app.services import notification_service as alerts
from app.services.time_service import reflection_day
from tests.test_food import cb
from tests.test_handlers import FakeState, app_runtime  # noqa: F401
from tests.test_migrations import _alembic, _build_v111_db
from tests.test_scheduler import FakeBot, _mk_user


def buttons(markup):
    return {item.callback_data: item.text for row in markup.inline_keyboard for item in row}


def test_existing_schedule_survives_migration(tmp_path):
    db = tmp_path / "n.db"
    _build_v111_db(db)
    _alembic(db, "upgrade", "0010_habits")
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE users SET vitamin_reminder_enabled = 0, morning_time = '07:00'")
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        assert rows
    _alembic(db, "upgrade", "0011_notifications")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM users ORDER BY id").fetchall() == [
            (*row, None) for row in rows
        ]
    _alembic(db, "downgrade", "0010_habits")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM users ORDER BY id").fetchall() == rows


async def test_navigation_and_toggles(app_runtime, session_factory, user):  # noqa: F811
    sched = app_runtime.scheduler
    sched.apscheduler.start()
    try:
        state = FakeState()

        async def tap(action):
            event = cb(action)
            await settings.notification_menu(event, state)
            assert event.answered == 1
            return buttons(event.message.edit_markups[-1])

        home = await tap("se:home")
        assert set(home) == {"nt:home", "vc:list", "se:fr", "se:tz"}
        menu = await tap("nt:home")
        assert "nt:pause" in menu
        assert set(notification_views.LABELS) == set(alerts.TIMES)
        for kind, (_, action) in notification_views.LABELS.items():
            assert f"nt:show:{kind}" in menu
            detail = await tap(f"nt:show:{kind}")
            assert action in detail
            assert f"nt:off:{kind}" in detail
            off = await tap(f"nt:off:{kind}")
            assert f"nt:on:{kind}" in off
            assert sched.apscheduler.get_job(f"{kind}:{user.id}") is None
            await tap(f"nt:on:{kind}")
            assert sched.apscheduler.get_job(f"{kind}:{user.id}") is not None

        await settings.ask_setting(cb("se:wt"), state)
        assert state.state is not None
        await tap("nt:home")
        assert state.state is None
        await tap("nt:off:weight")
        assert "nt:pause:7" in await tap("nt:pause")
        assert "nt:pause:0" in await tap("nt:pause:7")
        with session_scope(session_factory) as session:
            assert alerts.pause_label(session.get(User, user.id))
        assert "nt:pause" in await tap("nt:pause:0")
        with session_scope(session_factory) as session:
            actual = session.get(User, user.id)
            assert not alerts.pause_label(actual)
            assert not alerts.enabled(actual, "weight")
            assert actual.weight_time == "09:00"
    finally:
        sched.apscheduler.shutdown(wait=False)


def test_paged_food_rules_reachable(user):
    seen = []
    for page in range(3):
        keys = buttons(notification_views.rules_keyboard(user, page))
        assert "se:home" in keys
        assert ("nt:rules:" + str(page + 1) in keys) == (page < 2)
        seen += [key.split(":")[-1] for key in keys if key.startswith("se:fr:")]
    assert seen == list(food_service.RULE_CODES)


def test_pause_resumes_at_local_midnight_without_changing_switches(user):
    now = datetime(2026, 12, 31, 20, 59, tzinfo=UTC)  # 23:59 Moscow
    alerts.set_enabled(user, "checkin", False)
    alerts.set_pause(user, 1, now=now)
    assert alerts.paused_until(user, now) == date(2027, 1, 1)
    assert not alerts.allowed(user, "vitamins", now)
    assert alerts.allowed(user, "vitamins", now + timedelta(minutes=1))
    assert not alerts.allowed(user, "checkin", now + timedelta(minutes=1))


@pytest.mark.parametrize("vacation", [True, False])
async def test_live_guards_cover_every_job_and_are_personal(
    user, session, session_factory, vacation
):
    other = _mk_user(session, 222)
    if vacation:
        alerts.set_pause(user, 3)
    else:
        for kind in alerts.TIMES:
            alerts.set_enabled(user, kind, False)
    session.commit()
    bot = FakeBot()
    sched = ReflectionScheduler(session_factory, bot)
    for job in (
        sched._morning_job,
        sched._daily_job,
        sched._reminder_job,
        sched._food_morning_job,
        sched._food_evening_job,
        sched._weight_job,
        sched._vitamin_reminder_job,
    ):
        await job(user.id)
        assert not bot.sent
    await sched._reminder_job(other.id)
    assert bot.sent[0][0] == other.telegram_user_id


def test_snooze_respects_rollover_grace_and_effect_of_pause(user):
    day = date(2026, 11, 30)
    now = datetime(2026, 11, 30, 20, tzinfo=UTC)
    assert alerts.snooze(user, day - timedelta(days=1), now=now) is None
    assert alerts.snooze(user, day, now=now + timedelta(hours=5, minutes=30)) is None
    due = alerts.snooze(user, day, now=now)
    assert due == now + timedelta(minutes=30)
    assert not alerts.consume_snooze(user, now=now)
    assert alerts.pending(user, now=due + timedelta(minutes=6)) is None
    alerts.set_pause(user, 1, now=now)
    alerts.set_pause(user, 0, now=now)
    assert not alerts.consume_snooze(user, now=due)


@pytest.mark.parametrize("action", ["fire", "completed", "off", "pause"])
async def test_snooze_is_unique_and_persists(
    app_runtime,  # noqa: F811
    session_factory,
    user,
    monkeypatch,
    action,
):
    now = datetime(2026, 12, 18, 20, 15, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(alerts, "datetime", Clock)
    monkeypatch.setattr(time_service, "datetime", Clock)
    day = reflection_day(user.timezone, now)
    button = f"nt:later:{day}"
    original = FakeBot()
    await ReflectionScheduler(session_factory, original)._reminder_job(user.id)
    assert button in original.buttons
    event = cb(button)
    await settings.snooze_reminder(event)
    assert event.alerts == ["Напоминание отложено"]
    assert "act:checkin" in buttons(event.message.edit_markups[-1])
    duplicate = cb(button)
    await settings.snooze_reminder(duplicate)
    assert not duplicate.message.edits

    bot = FakeBot()
    fresh = ReflectionScheduler(session_factory, bot)
    fresh.sync_all()
    job = fresh.apscheduler.get_job(f"snooze:{user.id}")
    assert job.trigger.run_date == now + timedelta(minutes=30)
    if action == "completed":
        with session_scope(session_factory) as session:
            checkin_service.save_daily_entry(
                session,
                session.get(User, user.id),
                day_score=4,
                mood_score=4,
                energy_score=4,
                reflection_text=None,
                entry_date=day,
            )
    elif action in {"off", "pause"}:
        with session_scope(session_factory) as session:
            record = session.get(User, user.id)
            if action == "off":
                alerts.set_enabled(record, "reminder", False)
            else:
                alerts.set_pause(record, 3)
    now += timedelta(minutes=30)
    await fresh._snooze_job(user.id)
    await fresh._snooze_job(user.id)
    assert len(bot.sent) == (1 if action == "fire" else 0)
    assert not any(key.startswith("nt:later") for key in bot.buttons)
    with session_scope(session_factory) as session:
        assert alerts.pending(session.get(User, user.id)) is None
