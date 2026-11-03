"""Бизнес-модель в боте: /tariff — тариф компании, /team — своя команда и перевод в штат,
приглашение по ссылке t.me/<бот>?start=team_<код>, уровень исполнителя и мгновенные выплаты."""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...services import pricing
from ...services.container import Services
from ...services.errors import DomainError
from .. import messages
from ..texts import fmt_money, h
from .admin import safe_send

log = logging.getLogger(__name__)

TEAM_ARGS = r"^team_[A-Za-z0-9]{4,16}$"


class TariffCb(CallbackData, prefix="tf"):
    code: str
    points: int = 1
    confirm: bool = False


class TeamCb(CallbackData, prefix="tm"):
    action: str          # code | remove | hire | cancel | leave
    id: int = 0


class HireCb(CallbackData, prefix="hr"):
    id: int
    accept: bool


def hire_offer_kb(transfer_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Согласен", callback_data=HireCb(id=transfer_id, accept=True).pack()),
        InlineKeyboardButton(text="Отказаться", callback_data=HireCb(id=transfer_id, accept=False).pack()),
    ]])


async def _bot_username(bot: Bot) -> str | None:
    try:
        me = await bot.me()
        return getattr(me, "username", None)
    except Exception:  # нет связи с Telegram или тестовый бот
        return None


# --- тариф -----------------------------------------------------------------------------
def tariff_text(services: Services, user) -> str:
    sub = services.billing.subscription(user)
    vat = services.settings.vat_pct
    lines = [f"💼 <b>Тариф: {sub.tariff.title}</b>"]
    if sub.tariff.monthly:
        points = f", точек: {sub.points}" if sub.tariff.per_point else ""
        until = f" · оплачен до {sub.until:%d.%m.%Y}" if sub.until else ""
        lines.append(f"{fmt_money(sub.price)} в месяц без НДС{points}{until}")
    if sub.next:
        lines.append(f"С конца периода — «{sub.next.title}»")
    lines.append("")
    for t in pricing.TARIFFS.values():
        price = "0 ₽" if not t.monthly else f"{fmt_money(t.monthly)}/мес" + (" за точку" if t.per_point else "")
        guarantee = "гарантия включена" if t.guarantee_included else f"гарантия +{t.guarantee_pct}%"
        hire = "перевод в штат бесплатно" if not t.hire_fee else f"перевод в штат {fmt_money(t.hire_fee)}"
        lines.append(f"<b>{t.title}</b> — {price}. {t.audience}.\n"
                     f"   Новая пара {t.new_pct}% · своя команда {t.team_pct}% · {guarantee} · {hire}")
    lines.append(f"\nПервые {pricing.NEW_PAIR_SHIFTS} смены с новым исполнителем — по ставке «новая пара», дальше "
                 "он в вашей «Своей команде». Своих людей по коду команды — сразу по ставке команды.\n"
                 f"Цены без НДС {vat:g}%. Подписка списывается с баланса компании (пополнение по счёту).")
    return "\n".join(lines)


def tariff_kb(user) -> InlineKeyboardMarkup:
    rows = []
    for t in pricing.TARIFFS.values():
        if t.per_point:
            rows.append([InlineKeyboardButton(
                text=("✅ " if user.tariff == t.code and user.tariff_points == p else "") + f"{t.title} · {p} т.",
                callback_data=TariffCb(code=t.code, points=p).pack()) for p in (1, 2, 3)])
        else:
            rows.append([InlineKeyboardButton(text=("✅ " if user.tariff == t.code else "") + t.title,
                                              callback_data=TariffCb(code=t.code).pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def cmd_tariff(message: Message, services: Services) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None or not user.is_employer:
        await message.answer("Тарифы — для компаний. Исполнителям сервис бесплатен.")
        return
    if not services.settings.tariffs_enabled:
        await message.answer("Сейчас сервис работает с единой комиссией — тарифы не подключены.")
        return
    await message.answer(tariff_text(services, user), reply_markup=tariff_kb(user))


async def tariff_choice(call: CallbackQuery, callback_data: TariffCb, services: Services) -> None:
    user = await services.users.get(call.from_user.id)
    if user is None or not user.is_employer:
        await call.answer("Тарифы — для компаний", show_alert=True)
        return
    t = pricing.tariff(callback_data.code)
    try:
        if not callback_data.confirm:
            charge = await services.billing.preview(user.id, t.code, callback_data.points)
            what = (f"Спишем с баланса {fmt_money(charge)} с НДС (с зачётом остатка текущего периода)."
                    if charge else "Без списания: «Старт» включится с конца оплаченного периода."
                    if user.tariff != "start" else "Без списания.")
            await call.answer()
            await call.message.answer(
                f"Перейти на «{t.title}»" + (f" ({callback_data.points} т.)" if t.per_point else "") + f"?\n{what}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="✅ Подтвердить", callback_data=TariffCb(code=t.code, points=callback_data.points,
                                                                 confirm=True).pack())]]))
            return
        sub, charged = await services.billing.change(user.id, t.code, callback_data.points)
    except DomainError as err:
        await call.answer(err.message[:190], show_alert=True)
        return
    await call.answer("Готово")
    note = f"Списано {fmt_money(charged)}." if charged else ""
    if sub.next:
        note = f"Тариф «{sub.next.title}» включится {sub.until:%d.%m.%Y} — до этого действует «{sub.tariff.title}»."
    await call.message.answer(f"✅ Тариф: «{sub.tariff.title}». {note}".strip())


# --- своя команда: компания --------------------------------------------------------------
async def team_text(services: Services, employer, bot: Bot) -> tuple[str, InlineKeyboardMarkup]:
    team = services.team
    code = await team.code(employer.id)
    link = team.invite_link(code, await _bot_username(bot))
    sub = services.billing.subscription(employer)
    members = await team.members(employer.id)
    lines = ["👥 <b>Своя команда</b>"]
    if services.settings.tariffs_enabled:
        lines.append(f"Смены своей команды — {sub.tariff.team_pct}% вместо {sub.tariff.new_pct}%. "
                     "Команда первой видит ваши новые смены, а смены «только своей команде» видит только она.")
    lines += [f"\nПригласите своих людей: {link}\nили код <code>{code}</code> (исполнитель вводит /join {code})", ""]
    rows = []
    if not members:
        lines.append(f"Пока никого. Исполнители попадают в команду сами после {pricing.NEW_PAIR_SHIFTS} "
                     "подтверждённых смен у вас.")
    for v in members:
        w, s = v.worker, v.stats
        rate = "ставка команды" if v.team_rate else f"ещё {s.new_pair_left} см. по ставке новой пары"
        status = " · в штате" if v.member.status == "hired" else ""
        lines.append(f"• {h(w.full_name)} — {s.completed} см., {s.hours:g} ч · {rate}{status}")
        if v.member.status == "active":
            if v.offer:
                rows.append([InlineKeyboardButton(text=f"↩️ Отозвать предложение: {w.full_name[:20]}",
                                                  callback_data=TeamCb(action="cancel", id=v.offer.id).pack())])
            else:
                fee = "бесплатно" if not v.hire_fee else fmt_money(v.hire_fee)
                rows.append([InlineKeyboardButton(text=f"🤝 В штат ({fee}): {w.full_name[:20]}",
                                                  callback_data=TeamCb(action="hire", id=w.id).pack()),
                             InlineKeyboardButton(text="✖ Убрать",
                                                  callback_data=TeamCb(action="remove", id=w.id).pack())])
    lines.append(f"\nПеревод в штат — по тарифу, после {pricing.FREE_HIRE_HOURS} ч совместной работы бесплатно.")
    rows.append([InlineKeyboardButton(text="🔄 Новый код приглашения", callback_data=TeamCb(action="code").pack())])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def worker_teams_text(services: Services, worker) -> tuple[str, InlineKeyboardMarkup | None]:
    teams = await services.team.teams_of(worker.id)
    level = await services.team.level(worker)
    lines = [f"🏅 Уровень: <b>{level.title}</b> · подтверждённых смен: {level.completed}"]
    lines += [f"• {p}" for p in level.perks]
    if level.hint:
        lines.append(level.hint)
    lines.append("\n👥 <b>Мои команды</b>")
    rows = []
    if not teams:
        lines.append("Пока нет. Попросите у компании код команды и отправьте /join КОД — "
                     "смены своей команды вы увидите первыми.")
    for v in teams:
        lines.append(f"• {h(v.employer.display_name)} — {v.stats.completed} см. вместе")
        rows.append([InlineKeyboardButton(text=f"Выйти из команды {v.employer.display_name[:24]}",
                                          callback_data=TeamCb(action="leave", id=v.employer.id).pack())])
    offers = await services.team.offers_for_worker(worker.id)
    for transfer, employer in offers:
        lines.append(f"\n🤝 {h(employer.display_name)} предлагает перейти в штат.")
        rows.append([InlineKeyboardButton(text="✅ Согласен", callback_data=HireCb(id=transfer.id, accept=True).pack()),
                     InlineKeyboardButton(text="Отказаться",
                                          callback_data=HireCb(id=transfer.id, accept=False).pack())])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def cmd_team(message: Message, services: Services) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None:
        await message.answer("Сначала зарегистрируйтесь: /start")
        return
    if user.is_employer:
        text, markup = await team_text(services, user, message.bot)
    else:
        text, markup = await worker_teams_text(services, user)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def team_action(call: CallbackQuery, callback_data: TeamCb, services: Services) -> None:
    user = await services.users.get(call.from_user.id)
    if user is None:
        await call.answer("Сначала зарегистрируйтесь: /start", show_alert=True)
        return
    action, target = callback_data.action, callback_data.id
    try:
        if action == "leave" and user.is_worker:
            await services.team.leave(user.id, target)
            await call.answer("Вы вышли из команды")
            text, markup = await worker_teams_text(services, user)
            await call.message.answer(text, reply_markup=markup)
            return
        if not user.is_employer:
            await call.answer("Доступно компаниям", show_alert=True)
            return
        if action == "code":
            await services.team.code(user.id, regenerate=True)
            await call.answer("Старый код больше не работает")
        elif action == "remove":
            await services.team.remove(user.id, target)
            await call.answer("Исполнитель убран из команды")
        elif action == "hire":
            transfer = await services.team.offer_hire(user.id, target)
            await safe_send(call.bot, transfer.worker_id, messages.hire_offer(transfer, user),
                            reply_markup=hire_offer_kb(transfer.id))
            await call.answer("Предложение отправлено" + (f", списано {transfer.fee} ₽" if transfer.fee else ""),
                              show_alert=True)
        elif action == "cancel":
            await services.team.cancel_hire(user.id, target)
            await call.answer("Предложение отозвано, плата вернулась на баланс")
        else:
            await call.answer()
            return
    except DomainError as err:
        await call.answer(err.message[:190], show_alert=True)
        return
    text, markup = await team_text(services, await services.users.require(user.id), call.bot)
    await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


# --- вступление по коду ------------------------------------------------------------------
async def _join(message: Message, services: Services, code: str) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None or not user.is_worker:
        await message.answer("Вступить в команду может исполнитель. Зарегистрируйтесь: /start — "
                             "и откройте ссылку приглашения ещё раз.")
        return
    try:
        member, employer = await services.team.join(user.id, code)
    except DomainError as err:
        await message.answer(err.message)
        return
    rate = ("Компания сразу платит за ваши смены низкую комиссию — ей выгодно звать вас снова."
            if member.source == "invite" else "")
    await message.answer(f"👥 Вы в команде «{h(employer.display_name)}». Её новые смены вы увидите первыми. {rate}"
                         .strip())
    await safe_send(message.bot, employer.id, messages.team_joined(user, employer))


async def join_link(message: Message, command: CommandObject, services: Services) -> None:
    await _join(message, services, command.args)


async def cmd_join(message: Message, command: CommandObject, services: Services) -> None:
    if not command.args:
        await message.answer("Отправьте код команды так: /join ABCD2345")
        return
    await _join(message, services, command.args)


# --- перевод в штат: ответ исполнителя -------------------------------------------------------
async def hire_decision(call: CallbackQuery, callback_data: HireCb, services: Services) -> None:
    user = await services.users.get(call.from_user.id)
    if user is None or not user.is_worker:
        await call.answer()
        return
    try:
        transfer = await services.team.decide_hire(user.id, callback_data.id, callback_data.accept)
    except DomainError as err:
        await call.answer(err.message[:190], show_alert=True)
        return
    await call.answer("Ответ отправлен компании")
    await call.message.answer("🤝 Отлично! Компания свяжется с вами для оформления." if transfer.status == "accepted"
                              else "Вы отказались от перехода в штат — работаете как раньше.")
    await safe_send(call.bot, transfer.employer_id, messages.hire_decided(transfer, user))


def create_router() -> Router:
    router = Router(name="team")
    router.message.register(join_link, CommandStart(deep_link=True, magic=F.args.regexp(TEAM_ARGS)))
    router.message.register(cmd_join, Command("join"))
    router.message.register(cmd_tariff, Command("tariff"))
    router.message.register(cmd_team, Command("team"))
    router.callback_query.register(tariff_choice, TariffCb.filter())
    router.callback_query.register(team_action, TeamCb.filter())
    router.callback_query.register(hire_decision, HireCb.filter())
    return router
