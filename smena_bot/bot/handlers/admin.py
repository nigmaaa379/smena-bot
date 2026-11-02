"""Администрирование: проверка работодателей, блокировки, статистика."""
from __future__ import annotations

import logging
import re
from typing import Awaitable, Callable
from html import escape as h

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import messages
from ...models import User
from ...services.accounts import ACCOUNT_ID_BASE
from ...services.container import Services
from ...services.errors import DomainError

log = logging.getLogger(__name__)


class AdminCb(CallbackData, prefix="adm"):
    action: str  # verify | reject
    user_id: int


def is_admin(services: Services, user_id: int) -> bool:
    return user_id in services.settings.admin_ids


def employer_card(user: User, company=None) -> str:
    text = (
        f"🏢 <b>{h(user.company_name or '')}</b>\n"
        f"ИНН: <code>{user.inn}</code>\n"
        f"Контакт: {h(user.full_name)}, {user.phone}\n"
        f"Город: {user.city} ({user.region})\n"
        f"ID: <code>{user.id}</code>"
    )
    if company is None:
        return text + "\n\n⚠️ Реквизиты не заполнены — подтвердить пока нельзя."
    from ...services.companies import SIGNATORY_BASES

    source = "✅ сверено с ЕГРЮЛ/ЕГРИП" if company.source == "registry" else "✍️ введено вручную — сверьте"
    kpp = f", КПП {company.kpp}" if company.kpp else ""
    doc = f" № {h(company.signatory_doc)}" if company.signatory_doc else ""
    return text + (
        f"\n\n<b>{h(company.full_name)}</b>\n"
        f"ОГРН{'ИП' if company.legal_form == 'ip' else ''} {company.ogrn}{kpp}\n"
        f"Адрес: {h(company.legal_address or '—')}\n"
        f"Подписант: {h(company.signatory_name)}, {h(company.signatory_position)} "
        f"({SIGNATORY_BASES.get(company.signatory_basis, '')}{doc})\n"
        f"Банк: {h(company.bank_name)}, БИК {company.bik}\n"
        f"Р/с {company.account}, к/с {company.corr_account}\n"
        f"Документы: {h(company.doc_email)}\n"
        f"Данные: {source}"
    )


def verify_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=AdminCb(action="verify", user_id=user_id).pack()),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=AdminCb(action="reject", user_id=user_id).pack()),
    ]])


ChatResolver = Callable[[int], Awaitable[int | None]]
_chat_resolver: ChatResolver | None = None


def set_chat_resolver(resolver: ChatResolver | None) -> None:
    """Аккаунты, созданные не в Telegram, получают сообщения в привязанный Telegram (если он есть)."""
    global _chat_resolver
    _chat_resolver = resolver


Pusher = Callable[[int, str], Awaitable[int]]
_pusher: Pusher | None = None


def set_pusher(pusher: Pusher | None) -> None:
    """Каждое уведомление дублируется пушем в приложения пользователя (если он их установил)."""
    global _pusher
    _pusher = pusher


async def safe_send(bot: Bot, chat_id: int, text: str, **kwargs) -> bool:
    """Отправка уведомления, которая не роняет обработку, если пользователь заблокировал бота.

    `chat_id` — id аккаунта: для аккаунтов из Telegram он и есть чат, для остальных — ищем привязку.
    Пуш в приложения уходит всегда — так уведомления получают и аккаунты без Telegram.
    `True` — сообщение доставлено хотя бы одним способом."""
    pushed = await _push(chat_id, text)
    if chat_id >= ACCOUNT_ID_BASE:
        chat_id = await _chat_resolver(chat_id) if _chat_resolver else None
        if chat_id is None:
            return pushed
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except TelegramAPIError as err:
        log.warning("send to %s failed: %s", chat_id, err)
        return pushed


async def _push(account_id: int, text: str) -> bool:
    if _pusher is None:
        return False
    try:
        return await _pusher(account_id, text) > 0
    except Exception:
        log.exception("push to %s failed", account_id)
        return False


async def notify_admins_new_employer(bot: Bot, services: Services, user: User) -> None:
    company = await services.companies.get(user.id)
    for admin_id in services.settings.admin_ids:
        await safe_send(bot, admin_id, "🆕 Новая компания на проверку\n\n" + employer_card(user, company),
                        reply_markup=verify_kb(user.id))


async def admin_decision(call: CallbackQuery, callback_data: AdminCb, services: Services) -> None:
    if not is_admin(services, call.from_user.id):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    try:
        if callback_data.action == "verify":
            user = await services.users.verify_employer(callback_data.user_id)
            await safe_send(call.bot, user.id, messages.EMPLOYER_APPROVED)
            verdict = "✅ Подтверждена"
        else:
            user = await services.users.set_blocked(callback_data.user_id, True)
            await safe_send(call.bot, user.id, messages.EMPLOYER_REJECTED)
            verdict = "❌ Отклонена"
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.message.edit_text(employer_card(user, await services.companies.get(user.id)) + f"\n\n{verdict}")
    await call.answer()


async def pending_employers(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    employers = await services.users.list_unverified_employers()
    if not employers:
        await message.answer("Заявок на проверку нет.")
        return
    for user in employers:
        await message.answer(employer_card(user, await services.companies.get(user.id)),
                             reply_markup=verify_kb(user.id))


async def block_user(message: Message, command: CommandObject, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    if not command.args or not command.args.strip().isdigit():
        await message.answer(f"Использование: /{command.command} <telegram_id>")
        return
    blocked = command.command == "block"
    try:
        user = await services.users.set_blocked(int(command.args.strip()), blocked)
    except DomainError as err:
        await message.answer(err.message)
        return
    await message.answer(f"{'🚫 Заблокирован' if blocked else '✅ Разблокирован'}: {h(user.display_name)} ({user.id})")


ADMIN_HELP = (
    "<b>Команды администратора</b>\n"
    "/pending — компании на проверке\n"
    "/payouts — начисления к выплате, отметка «выплачено»\n"
    "/payouts_csv — реестр выплат в CSV\n"
    "/stats — статистика сервиса\n"
    "/block &lt;id&gt;, /unblock &lt;id&gt; — блокировка пользователя\n"
    "/control — Центр контроля: открытые проблемы и метрики (/control run — проверить сейчас)"
)


async def admin_help(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    await message.answer(ADMIN_HELP)


def stats_text(s) -> str:
    from ..texts import fmt_money

    b = s.bookings_30d
    fill = f"{s.fill_rate}%" if s.fill_rate is not None else "—"
    regions = ", ".join(f"{h(r)}: {n}" for r, n in s.workers_by_region.items()) or "—"
    return (
        "📊 <b>Статистика</b>\n\n"
        f"🙋 Исполнителей: {s.workers} ({regions})\n"
        f"🏢 Компаний: {s.employers}, на проверке: {s.employers_pending}\n"
        f"🚫 Заблокировано: {s.blocked}\n"
        f"📋 Открытых смен: {s.open_shifts}\n\n"
        "<b>Записи за 30 дней</b>\n"
        f"Всего: {sum(b.values())}, выполнено: {b.get('completed', 0)}, невыходов: {b.get('no_show', 0)}, "
        f"поздних отмен: {b.get('late_cancel', 0)}\n"
        f"Выходимость: {fill}\n\n"
        f"💸 К выплате: {fmt_money(s.payouts_pending)}\n"
        f"✅ Выплачено за 30 дней: {fmt_money(s.payouts_paid_30d)}"
    )


async def admin_stats(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    await message.answer(stats_text(await services.stats.overview()))


CONTROL_TOP = 10
CONTROL_KPIS = ("fill_rate", "no_show_rate", "gmv", "commission", "leak_rate", "employer_churn")


def control_text(summary: dict, findings: list[dict], kpis: list[dict], *, total: int, base_url: str,
                 last_run: dict | None) -> str:
    from ..texts import fmt_money

    icons = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
    s = summary["by_severity"]
    lines = ["🛡 <b>Центр контроля</b>",
             f"Открыто: {summary['open']} — 🔴 {s['critical']} · 🟠 {s['warning']} · 🔵 {s['info']}"]
    if last_run:
        failed = f" (сбой: {h(', '.join(last_run['failed']))})" if last_run["failed"] else ""
        lines.append(f"Последняя проверка: {h(last_run['finished_at'][:16].replace('T', ' '))}{failed}")
    if findings:
        lines.append("")
        for f in findings:
            lines.append(f"{icons.get(f['severity'], '•')} <b>{h(f['title'])}</b> — {h(f['action'])}")
        if total > len(findings):
            lines.append(f"…и ещё {total - len(findings)}")
    else:
        lines.append("\nКритичных проблем и предупреждений нет ✅")
    shown = [k for k in kpis if k["key"] in CONTROL_KPIS and k["value"] is not None]
    if shown:
        lines.append("\n<b>Метрики за 30 дней</b>")
        for k in shown:
            mark = "✅" if k["ok"] is True else "⚠️" if k["ok"] is False else "▫️"
            value = fmt_money(k["value"]) if k["unit"] == "₽" else f"{k['value']}{k['unit'] and ' ' + k['unit']}"
            lines.append(f"{mark} {h(k['title'])}: {h(value)}")
    if base_url:
        lines.append(f"\nВеб-панель: {h(base_url.rstrip('/'))}/admin")
    return "\n".join(lines)


async def admin_control(message: Message, command: CommandObject, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    control = services.control
    if (command.args or "").strip().lower() == "run":
        report = await control.run()
        failed = f", сбой: {', '.join(report.failed)}" if report.failed else ""
        await message.answer(f"🔍 Проверка завершена: новых {report.new}, решилось {report.resolved}{h(failed)}.")
    critical, total_c = await control.list_findings(status="open", severity="critical", limit=CONTROL_TOP)
    warning, total_w = await control.list_findings(status="open", severity="warning",
                                                   limit=max(1, CONTROL_TOP - len(critical)))
    findings = (critical + warning)[:CONTROL_TOP]
    await message.answer(control_text(await control.summary(), findings, await control.kpis(),
                                      total=total_c + total_w, base_url=services.settings.public_url,
                                      last_run=await control.last_run()),
                         disable_web_page_preview=True)


SUPPORT_REF = re.compile(r"^" + re.escape(messages.SUPPORT_HEADER) + r"(\d{1,10})\b")


def support_ticket_ref(message: Message, services: Services) -> dict | bool:
    """Фильтр: администратор ответил (reply) на пересланное ботом обращение — вернуть его номер."""
    reply = message.reply_to_message
    if (message.from_user is None or not is_admin(services, message.from_user.id) or reply is None
            or not message.text or message.text.startswith("/")):
        return False
    match = SUPPORT_REF.match(reply.text or "")
    return {"ticket_id": int(match.group(1))} if match else False


async def support_answer(message: Message, services: Services, ticket_id: int) -> None:
    try:
        ticket = await services.support.reply_as_support(message.from_user.id, ticket_id, message.text,
                                                         channel="telegram")
    except DomainError as err:
        await message.answer(f"Не отправлено: {h(err.message)}")
        return
    await safe_send(message.bot, ticket.user_id, messages.support_reply(ticket, ticket.messages[-1]))
    await message.answer(f"✅ Ответ по обращению №{ticket.id} отправлен пользователю.")


def create_router() -> Router:
    router = Router(name="admin")
    router.message.register(support_answer, support_ticket_ref)
    router.callback_query.register(admin_decision, AdminCb.filter())
    router.message.register(pending_employers, Command("pending"))
    router.message.register(block_user, Command("block", "unblock"))
    router.message.register(admin_help, Command("admin"))
    router.message.register(admin_stats, Command("stats"))
    router.message.register(admin_control, Command("control"))
    return router
