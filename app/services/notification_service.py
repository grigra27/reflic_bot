"""Per-user notification preferences. NULL keeps the original schedule.

A vacation lasts through local calendar dates, so a return date is independent
of the 05:00 diary cutoff. Snoozes belong to a specific diary day instead.
"""

from datetime import UTC, date, datetime, timedelta

from app.database.models import User
from app.services.time_service import reflection_day, user_today

# Key matches the scheduler job ID prefix. Keep existing user times unchanged.
TIMES = {
    "morning": "morning_time",
    "food_morning": "food_morning_time",
    "weight": "weight_time",
    "checkin": "checkin_time",
    "vitamins": "vitamin_reminder_time",
    "food_evening": "food_evening_time",
    "reminder": "reminder_time",
}
PAUSES = (0, 1, 3, 7, 14)
SNOOZE_MINUTES = 30
GRACE_SECONDS = 300


def enabled(user: User, kind: str) -> bool:
    if kind == "vitamins":
        return user.vitamin_reminder_enabled
    return kind in TIMES and kind not in (user.notification_preferences or {}).get("disabled", [])


def set_enabled(user: User, kind: str, value: bool) -> None:
    if kind not in TIMES:
        raise ValueError("Unknown notification")
    if kind == "vitamins":
        user.vitamin_reminder_enabled = value
        return
    prefs = dict(user.notification_preferences or {})
    disabled = set(prefs.get("disabled", []))
    if value:
        disabled.discard(kind)
    else:
        disabled.add(kind)
        if kind == "reminder":
            prefs.pop("snooze_due", None)
    prefs["disabled"] = sorted(disabled)
    user.notification_preferences = prefs


def set_pause(user: User, days: int, *, now: datetime | None = None) -> None:
    if days not in PAUSES:
        raise ValueError("Unknown pause length")
    prefs = dict(user.notification_preferences or {})
    if days:
        prefs["resume"] = (user_today(user.timezone, now) + timedelta(days=days)).isoformat()
        prefs.pop("snooze_due", None)
    else:
        prefs.pop("resume", None)
    user.notification_preferences = prefs


def paused_until(user: User, now: datetime | None = None) -> date | None:
    value = (user.notification_preferences or {}).get("resume")
    if value:
        day = date.fromisoformat(value)
        if day > user_today(user.timezone, now):
            return day
    return None


def pause_label(user: User) -> str:
    day = paused_until(user)
    return f"⏸ Уведомления на паузе до {day:%d.%m.%Y}" if day else ""


def allowed(user: User | None, kind: str, now: datetime | None = None) -> bool:
    return bool(user and user.is_active and enabled(user, kind) and not paused_until(user, now))


def has_snoozed(user: User, day: date) -> bool:
    return (user.notification_preferences or {}).get("snooze_day") == day.isoformat()


def snooze(user: User, day: date, *, now: datetime | None = None) -> datetime | None:
    """Accept at most one deferral per diary day, never extending into tomorrow."""
    now = now or datetime.now(UTC)
    due = now + timedelta(minutes=SNOOZE_MINUTES)
    if (
        not allowed(user, "reminder", now)
        or has_snoozed(user, day)
        or reflection_day(user.timezone, now) != day
        or reflection_day(user.timezone, due) != day
    ):
        return None
    user.notification_preferences = {
        **(user.notification_preferences or {}),
        "snooze_day": day.isoformat(),
        "snooze_due": due.isoformat(),
    }
    return due


def pending(user: User, *, now: datetime | None = None) -> datetime | None:
    now = now or datetime.now(UTC)
    due = (user.notification_preferences or {}).get("snooze_due")
    if (
        due
        and allowed(user, "reminder", now)
        and has_snoozed(user, reflection_day(user.timezone, now))
    ):
        when = datetime.fromisoformat(due)
        if when >= now - timedelta(seconds=GRACE_SECONDS):
            return when
    return None


def consume_snooze(user: User, *, now: datetime | None = None) -> bool:
    """Mark delivered before network I/O so rescheduling cannot replay it."""
    now = now or datetime.now(UTC)
    due = pending(user, now=now)
    if not due or due > now:
        return False
    prefs = dict(user.notification_preferences or {})
    del prefs["snooze_due"]
    user.notification_preferences = prefs
    return True
