"""Scheduler for morning intentions, daily check-ins, reminders, (v1.3) the
food focus, food checklist and Sunday weight prompts and (v1.3.1–v1.3.3) the
daily vitamin checklist.

Uses a repeating cron trigger **per user and per job kind** (never a
manually-enumerated job per calendar day — baseline section 38) evaluated in
that user's own timezone. Jobs are (re)built from the database on startup, so
the schedule automatically recovers after a restart. Business decisions (does
an entry or intent already exist?) are made through the service layer; this
module only decides *whether* to hand off to the notifier and never computes
statistics or writes entries.
"""

from __future__ import annotations

import logging
from datetime import time, timedelta

from aiogram import Bot
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session, sessionmaker

from app.bot import food_flow, notifications
from app.database.models import User
from app.database.repositories import UserRepository
from app.database.session import session_scope
from app.services import food_service, vitamin_service
from app.services import notification_service as alerts
from app.services.checkin_service import has_entry_today
from app.services.morning_service import get_intent, has_intent_today
from app.services.time_service import reflection_day, week_start_date

logger = logging.getLogger("app.scheduler")


class ReflectionScheduler:
    def __init__(self, session_factory: sessionmaker[Session], bot: Bot) -> None:
        self._session_factory = session_factory
        self._bot = bot
        self._scheduler = AsyncIOScheduler(timezone="UTC")

    # -- job bodies ---------------------------------------------------------
    async def _morning_job(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "morning"):
                return
            already_done = has_intent_today(session, user)
            chat_id = user.telegram_user_id
        if already_done:
            logger.info("Morning prompt skipped for user %s: intent exists today", user_pk)
            return
        await notifications.send_morning_prompt(self._bot, chat_id)

    async def _daily_job(self, user_pk: int) -> None:
        """The evening prompt asks for the first step the day still owes:
        outcomes are already partly saved whenever the user tapped and stopped,
        so the notifier (``evening_flow``) picks the right question. The job
        never creates FSM state — the buttons carry the target date instead."""
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "checkin"):
                return
            already_done = has_entry_today(session, user)
            chat_id = user.telegram_user_id
            target_date = reflection_day(user.timezone)
            intent = None if already_done else get_intent(session, user, target_date)
        if already_done:
            logger.info("Check-in skipped for user %s: entry exists today", user_pk)
            return
        await notifications.send_checkin_prompt(
            self._bot, chat_id, intent=intent, target_date=target_date
        )

    async def _reminder_job(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "reminder"):
                return
            day = reflection_day(user.timezone)
            already_done = has_entry_today(session, user)
            if alerts.has_snoozed(user, day):
                return
            chat_id = user.telegram_user_id
        if already_done:
            logger.info("Reminder skipped for user %s: entry exists today", user_pk)
            return
        await notifications.send_reminder(self._bot, chat_id, day)

    async def _snooze_job(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if user is None or not alerts.consume_snooze(user) or has_entry_today(session, user):
                return
            chat_id = user.telegram_user_id
        await notifications.send_reminder(self._bot, chat_id)

    # -- food reflection (v1.3) ---------------------------------------------
    async def _food_morning_job(self, user_pk: int) -> None:
        """Morning: first a nudge for yesterday's checklist if it was left open
        (only once the feature is in use, so the first day after the upgrade
        does not complain about a day that was never asked), then today's
        focus question unless it was already answered."""
        screens: list[tuple[food_flow.Screen, str]] = []
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "food_morning"):
                return
            chat_id = user.telegram_user_id
            today = reflection_day(user.timezone)
            yesterday = today - timedelta(days=1)
            prev = food_service.get_day(session, user, yesterday)
            if not food_service.is_completed(prev) and (
                prev is not None or food_service.has_completed_before(session, user, yesterday)
            ):
                screens.append(
                    (food_flow.checklist(user, prev, yesterday, today, stale=True), "reminder")
                )
            if not food_service.focus_answered(food_service.get_day(session, user, today)):
                frequent = food_service.frequent_focus(session, user, today)
                screens.append((food_flow.focus_prompt(user, today, frequent), "morning prompt"))
        if not screens:
            logger.info("Food morning skipped for user %s: nothing open", user_pk)
        for screen, kind in screens:
            await notifications.send_food_screen(self._bot, chat_id, screen, kind)

    async def _food_evening_job(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "food_evening"):
                return
            chat_id = user.telegram_user_id
            today = reflection_day(user.timezone)
            day = food_service.get_day(session, user, today)
            screen = (
                None
                if food_service.is_completed(day)
                else food_flow.checklist(user, day, today, today)
            )
        if screen is None:
            logger.info("Food evening skipped for user %s: day already submitted", user_pk)
            return
        await notifications.send_food_screen(self._bot, chat_id, screen, "evening prompt")

    async def _weight_job(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "weight"):
                return
            chat_id = user.telegram_user_id
            week = week_start_date(reflection_day(user.timezone))
            already = food_service.get_weight(session, user, week) is not None
        if already:
            logger.info("Weight prompt skipped for user %s: logged this week", user_pk)
            return
        await notifications.send_weight_prompt(self._bot, chat_id)

    # -- vitamins (v1.3.1 reminder, v1.3.2 ack, v1.3.3 granular checklist) ------
    async def _vitamin_reminder_job(self, user_pk: int) -> None:
        """One checklist per Reflection Day, showing the items still unconfirmed.

        A day is asked at most once: it is closed either by the three granular
        confirmations or, for the transition period right after the v1.3.3 deploy,
        by the legacy v1.3.2 generic acknowledgement — that user already answered
        the question production asked them, and asking again would be noise.
        Wall-clock only — the presence of a DailyEntry or FoodDay is irrelevant.
        Re-checks the DB flags at fire time, but a disabled user normally has no
        job at all (see ``sync_user``)."""
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if not alerts.allowed(user, "vitamins"):
                return
            chat_id = user.telegram_user_id
            target_date = reflection_day(user.timezone)
            legacy_answer = vitamin_service.is_taken(session, user, target_date)
            taken_items = vitamin_service.get_taken_items(session, user, target_date)
            items = vitamin_service.active_items(user)
            all_taken = len(taken_items) == len(items)
        if legacy_answer or all_taken:
            logger.info("Vitamin reminder skipped for user %s: already confirmed today", user_pk)
            return
        await notifications.send_vitamin_reminder(
            self._bot, chat_id, target_date, taken_items, items
        )

    # -- job management -----------------------------------------------------
    def _add_job(
        self, user: User, job_id: str, func, value: str, *, day_of_week: str | None = None
    ) -> None:
        hour, minute = _parse_hhmm(value)
        trigger = CronTrigger(
            day_of_week=day_of_week, hour=hour, minute=minute, timezone=user.timezone
        )
        self._scheduler.add_job(
            func,
            trigger=trigger,
            kwargs={"user_pk": user.id},
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )

    def _remove_job(self, job_id: str) -> None:
        # Safe when the job was never registered (e.g. first sync after disable).
        try:
            self._scheduler.remove_job(job_id)
        except JobLookupError:
            pass

    def sync_user(self, user: User) -> None:
        """(Re)register this user's repeating jobs. Safe to call repeatedly."""
        jobs = {
            "morning": self._morning_job,
            "checkin": self._daily_job,
            "reminder": self._reminder_job,
            "food_morning": self._food_morning_job,
            "food_evening": self._food_evening_job,
            "weight": self._weight_job,
            "vitamins": self._vitamin_reminder_job,
        }
        # Keep recurring jobs during a vacation: the handler checks the local
        # date when fired, so return from vacation needs no separate wakeup.
        for kind, job in jobs.items():
            job_id = f"{kind}:{user.id}"
            if alerts.enabled(user, kind):
                self._add_job(
                    user,
                    job_id,
                    job,
                    getattr(user, alerts.TIMES[kind]),
                    day_of_week="sun" if kind == "weight" else None,
                )
            else:
                self._remove_job(job_id)
        self.sync_snooze(user)

    def sync_snooze(self, user: User) -> None:
        job_id = f"snooze:{user.id}"
        when = alerts.pending(user)
        if when is None:
            self._remove_job(job_id)
            return
        self._scheduler.add_job(
            self._snooze_job,
            trigger="date",
            run_date=when,
            id=job_id,
            kwargs={"user_pk": user.id},
            replace_existing=True,
            misfire_grace_time=alerts.GRACE_SECONDS,
        )

    def reschedule_user(self, user_pk: int) -> None:
        with session_scope(self._session_factory) as session:
            user = session.get(User, user_pk)
            if user is not None:
                self.sync_user(user)

    def sync_all(self) -> None:
        with session_scope(self._session_factory) as session:
            for user in UserRepository(session).list_all():
                self.sync_user(user)

    def start(self) -> None:
        self.sync_all()
        self._scheduler.start()
        logger.info("Scheduler started")

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("Scheduler stopped")

    # exposed for tests
    @property
    def apscheduler(self) -> AsyncIOScheduler:
        return self._scheduler


def _parse_hhmm(value: str) -> tuple[int, int]:
    # Validate via the canonical parser, then coerce through datetime.time.
    hour, minute = [int(p) for p in value.split(":")]
    time(hour, minute)  # raises ValueError on out-of-range
    return hour, minute
