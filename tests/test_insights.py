"""Local descriptive insights, calendar windows and Telegram navigation."""

from datetime import UTC, date, datetime, timedelta

import pytest
from aiogram.filters import CommandObject

from app.bot.handlers import insights as views
from app.database.models import (
    DailyEntry,
    FoodDay,
    FoodRuleResult,
    Habit,
    HabitLog,
    MorningIntent,
    SleepLog,
    User,
    VitaminIntake,
    VitaminLog,
    WeightLog,
)
from app.services import insights_service as svc
from tests.test_handlers import app_runtime, callback, user_message  # noqa: F401

TODAY = date(2026, 1, 12)
DAY = timedelta(days=1)


def rate(session, user, d, value):
    session.add(
        DailyEntry(
            user_id=user.id,
            entry_date=d,
            day_score=value,
            energy_score=value,
            mood_score=3,
            reflection_text="private note",
        )
    )


def buttons(markup):
    return {b.callback_data for row in markup.inline_keyboard for b in row}


def test_windows_and_no_inference_from_absences(session, user):
    for i in [-1, 0, 1, 2, 29, 30, 89, 90]:
        rate(session, user, TODAY - DAY * i, 5)
    session.commit()
    short = svc.recent(session, user, TODAY, 30)
    assert len(short.ratings) == 4
    assert len(svc.recent(session, user, TODAY, 90).ratings) == 6
    assert svc.comparisons(short) == []
    assert svc.today_hint(session, user, TODAY) is None
    text, markup = views._patterns(short, 0)
    assert "мало сопоставимых дней" in text and "private note" not in text
    assert "ins:patterns:90" in buttons(markup)
    with pytest.raises(ValueError):
        svc.recent(session, user, TODAY, 31)


def test_paired_sleep_focus_and_habits_isolate_users(session, user):
    other = User(telegram_user_id=222)
    session.add(other)
    session.flush()
    habit = Habit(user_id=user.id, name="Чтение <20 мин", is_active=False)
    foreign = Habit(user_id=other.id, name="other habit")
    session.add_all([habit, foreign])
    session.flush()
    for i in range(10):
        d = TODAY - DAY * i
        high = i < 4
        if i < 9:
            rate(session, user, d, 5 if high else 2)
        rate(session, other, d, 1)
        session.add(HabitLog(habit_id=foreign.id, user_id=other.id, habit_date=d, done=high))
        if i == 8:
            continue  # Daily scores with no habit/sleep must not enter the negative group.
        session.add(HabitLog(habit_id=habit.id, user_id=user.id, habit_date=d, done=high))
        session.add(
            SleepLog(
                user_id=user.id,
                sleep_date=d,
                minutes=480 if high else 420,
                quality=5 if high else 2,
            )
        )
        session.add(
            MorningIntent(
                user_id=user.id,
                intention_date=d,
                main_intention="private",
                main_outcome="done" if high else "partial",
            )
        )
    session.commit()
    data = svc.recent(session, user, TODAY, 30)
    results = svc.comparisons(data)
    assert len(results) == 4
    assert all(item.counts == (4, 4) and item.means == (5, 2) for item in results)
    assert {item.title for item in results} == {
        "«Чтение <20 мин»",
        "Длительность сна",
        "Качество сна",
        "Главное дело",
    }
    text, markup = views._patterns(data, 0)
    assert "private" not in text and "other habit" not in text
    assert "Что проверить" in text and "причину" in text
    assert "ins:patterns:30:1" in buttons(markup)
    second, _ = views._patterns(data, 1)
    assert "Главное дело" in second
    hint = svc.today_hint(session, user, TODAY)
    assert hint and "5,0 (4 дн.)" in hint and len(hint) <= 160
    with pytest.raises(ValueError):
        views._patterns(data, 2)


def test_food_uses_submitted_shares_and_comparable_rule_days(session, user):
    for i in range(10):
        d = TODAY - DAY * i
        rate(session, user, d, 4 if i < 4 else 2)
        # Even if the user never has a perfect day, a stable rule may vary.
        rules = [
            FoodRuleResult(rule_code="no_screen", kept=False),
            FoodRuleResult(rule_code="no_sweets", kept=i < 4),
        ]
        if i == 8:
            rules.pop()
        session.add(
            FoodDay(
                user_id=user.id,
                food_date=d,
                results=rules,
                completed_at=None if i == 9 else datetime.now(UTC),
            )
        )
    session.commit()
    data = svc.recent(session, user, TODAY, 30)
    assert len(data.food) == 9
    share, rule = [c for c in svc.comparisons(data) if c.title != "Дни недели"]
    assert share.labels == ("от 50%", "ниже 50%")
    assert share.counts == (4, 5)
    assert "Без сладкого" in rule.title and rule.counts == (4, 4)
    assert "нет" not in rule.labels


def test_partial_month_previous_equal_dates_and_missing_days(session, user):
    for i in range(1, 5):
        rate(session, user, date(2026, 1, i), 4)
        rate(session, user, date(2025, 12, i), 3)
    rate(session, user, date(2025, 12, 13), 5)
    rate(session, user, date(2026, 1, 13), 5)
    session.add(VitaminLog(user_id=user.id, vitamin_date=TODAY, taken_at=datetime.now(UTC)))
    session.add(
        VitaminIntake(
            user_id=user.id, vitamin_date=TODAY, taken_at=datetime.now(UTC), item_code="vitamin_d"
        )
    )
    session.add(
        WeightLog(user_id=user.id, logged_date=TODAY, week_start_date=TODAY, weight_kg=85.5)
    )
    session.commit()
    jan = svc.month(session, user, TODAY, date(2026, 1, 1))
    assert len(jan.data.ratings) == len(jan.previous) == 4
    assert jan.prev_end == date(2025, 12, 12)
    assert jan.vitamin_days == 1
    text, markup = views._month(jan, date(2025, 12, 1), TODAY)
    assert "4,0  +1,0" in text and "4 из 12" in text and "85,5 кг" in text
    assert "ins:month:2025-12" in buttons(markup) and "ins:month:2026-02" not in buttons(markup)
    assert "rv:d:2026-01-04" in buttons(markup)
    dec = svc.month(session, user, TODAY, date(2025, 12, 1))
    assert dec.prev_end == date(2025, 11, 30) and dec.data.end == date(2025, 12, 31)
    assert "ins:month:2026-01" in buttons(views._month(dec, dec.data.start, TODAY)[1])
    leap = svc.month(session, user, date(2024, 3, 30), date(2024, 3, 1))
    assert leap.prev_end == date(2024, 2, 29)
    with pytest.raises(ValueError):
        svc.month(session, user, TODAY, date(2026, 2, 1))


async def test_handler_navigation_uses_requester(app_runtime, session, user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(views, "reflection_day", lambda tz: TODAY)
    rate(session, user, date(2025, 12, 1), 4)
    session.commit()
    for data in ("ins:month", "ins:month:2025-12", "ins:patterns", "ins:patterns:90"):
        cb = callback(data)
        await views.browse(cb)
        assert cb.answered == 1 and cb.message.edits
        assert all(len(s.encode()) <= 64 for s in buttons(cb.message.edit_markups[0]))
    for data in ("ins:month:2026-02", "ins:month:2025-11", "ins:patterns:3", "ins:patterns:90:-1"):
        cb = callback(data)
        await views.browse(cb)
        assert cb.answered == 1 and not cb.message.edits
    message = user_message()
    await views.report_command(message, CommandObject(prefix="/", command="month", args="2025-12"))
    assert "Декабрь" in message.answers[0]
    other = user_message(tg_id=222)
    await views.report_command(other, CommandObject(prefix="/", command="month", args="2025-12"))
    assert other.answers == [views.INVALID]


@pytest.mark.parametrize("reversal", [True, False])
def test_repeat_check_uses_two_calendar_halves(reversal):
    data = svc.Window(TODAY - DAY * 29, TODAY, {}, {}, {}, {})
    for i in range(30):
        day = TODAY - DAY * i
        done = i % 2 == 0
        score = (2 if done else 3) if i < 15 and reversal else (5 if done else 1)
        data.ratings[day] = svc.Scores(score, 3, 4)
        data.outcomes[day] = "done" if done else "not_done"
    result = next(c for c in svc.comparisons(data) if c.title == "Главное дело")
    assert result.gap >= svc.MIN_GAP
    assert result.repeated is not reversal
    assert ("не повторилась" in " ".join(views._experiment(result))) is reversal


def sleep_baseline(session, user):
    for i in range(8):
        d = TODAY - i * DAY
        rate(session, user, d, 5 if i < 4 else 2)
        session.add(
            SleepLog(user_id=user.id, sleep_date=d, quality=4, minutes=480 if i < 4 else 420)
        )
    session.commit()
    data = svc.recent(session, user, TODAY, 30)
    offered = next(c for c in svc.comparisons(data) if c.key == "sleep:480")
    return data, svc.offer(data, offered)


def test_pinned_week_frozen_groups_no_future_rows(session, user):
    data, token = sleep_baseline(session, user)
    svc.start_experiment(user, data, token)
    session.commit()
    session.refresh(user)
    assert user.active_experiment["key"] == "sleep:480"
    assert user.active_experiment["start"] == (TODAY + DAY).isoformat()
    assert "private note" not in str(user.active_experiment)
    assert "завтра" in svc.today_hint(session, user, TODAY)
    with pytest.raises(svc.StaleExperiment):
        svc.start_experiment(user, data, token)
    for i in range(1, 9):
        d = TODAY + i * DAY
        rate(session, user, d, 2 if i <= 2 else 5)
        # Deliberately skew subsequent durations. The original 480 cutoff must hold.
        session.add(
            SleepLog(user_id=user.id, sleep_date=d, quality=3, minutes=480 if i <= 2 else 470)
        )
    session.commit()
    assert "День 3/7 · заполнено 3/7" in svc.today_hint(session, user, TODAY + DAY * 3)
    result = svc.experiment(session, user, TODAY + DAY * 8)
    assert result.action[0] == "Завершить"
    assert "в обратную сторону" in result.details
    assert "от 8 ч — 2,0 (2 дн.)" in result.details
    assert "меньше — 5,0 (5 дн.)" in result.details
    svc.close_experiment(user, result.action[1].split(":")[-1])
    assert svc.experiment(session, user, TODAY + DAY * 8) is None


def test_expired_offer_and_missing_data(session, user):
    data, token = sleep_baseline(session, user)
    newer = svc.recent(session, user, TODAY + DAY, 30)
    with pytest.raises(svc.StaleExperiment):
        svc.start_experiment(user, newer, token)
    session.query(DailyEntry).filter_by(entry_date=TODAY).update({"energy_score": 4})
    session.commit()
    with pytest.raises(svc.StaleExperiment):
        svc.start_experiment(user, svc.recent(session, user, TODAY, 30), token)
    svc.start_experiment(user, data, token)
    result = svc.experiment(session, user, TODAY + DAY * 8)
    assert "Мало данных" in result.details and "заполнено 0/7" in result.details


async def test_try_and_cancel_callbacks(app_runtime, session, user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(views, "reflection_day", lambda tz: TODAY)
    data, token = sleep_baseline(session, user)
    cmd = f"ins:try:30:{token}"
    assert cmd in buttons(views._patterns(data, 0)[1])
    cb = callback(cmd)
    await views.browse(cb)
    assert "Начинаем завтра" in cb.message.edits[0]
    active = buttons(views._view(111, "patterns")[1])
    assert not any(k.startswith("ins:try:") for k in active)
    cancel = next(k for k in active if k.startswith("ins:close:"))
    await views.browse(callback(cancel))
    assert cmd in buttons(views._view(111, "patterns")[1])
    await views.browse(callback(cmd))
    stale = callback(cancel)
    await views.browse(stale)
    assert not stale.message.edits
    session.refresh(user)
    assert user.active_experiment["id"] != cancel.split(":")[-1]


def test_experiment_migration(tmp_path):
    from tests.test_migrations import _alembic, _columns

    db = tmp_path / "trial.db"
    _alembic(db, "upgrade", "0011_notifications")
    before = _columns(db, "users")
    _alembic(db, "upgrade", "0012_experiment")
    assert _columns(db, "users") == before | {"active_experiment"}
    _alembic(db, "downgrade", "0011_notifications")
    assert _columns(db, "users") == before


def test_prefer_repeatable_contrast_over_larger_sparse_gap(session, user):
    steady = Habit(user_id=user.id, name="Устойчивая")
    sparse = Habit(user_id=user.id, name="Редкая")
    session.add_all([steady, sparse])
    session.flush()
    for half in (0, 15):
        for i, energy in enumerate([4, 4, 4, 3, 2, 2, 3, 3, 4, 4]):
            d = TODAY - DAY * (half + i)
            rate(session, user, d, energy)
            if i < 8:
                session.add(HabitLog(user_id=user.id, habit_id=steady.id, habit_date=d, done=i < 4))
            if half == 0 and i != 3:
                session.add(
                    HabitLog(user_id=user.id, habit_id=sparse.id, habit_date=d, done=energy == 4)
                )
    session.commit()
    data = svc.recent(session, user, TODAY, 30)
    results = svc.comparisons(data)
    top = results[0]
    second = next(c for c in results if c.key == f"habit:{sparse.id}")
    assert top.repeated is True and top.gap == 1.25
    assert second.repeated is None and second.gap == 1.5
    assert "Устойчивая" in svc.today_hint(session, user, TODAY)
    _, markup = views._patterns(data, 0)
    token = next(k for k in buttons(markup) if k.startswith("ins:try:")).split(":")[-1]
    svc.start_experiment(user, data, token)
    assert user.active_experiment["key"] == f"habit:{steady.id}"
    assert "Устойчивая" not in str(user.active_experiment)
    assert "Устойчивая" in svc.today_hint(session, user, TODAY + DAY)
