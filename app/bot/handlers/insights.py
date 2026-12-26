"""Compact monthly review and local 30/90-day comparisons, independent of FSM."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from statistics import mean

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.bot.handlers.review import _deliver
from app.bot.review_views import keyboard
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import insights_service as insights
from app.services import review_service
from app.services.auth_service import authorize
from app.services.insights_service import duration, number
from app.services.time_service import reflection_day

router = Router(name="insights")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())

MONTHS = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)
PAGE_SIZE = 3
BACK = ("‹ Обзоры", "home:reviews")
INVALID = "Выбери месяц из истории или открой /patterns 30 либо /patterns 90."


def _group_note() -> str:
    return (
        f"Средние из 5, от {insights.MIN_GROUP} дней с обеими записями в группе. "
        "По совпадениям нельзя установить причину."
    )


def _experiment(item: insights.Comparison) -> list[str]:
    if item.repeated is False:
        return ["", "В двух половинах периода разница не повторилась. Проверь ещё через неделю."]
    lines = ["", "💡 Что проверить"]
    if item.repeated:
        lines.append("Разница в ту же сторону видна и в первой, и во второй половине периода.")
    return [*lines, item.experiment]


def _patterns(data: insights.Window, page: int, trial: insights.Trial | None = None):
    periods = (data.end - data.start).days + 1
    results = insights.comparisons(data)
    if page < 0 or page > max(0, (len(results) - 1) // PAGE_SIZE):
        raise ValueError("invalid page")
    visible = results[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    lines = [
        f"🔎 Закономерности за {periods} дней",
        f"{data.start:%d.%m.%y} — {data.end:%d.%m.%y} · итогов {len(data.ratings)}",
    ]
    if trial and page == 0:
        lines = [trial.details, "", *lines]
    action = []
    for item in visible:
        lines.extend(["", f"{item.title} · {item.metric}", item.result()])
    if not results:
        lines += [
            "",
            "Пока мало сопоставимых дней.",
            (
                "Записывай сон утром и энергию вечером. Для привычек отмечай оба варианта "
                "«да» и «нет». Дни без ответа я пропускаю."
            ),
            f"Для сравнения нужно хотя бы по {insights.MIN_GROUP} дня в каждой группе.",
        ]
    else:
        if not trial:
            for item in visible:
                token = insights.offer(data, item)
                if token:
                    lines += _experiment(item)
                    action = [("Проверить за неделю", f"ins:try:{periods}:{token}")]
                    break
            else:
                if visible[0].gap >= insights.MIN_GAP:
                    lines += _experiment(visible[0])
                else:
                    lines += ["", "Здесь различия меньше половины балла. Понаблюдай ещё неделю."]
        lines += ["", _group_note()]
    nav = []
    if page:
        nav.append(("← Назад", f"ins:patterns:{periods}:{page - 1}"))
    if len(results) > (page + 1) * PAGE_SIZE:
        nav.append(("Ещё сравнения →", f"ins:patterns:{periods}:{page + 1}"))
    other = 90 if periods == 30 else 30
    rows = [
        [trial.action] if trial and page == 0 else action,
        nav,
        [(f"За {other} дней", f"ins:patterns:{other}"), ("Месяц", "ins:month")],
        [BACK],
    ]
    return "\n".join(lines), keyboard(rows)


def _averages(report: insights.Month) -> list[str]:
    current = report.data.ratings
    if not current:
        return ["Дневных оценок пока нет. Их можно записать через /checkin."]
    previous = report.previous
    compare = min(len(current), len(previous)) >= insights.MIN_GROUP
    lines = ["Средние оценки из 5"]
    for i, title in enumerate(("День", "Настроение", "Энергия")):
        avg = mean(s[i] for s in current.values())
        trend = ""
        if compare:
            before = mean(s[i] for s in previous.values())
            delta = round(avg - before, 1)
            trend = "  →" if not delta else f"  {delta:+.1f}".replace(".", ",")
        lines.append(f"{title}  {number(avg)}{trend}")
    if compare:
        lines.append(
            f"Сравнение с {report.prev_start:%d.%m} — {report.prev_end:%d.%m} "
            f"(итогов {len(previous)})"
        )
    return lines


def _highlights(report: insights.Month) -> list[str]:
    data = report.data
    lines = []
    if data.outcomes:
        counts = Counter(data.outcomes.values())
        answered = len(data.outcomes) - counts[None]
        lines.append(
            f"🎯 Главное дело · выполнено {counts['done']} из {answered}, "
            f"частично {counts['partial']}"
            if answered
            else "🎯 Утренние планы без итогов"
        )
    if data.sleep:
        minutes = round(mean(t for t, _ in data.sleep.values()))
        quality = mean(q for _, q in data.sleep.values())
        lines.append(
            f"🌙 Сон · {duration(minutes)} в среднем, качество {number(quality)}/5 "
            f"({len(data.sleep)} дн.)"
        )
    if data.food:
        avg = mean(mean(day.values()) for day in data.food.values())
        lines.append(f"🍽 Питание · в среднем {avg:.0%} правил соблюдено ({len(data.food)} дн.)")
    if report.vitamin_days:
        lines.append(f"💊 Дней с отметкой витаминов · {report.vitamin_days}")
    if report.weights:
        values = number(report.weights[0])
        if len(report.weights) > 1:
            values += " → " + number(report.weights[-1])
        lines.append(f"⚖️ Вес · {values} кг")
    habits = sorted(data.habits.items(), key=lambda h: -len(h[1]))
    if habits:
        lines += ["", "Привычки · «да» из всех ответов"]
        for (_, name), flags in habits[:3]:
            lines.append(f"• {name} — {sum(flags.values())}/{len(flags)}")
        if len(habits) > 3:
            lines.append(f"Ещё привычек с отметками · {len(habits) - 3}")
    return lines


def _month(report: insights.Month, first: date, today: date):
    data = report.data
    start, end = data.start, data.end
    lines = [
        f"🗓 {MONTHS[start.month - 1]} {start.year}",
        f"{start:%d.%m} — {end:%d.%m} · итогов {len(data.ratings)} из {end.day}",
        "",
        *_averages(report),
    ]
    highlights = _highlights(report)
    if highlights:
        lines += ["", *highlights]
    results = insights.comparisons(data)
    if results and results[0].gap >= insights.MIN_GAP:
        top = results[0]
        lines += [
            "",
            f"🔎 {top.title} · {top.metric}",
            top.result(),
            _group_note(),
            *_experiment(top),
        ]
    elif report.peak:
        lines += [
            "",
            f"Что запомнилось {report.peak:%d.%m}? Оценка дня {data.ratings[report.peak].day}/5.",
        ]
    else:
        lines += ["", "Начни с одной оценки дня и понаблюдай за энергией в течение недели."]
    nav = []
    if start > first:
        previous = start - timedelta(days=1)
        nav.append((f"← {MONTHS[previous.month - 1]}", f"ins:month:{previous:%Y-%m}"))
    if start < today.replace(day=1):
        nxt = end + timedelta(days=1)
        nav.append((f"{MONTHS[nxt.month - 1]} →", f"ins:month:{nxt:%Y-%m}"))
    actions = [("Закономерности", "ins:patterns")]
    if report.peak and data.ratings[report.peak].day >= 4:
        actions.append((f"День {report.peak:%d.%m}", f"rv:d:{report.peak}"))
    return "\n".join(lines), keyboard([nav, actions, [BACK]])


def _view(telegram_id: int, kind: str, value: str = "", page: int = 0):
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, telegram_id)
        today = reflection_day(user.timezone)
        if kind == "patterns":
            if value not in ("", "30", "90"):
                raise ValueError("unknown period")
            data = insights.recent(session, user, today, int(value or 30))
            return _patterns(data, page, insights.experiment(session, user, today))
        if kind != "month" or page:
            raise ValueError("unknown action")
        first = review_service.earliest_date(session, user, today).replace(day=1)
        start = date.fromisoformat(value + "-01") if value else today.replace(day=1)
        if value and value != start.strftime("%Y-%m"):
            raise ValueError("invalid month")
        review_service.validate_date(start, today, first)
        return _month(insights.month(session, user, today, start), first, today)


@router.message(Command("month", "patterns"))
async def report_command(message: Message, command: CommandObject) -> None:
    try:
        view = _view(message.from_user.id, command.command, (command.args or "").strip())
    except (ValueError, OverflowError):
        await message.answer(INVALID)
        return
    await _deliver(message, *view)


def _change_experiment(telegram_id: int, parts: list[str]):
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, telegram_id)
        today = reflection_day(user.timezone)
        if parts[1] == "try" and len(parts) == 4:
            data = insights.recent(session, user, today, int(parts[2]))
            insights.start_experiment(user, data, parts[3])
        elif parts[1] == "close" and len(parts) == 3:
            insights.close_experiment(user, parts[2])
            data = insights.recent(session, user, today, 30)
        else:
            raise insights.StaleExperiment
        return _patterns(data, 0, insights.experiment(session, user, today))


@router.callback_query(F.data.startswith("ins:"))
async def browse(cb: CallbackQuery) -> None:
    if not cb.message:
        await cb.answer()
        return
    parts = (cb.data or "").split(":")
    try:
        if parts[1] in ("try", "close"):
            view = _change_experiment(cb.from_user.id, parts)
        else:
            if len(parts) > 4 or (len(parts) == 4 and parts[1] != "patterns"):
                raise ValueError("unknown action")
            value = parts[2] if len(parts) > 2 else ""
            page = int(parts[3]) if len(parts) == 4 else 0
            view = _view(cb.from_user.id, parts[1], value, page)
    except insights.StaleExperiment:
        await cb.answer("Наблюдение изменилось. Открой /patterns заново.", show_alert=True)
        return
    except (ValueError, OverflowError):
        await cb.answer(INVALID, show_alert=True)
        return
    await cb.answer()
    await _deliver(cb.message, *view, edit=True)
