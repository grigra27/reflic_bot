"""Cross-feature acceptance with synthetic users. No Telegram, network or production DB."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update
from aiogram.types import User as TgUser

from app.bot.handlers import build_root_router, food, home, vitamin_history
from app.bot.keyboards import reply
from app.bot.review_views import day_text
from app.database.models import DailyEntry, FoodDay, MorningIntent, SleepLog, VitaminIntake
from app.services import ai_review_service, food_service, habit_service, review_service
from app.services.time_service import reflection_day, week_start_date
from tests.test_handlers import app_runtime, callback  # noqa: F401


def actions(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_today_shortens_only_preview_and_preserves_history(session, user):
    day = reflection_day(user.timezone)
    entry = DailyEntry(
        user_id=user.id,
        entry_date=day,
        day_score=5,
        mood_score=3,
        energy_score=4,
        reflection_text="<&>" * 1333,
    )
    intent = MorningIntent(
        user_id=user.id,
        intention_date=day,
        main_intention="🔥" * 1000,
        secondary_intention=">" * 1000,
    )
    session.add_all([entry, intent])
    session.commit()
    text, markup = home.dashboard(session, user, day, intent, entry, True)
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert "<&>" not in text and "&lt;&amp;&gt;" in text
    assert f"rv:d:{day}" in actions(markup)
    full = day_text(review_service.days(session, user, day, day)[0])
    assert entry.reflection_text in full and intent.main_intention in full


def test_sleep_and_habits_in_history_but_outside_ai(session, user):
    today = reflection_day(user.timezone)
    first = today - timedelta(days=60)
    session.add(SleepLog(user_id=user.id, sleep_date=first, minutes=415, quality=4))
    h = habit_service.add_habit(session, user, "Тест <плавание>")
    habit_service.mark(session, user, today, h.id, False)
    habit_service.save_sleep(session, user, today, 450, 5)
    h.is_active = False
    session.commit()
    assert review_service.earliest_date(session, user, today) == first
    week = review_service.week(session, user, week_start_date(today))
    day = week["days"][-1]
    assert review_service.has_data(day)
    assert "7 ч 30 мин" in day_text(day) and "➖ Тест <плавание>" in day_text(day)
    assert not ai_review_service.payload_for(week)["days"]


@pytest.mark.usefixtures("app_runtime")
def test_calendar_correction_is_scoped_and_stale_remove_cannot_delete_new_mark(session, user):
    day = reflection_day(user.timezone)
    view = vitamin_history.view
    add = f"add:{day}:daily_vits"
    _, buttons = view(111, add)
    ask = next(a[3:] for a in actions(buttons) if a.startswith("vh:ask:"))
    label, confirm = view(111, ask)
    remove = actions(confirm)[0][3:]
    assert "Daily Vits" in label and session.query(VitaminIntake).count() == 1
    assert "🟢" in view(111, "history")[0]
    with pytest.raises(ValueError):
        view(222, remove)
    view(111, remove)
    assert session.query(VitaminIntake).count() == 0
    view(111, add)
    with pytest.raises(ValueError):
        view(111, remove)
    assert session.query(VitaminIntake).count() == 1
    with pytest.raises(ValueError):
        view(111, f"add:{day - timedelta(days=2)}:daily_vits")


@pytest.mark.usefixtures("app_runtime")
async def test_old_fill_shortcut_never_reopens_completed_food(session, user):
    day = reflection_day(user.timezone)
    food_service.submit_day(session, user, day)
    await food.cb_open(callback(f"fd:fill:{day}"))
    session.expire_all()
    assert session.query(FoodDay).one().completed_at


def test_personal_focus_prefers_frequent_enabled_rules(session, user):
    today = reflection_day(user.timezone)
    for i, code in enumerate(["water", "no_chips", "water", "water", "no_sweets"], 1):
        food_service.set_focus(session, user, today - timedelta(days=i), code)
    assert food_service.frequent_focus(session, user, today) == ["water", "no_chips", "no_sweets"]
    food_service.set_rule_enabled(session, user, "no_chips", False)
    assert food_service.frequent_focus(session, user, today) == ["water", "no_sweets"]


@pytest.mark.usefixtures("app_runtime")
async def test_navigation_in_dispatcher(user, monkeypatch):
    dp = Dispatcher()
    root = build_root_router()
    dp.include_router(root)
    bot = Bot("777:FAKE")
    transport = AsyncMock(return_value=True)
    monkeypatch.setattr(bot.session, "make_request", transport)
    actor = TgUser(id=111, is_bot=False, first_name="Test")
    chat = Chat(id=111, type="private")
    today = reflection_day(user.timezone)

    async def feed(value, tap=False):
        idx = transport.await_count + 1
        msg = Message(
            message_id=idx, date=datetime.now(UTC), chat=chat, from_user=actor, text=value
        )
        if tap:
            bot_msg = msg.model_copy(
                update={"from_user": TgUser(id=777, is_bot=True, first_name="Bot")}
            )
            cb = CallbackQuery(
                id=str(idx), from_user=actor, chat_instance="x", message=bot_msg, data=value
            )
            event = Update(update_id=idx, callback_query=cb)
        else:
            event = Update(update_id=idx, message=msg)
        await dp.feed_update(bot, event)
        assert transport.await_count >= idx, value
        response = transport.await_args.args[1]
        if getattr(response, "reply_markup", None) and hasattr(
            response.reply_markup, "inline_keyboard"
        ):
            assert all(len(a.encode()) <= 64 for a in actions(response.reply_markup))
        return response

    try:
        welcome = await feed("/start")
        assert len(welcome.reply_markup.keyboard) == 2
        await feed("/sleep")
        await feed(reply.BTN_REVIEWS)
        assert "ins:patterns" in actions((await feed("home:reviews", True)).reply_markup)
        await feed(reply.BTN_RECORD)
        await feed("ha:sleep", True)
        quality = await feed("7:30")
        assert f"ha:quality:{today}:450:4" in actions(quality.reply_markup)
        await feed(f"ha:quality:{today}:450:4", True)
        snapshot = await feed(reply.BTN_TODAY)
        assert "7 ч 30 мин" in snapshot.text
        assert "ha:sleep" not in actions(snapshot.reply_markup)
        assert "vh:today" in actions(snapshot.reply_markup)
        for action in [
            "vh:today",
            f"vh:add:{today}:daily_vits",
            "vh:history",
            "ins:month",
            "ins:patterns",
            "home:reviews",
            f"rv:w:{week_start_date(today)}",
            f"rv:dates:{week_start_date(today)}",
            f"rv:d:{today}",
            "home:export",
            "se:home",
            "nt:home",
            "nt:pause",
            "nt:pause:3",
            "home:today",
        ]:
            response = await feed(action, True)
            assert response.text, action
        assert "на паузе" in response.text
        for command in [
            "/today",
            "/record",
            "/month",
            "/patterns 90",
            "/habits",
            "/vitamins",
            "/settings",
        ]:
            assert (await feed(command)).text
    finally:
        for router in root.sub_routers:
            router._parent_router = None
        await dp.storage.close()
        await bot.session.close()
