"""Scoped CSV and complete diary ZIP exports sent to the requesting private chat."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from app.bot import keyboards, texts
from app.bot.deps import AuthorizedFilter, PrivateChatFilter
from app.database.session import session_scope
from app.runtime import get_runtime
from app.services import export_service
from app.services.auth_service import authorize
from app.services.time_service import reflection_day

router = Router(name="export")
router.message.filter(AuthorizedFilter(), PrivateChatFilter())
router.callback_query.filter(AuthorizedFilter(), PrivateChatFilter())


@router.message(Command("export"))
@router.message(F.text == keyboards.reply.BTN_EXPORT)
async def cmd_export(message: Message) -> None:
    await message.answer(texts.EXPORT_PROMPT, reply_markup=keyboards.export_keyboard())


@router.callback_query(F.data.startswith("ex:"))
async def cb_export(cb: CallbackQuery) -> None:
    scope = (cb.data or "").removeprefix("ex:")
    if scope not in (*export_service.SCOPES, "full"):
        await cb.answer("Открой /export и выбери период заново.", show_alert=True)
        return
    await cb.answer()
    if cb.message is None:
        return
    runtime = get_runtime()
    with session_scope(runtime.session_factory) as session:
        user = authorize(session, runtime.settings, cb.from_user.id)
        # Scope boundaries, year scope, future exclusion and the filename all
        # key off the Reflection Day (v1.1.1): before 05:00 local the new
        # calendar date is not yet a new day of data.
        today = reflection_day(user.timezone)
        if scope == "full":
            filename, data = export_service.export_user_zip(session, user, today=today)
            caption = "Твой дневник за всё время. В архиве таблицы CSV, сохранённые ИИ-обзоры и пояснения."
        else:
            filename, data = export_service.export_user_csv(session, user, scope=scope, today=today)
            caption = "Твои данные в CSV (UTF-8)."

    if scope != "full":
        await cb.message.answer("Готовлю файл…")
    await cb.message.answer_document(
        document=BufferedInputFile(data, filename=filename),
        caption=caption,
    )
