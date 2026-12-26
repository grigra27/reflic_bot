"""Local, descriptive diary comparisons. No free text or external model calls."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, timedelta
from hashlib import sha256
from statistics import mean
from typing import NamedTuple
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bot.texts import food_rule_label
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
from app.services.habit_service import duration_text as duration
from app.services.morning_service import OUTCOME_DONE, OUTCOMES

MIN_GROUP = 4
# Avoid suggesting an experiment based on a rounding difference.
MIN_GAP = 0.5
DAY = timedelta(days=1)


class Scores(NamedTuple):
    day: int
    mood: int
    energy: int


@dataclass
class Window:
    start: date
    end: date
    ratings: dict[date, Scores]
    outcomes: dict[date, str | None]
    food: dict[date, dict[str, bool]]
    sleep: dict[date, tuple[int, int]]
    habits: dict[tuple[int, str], dict[date, bool]] = field(default_factory=dict)
    uid: int | None = None


def _ratings(session: Session, uid: int, start: date, end: date) -> dict[date, Scores]:
    entries = session.execute(
        select(
            DailyEntry.entry_date,
            DailyEntry.day_score,
            DailyEntry.mood_score,
            DailyEntry.energy_score,
        ).where(DailyEntry.user_id == uid, DailyEntry.entry_date.between(start, end))
    )
    return {d: Scores(day, mood, energy) for d, day, mood, energy in entries}


def _window(session: Session, user: User, start: date, end: date) -> Window:
    uid = user.id
    outcomes = session.execute(
        select(MorningIntent.intention_date, MorningIntent.main_outcome).where(
            MorningIntent.user_id == uid, MorningIntent.intention_date.between(start, end)
        )
    )
    # A draft, even one with stored rules, has no confirmed outcome.
    food: dict[date, dict[str, bool]] = {}
    for d, code, kept in session.execute(
        select(FoodDay.food_date, FoodRuleResult.rule_code, FoodRuleResult.kept)
        .join(FoodRuleResult)
        .where(
            FoodDay.user_id == uid,
            FoodDay.food_date.between(start, end),
            FoodDay.completed_at.is_not(None),
        )
        .order_by(FoodRuleResult.rule_code)
    ):
        food.setdefault(d, {})[code] = kept
    sleep = session.execute(
        select(SleepLog.sleep_date, SleepLog.minutes, SleepLog.quality).where(
            SleepLog.user_id == uid, SleepLog.sleep_date.between(start, end)
        )
    )
    data = Window(
        start,
        end,
        _ratings(session, uid, start, end),
        {d: v for d, v in outcomes},
        food,
        {d: (mins, q) for d, mins, q in sleep},
        uid=uid,
    )
    # The habit ID distinguishes an archived item from a new one with the same name.
    for hid, name, d, done in session.execute(
        select(Habit.id, Habit.name, HabitLog.habit_date, HabitLog.done)
        .join(HabitLog)
        .where(
            Habit.user_id == uid, HabitLog.user_id == uid, HabitLog.habit_date.between(start, end)
        )
        .order_by(Habit.id)
    ):
        data.habits.setdefault((hid, name), {})[d] = done
    return data


@dataclass(frozen=True)
class Comparison:
    key: str
    title: str
    metric: str
    labels: tuple[str, str]
    means: tuple[float, float]
    counts: tuple[int, int]
    experiment: str
    repeated: bool | None

    @property
    def gap(self) -> float:
        return abs(self.means[0] - self.means[1])

    def result(self) -> str:
        return " · ".join(
            f"{label} — {number(avg)} ({count} дн.)"
            for label, avg, count in zip(self.labels, self.means, self.counts, strict=True)
        )


def number(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _cutoff(values: dict[date, int]) -> int | None:
    # The most balanced split at observed values, without splitting ties.
    # Only the factor itself determines this cut, never the outcome.
    ordered = sorted(values.values())
    cuts = [
        i for i in range(MIN_GROUP, len(ordered) - MIN_GROUP + 1) if ordered[i - 1] != ordered[i]
    ]
    if not cuts:
        return None
    i = min(cuts, key=lambda i: abs(i * 2 - len(ordered)))
    return ordered[i]


class Factor(NamedTuple):
    title: str
    labels: tuple[str, str]
    flags: dict[date, bool]
    advice: str


def _shares(data: Window) -> dict[date, int]:
    return {d: round(mean(rules.values()) * 100) for d, rules in data.food.items()}


def _factor(data: Window, key: str) -> Factor:
    """Identical grouping for the discovery period and a prospective follow-up."""
    kind, _, value = key.partition(":")
    if kind == "habit":
        for (hid, name), marks in data.habits.items():
            if hid == int(value):
                return Factor(
                    f"«{name}»",
                    ("да", "нет"),
                    marks,
                    "Отмечай «да» или «нет» в /habits и энергию в /checkin.",
                )
        raise ValueError("unknown habit")
    if kind == "quality":
        return Factor(
            "Качество сна",
            ("сон на 4–5", "на 1–3"),
            {d: q >= 4 for d, (_, q) in data.sleep.items()},
            "Оцени сон утром в /sleep и энергию вечером в /checkin.",
        )
    if kind == "sleep":
        split = int(value)
        return Factor(
            "Длительность сна",
            (f"от {duration(split)}", "меньше"),
            {d: mins >= split for d, (mins, _) in data.sleep.items()},
            "Запиши длительность сна в /sleep и энергию вечером в /checkin.",
        )
    if kind == "focus":
        return Factor(
            "Главное дело",
            ("сделано", "частично или нет"),
            {d: v == OUTCOME_DONE for d, v in data.outcomes.items() if v in OUTCOMES},
            "Выбери одно дело в /morning. Отметь результат и оценку дня в /checkin.",
        )
    if kind == "food":
        cutoff = int(value)
        return Factor(
            "Доля соблюдённых правил питания",
            (f"от {cutoff}%", f"ниже {cutoff}%"),
            {d: share >= cutoff for d, share in _shares(data).items()},
            "Заполни итог питания в /food и оцени энергию в /checkin.",
        )
    if kind == "rule":
        return Factor(
            f"Правило «{food_rule_label(value)}»",
            ("соблюдал", "нарушал"),
            {d: rules[value] for d, rules in data.food.items() if value in rules},
            "Отметь правило в /food, подтверди итог и запиши энергию в /checkin.",
        )
    if kind == "weekday":
        return Factor(
            "Дни недели",
            ("сб–вс", "пн–пт"),
            {d: d.weekday() >= 5 for d in data.ratings},
            "Оцени энергию в /checkin и в будни, и в выходные.",
        )
    raise ValueError("unknown comparison")


def _keys(data: Window):
    for hid, _ in data.habits:
        yield f"habit:{hid}"
    yield "quality"
    split = _cutoff({d: mins for d, (mins, _) in data.sleep.items() if d in data.ratings})
    if split is not None:
        yield f"sleep:{split}"
    yield "focus"
    cutoff = _cutoff({d: v for d, v in _shares(data).items() if d in data.ratings})
    if cutoff is not None:
        yield f"food:{cutoff}"
    for code in sorted({k for rules in data.food.values() for k in rules}):
        if sum(code in rules for rules in data.food.values()) * 2 >= len(data.food):
            yield f"rule:{code}"
    yield "weekday"


def _metric(key: str) -> str:
    return "оценка дня" if key == "focus" else "энергия"


def _groups(data: Window, key: str, factor: Factor):
    halves = (([], []), ([], []))
    middle = data.start + (data.end - data.start) // 2
    for d, flag in factor.flags.items():
        if d in data.ratings:
            halves[int(d > middle)][0 if flag else 1].append(
                data.ratings[d].day if key == "focus" else data.ratings[d].energy
            )
    a, b = (x + y for x, y in zip(*halves, strict=True))
    return a, b, halves


def comparisons(data: Window) -> list[Comparison]:
    """Use a prespecified score per factor and only observed, same-day pairs."""
    results = []
    for key in _keys(data):
        f = _factor(data, key)
        a, b, halves = _groups(data, key, f)
        if min(len(a), len(b)) < MIN_GROUP:
            continue
        repeated = None
        if all(len(g) >= MIN_GROUP for half in halves for g in half):
            repeated = all((mean(x) - mean(y)) * (mean(a) - mean(b)) > 0 for x, y in halves)
        results.append(
            Comparison(
                key,
                f.title,
                _metric(key),
                f.labels,
                (mean(a), mean(b)),
                (len(a), len(b)),
                f"{f.title} · {f.advice} Через неделю сравним группы ещё раз.",
                repeated,
            )
        )
    # A contrast that recurs in both halves takes priority over a larger
    # unreplicated contrast, but a tiny difference never wins on this alone.
    return sorted(
        results,
        key=lambda r: (
            not (r.repeated is True and r.gap >= MIN_GAP),
            -r.gap,
            -min(r.counts),
        ),
    )


def offer(data: Window, item: Comparison) -> str | None:
    if item.gap < MIN_GAP or item.repeated is False:
        return None
    # Pin the exact observed contrast, never a rank which can move on the next edit.
    fields = (data.uid, data.start, data.end, item.key, item.means, item.counts, item.repeated)
    return sha256(repr(fields).encode()).hexdigest()[:20]


class StaleExperiment(ValueError):
    pass


def start_experiment(user: User, data: Window, token: str) -> None:
    if not user.active_experiment and user.id == data.uid:
        for item in comparisons(data):
            if token and token == offer(data, item):
                user.active_experiment = {
                    "id": uuid4().hex[:16],
                    "key": item.key,
                    "start": (data.end + DAY).isoformat(),
                    "days": (data.end - data.start).days + 1,
                    "means": list(item.means),
                    "counts": list(item.counts),
                }
                return
    raise StaleExperiment


def close_experiment(user: User, token: str) -> None:
    if not user.active_experiment or user.active_experiment["id"] != token:
        raise StaleExperiment
    user.active_experiment = None


class Trial(NamedTuple):
    hint: str
    details: str
    action: tuple[str, str]


def experiment(session: Session, user: User, today: date) -> Trial | None:
    config = user.active_experiment
    if not config:
        return None
    start = date.fromisoformat(config["start"])
    end = start + DAY * 6
    key = config["key"]
    data = _window(session, user, start, min(today, end))
    if key.startswith("habit:"):
        hid = int(key.split(":")[1])
        name = session.scalar(select(Habit.name).where(Habit.id == hid, Habit.user_id == user.id))
        data.habits.setdefault((hid, name or "Привычка"), {})
    factor = _factor(data, key)
    a, b, _ = _groups(data, key, factor)
    paired = len(a) + len(b)
    finished = today > end or (today == end and paired == 7)
    lines = [
        f"🧪 {factor.title} · {_metric(key)} · {start:%d.%m}–{end:%d.%m}",
        f"Исходные средние за {config['days']} дней",
        " · ".join(
            f"{label} — {number(avg)} ({n} дн.)"
            for label, avg, n in zip(factor.labels, config["means"], config["counts"], strict=True)
        ),
    ]
    if finished:
        hint = f"Опыт «{factor.title.strip('«»')}» завершён. Результат в /patterns."
        lines.extend(["", f"Итог недели · заполнено {paired}/7"])
        lines.append(
            " · ".join(
                f"{label} — {number(mean(g)) if g else 'нет данных'} ({len(g)} дн.)"
                for label, g in zip(factor.labels, (a, b), strict=True)
            )
        )
        if paired < 5 or min(len(a), len(b)) < 2:
            lines.append(
                "Мало данных. Нужны обе отметки хотя бы за 5 дней и минимум по 2 дня в каждой группе."
            )
        else:
            delta = mean(a) - mean(b)
            previous = config["means"][0] - config["means"][1]
            if abs(delta) < MIN_GAP:
                lines.append("На этой неделе разница меньше половины балла.")
            elif delta * previous > 0:
                lines.append("На этой неделе разница повторилась в ту же сторону.")
            else:
                lines.append("На этой неделе разница в обратную сторону.")
            lines.append("За одну неделю нельзя установить причину.")
    else:
        status = "Начинаем завтра" if today < start else f"День {(today - start).days + 1}/7"
        progress = f"{status} · заполнено {paired}/7"
        hint = f"{progress} · {factor.title}. {factor.advice}"
        lines.extend(
            ["", progress, factor.advice, "Подведём итог в /patterns без новых уведомлений."]
        )
    button = "Завершить" if finished else "Отменить опыт"
    return Trial(hint, "\n".join(lines), (button, "ins:close:" + config["id"]))


def recent(session: Session, user: User, today: date, days: int) -> Window:
    if days not in (30, 90):
        raise ValueError("unsupported interval")
    return _window(session, user, today - DAY * (days - 1), today)


def today_hint(session: Session, user: User, today: date) -> str | None:
    """One plain-text observation, with denominators. Omit small contrasts."""
    if trial := experiment(session, user, today):
        return trial.hint
    for item in comparisons(recent(session, user, today, 30)):
        if item.gap >= MIN_GAP and item.repeated is not False:
            return f"За 30 дней · {item.title} · {item.metric} из 5 · {item.result()}"
    return None


@dataclass
class Month:
    data: Window
    prev_start: date
    prev_end: date
    previous: dict[date, Scores]
    vitamin_days: int
    weights: list[float]

    @property
    def peak(self) -> date | None:
        if not self.data.ratings:
            return None
        return max(self.data.ratings, key=lambda d: (self.data.ratings[d].day, d))


def month(session: Session, user: User, today: date, start: date) -> Month:
    if start.day != 1 or start > today:
        raise ValueError("invalid month")
    last = start.replace(day=monthrange(start.year, start.month)[1])
    end = min(today, last)
    prev_last = start - DAY
    prev_start = prev_last.replace(day=1)
    # Compare full months to full months. For an open month stop at the same
    # ordinal date in the previous month, or its last day if shorter.
    prev_end = prev_last if end == last else prev_last.replace(day=min(end.day, prev_last.day))
    vitamins = set()
    for model in (VitaminIntake, VitaminLog):
        vitamins.update(
            session.scalars(
                select(model.vitamin_date)
                .where(model.user_id == user.id, model.vitamin_date.between(start, end))
                .distinct()
            )
        )
    weights = list(
        session.scalars(
            select(WeightLog.weight_kg)
            .where(WeightLog.user_id == user.id, WeightLog.logged_date.between(start, end))
            .order_by(WeightLog.logged_date)
        )
    )
    return Month(
        _window(session, user, start, end),
        prev_start,
        prev_end,
        _ratings(session, user.id, prev_start, prev_end),
        len(vitamins),
        weights,
    )
