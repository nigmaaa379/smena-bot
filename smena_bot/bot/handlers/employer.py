"""Работодатель: создание смен."""
from __future__ import annotations

import logging
from datetime import date, datetime

from aiogram import F, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...categories import CATEGORIES
from ...services.container import Services
from ...services.errors import DomainError
from ...services.pricing import Options, tariff
from ...services.pricing import quote as price_quote
from ...services.shifts import MAX_SLOTS, MAX_PAY, MIN_PAY, ShiftDraft
from ...services.validation import parse_positive_int, parse_shift_date, parse_time_range
from .. import keyboards as kb
from .. import messages
from ..states import CreateShift
from ..texts import h, shift_card
from .admin import safe_send
from .notifications import broadcast_new_shift, spawn

log = logging.getLogger(__name__)


class PublishCb(CallbackData, prefix="pub"):
    ok: bool


class OptionCb(CallbackData, prefix="opt"):
    name: str  # guarantee | urgent | insurance | team


OPTION_TITLES = {
    "guarantee": "🛟 Гарантия выхода",
    "urgent": "🔥 Срочно",
    "insurance": "🩺 Страховка НС",
    "team": "👥 Только своей команде",
}


def _draft_from(data: dict) -> ShiftDraft:
    return ShiftDraft(
        title=data["title"], category=data["category"], city=data["city"], address=data["address"],
        lat=data["lat"], lon=data["lon"], starts_at=datetime.fromisoformat(data["starts_at"]),
        ends_at=datetime.fromisoformat(data["ends_at"]), pay=data["pay"], slots=data["slots"],
        description=data.get("description", ""), guarantee=bool(data.get("opt_guarantee")),
        urgent=bool(data.get("opt_urgent")), insurance=bool(data.get("opt_insurance")),
        audience="team" if data.get("opt_team") else "all",
    )


async def _confirm_view(data: dict, services: Services, employer_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Предпросмотр смены с опциями и расшифровкой цены по тарифу компании."""
    draft = _draft_from(data)
    employer = await services.users.get(employer_id)
    t = tariff(employer.tariff if employer else None)
    included = services.settings.tariffs_enabled and t.guarantee_included
    preview = shift_card(_PreviewShift(draft), show_slots=False, badges=False)
    text = f"Проверьте смену:\n\n{preview}\n👥 Мест: {draft.slots}"
    chosen = [OPTION_TITLES[k] for k in OPTION_TITLES if data.get(f"opt_{k}")]
    if included and not data.get("opt_guarantee"):
        chosen.insert(0, OPTION_TITLES["guarantee"] + " (входит в «Сеть»)")
    if chosen:
        text += "\n" + " · ".join(chosen)
    if services.escrow.enabled:
        options = Options(guarantee=draft.guarantee or included, urgent=draft.urgent, insurance=draft.insurance,
                          audience=draft.audience)
        b = price_quote(draft.pay, draft.slots, options, services.billing.rates(employer))
        text += f"\n\n💳 <b>К оплате: {b.total} ₽</b>\n" + messages.breakdown_text(b)
    rows = []
    if services.settings.tariffs_enabled:
        toggles = []
        for key, title in OPTION_TITLES.items():
            if key == "guarantee" and included:
                continue
            mark = "✅ " if data.get(f"opt_{key}") else ""
            toggles.append(InlineKeyboardButton(text=mark + title, callback_data=OptionCb(name=key).pack()))
        rows += [toggles[i:i + 2] for i in range(0, len(toggles), 2)]
    rows.append([InlineKeyboardButton(text="✅ Опубликовать", callback_data=PublishCb(ok=True).pack()),
                 InlineKeyboardButton(text="✖️ Отменить", callback_data=PublishCb(ok=False).pack())])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def shift_option(call: CallbackQuery, callback_data: OptionCb, state: FSMContext, services: Services) -> None:
    if callback_data.name not in OPTION_TITLES:
        await call.answer()
        return
    key = f"opt_{callback_data.name}"
    data = await state.get_data()
    await state.update_data(**{key: not data.get(key)})
    text, markup = await _confirm_view(await state.get_data(), services, call.from_user.id)
    await call.answer()
    await call.message.edit_text(text, reply_markup=markup)


async def start_create(message: Message, state: FSMContext, services: Services) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None or not user.is_employer:
        await message.answer("Эта функция доступна работодателям.")
        return
    if user.blocked:
        await message.answer("🚫 Аккаунт компании заблокирован.")
        return
    if not user.verified:
        await message.answer("⏳ Компания ещё на проверке — публиковать смены пока нельзя.")
        return
    await state.clear()
    await state.set_state(CreateShift.title)
    await state.update_data(city=user.city)
    await message.answer(
        "Новая смена. Как называется работа? Например: «Сборщик заказов», «Официант на банкет».",
        reply_markup=kb.cancel_kb(),
    )


async def shift_title(message: Message, state: FSMContext) -> None:
    title = " ".join(message.text.split())
    if not 3 <= len(title) <= 100:
        await message.answer("Название — от 3 до 100 символов.")
        return
    await state.update_data(title=title)
    await state.set_state(CreateShift.category)
    await message.answer("Категория работы:", reply_markup=kb.categories_kb())


async def shift_category(call: CallbackQuery, callback_data: kb.CategoryCb, state: FSMContext) -> None:
    await call.answer()
    if callback_data.code not in CATEGORIES:
        return
    await state.update_data(category=callback_data.code)
    await state.set_state(CreateShift.date)
    await call.message.edit_text(f"Категория: {CATEGORIES[callback_data.code]} ✅")
    await call.message.answer("Дата смены: ДД.ММ, «сегодня» или «завтра».")


async def shift_date(message: Message, state: FSMContext, services: Services) -> None:
    try:
        day = parse_shift_date(message.text, services.clock.now().date())
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(day=day.isoformat())
    await state.set_state(CreateShift.time)
    await message.answer("Время смены: ЧЧ:ММ-ЧЧ:ММ, например 08:00-20:00. Ночные смены — 20:00-08:00.")


async def shift_time(message: Message, state: FSMContext, services: Services) -> None:
    data = await state.get_data()
    try:
        start, end = parse_time_range(message.text, date.fromisoformat(data["day"]))
        services.shifts.validate_time(start, end)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(starts_at=start.isoformat(), ends_at=end.isoformat())
    await state.set_state(CreateShift.pay)
    await message.answer("Оплата исполнителю за всю смену, ₽ (только число):")


async def shift_pay(message: Message, state: FSMContext) -> None:
    try:
        pay = parse_positive_int(message.text, field="Оплата", min_value=MIN_PAY, max_value=MAX_PAY)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(pay=pay)
    await state.set_state(CreateShift.slots)
    await message.answer("Сколько человек нужно?")


async def shift_slots(message: Message, state: FSMContext) -> None:
    try:
        slots = parse_positive_int(message.text, field="Количество мест", min_value=1, max_value=MAX_SLOTS)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(slots=slots)
    await state.set_state(CreateShift.address)
    data = await state.get_data()
    await message.answer(f"Адрес объекта в городе {data['city']} (улица, дом, ориентир):")


async def shift_address(message: Message, state: FSMContext) -> None:
    address = " ".join(message.text.split())
    if not 5 <= len(address) <= 200:
        await message.answer("Адрес — от 5 до 200 символов.")
        return
    await state.update_data(address=address)
    await state.set_state(CreateShift.location)
    await message.answer(
        "Отправьте геопозицию объекта: 📎 → Геопозиция → выберите точку на карте. "
        "По ней исполнители отмечаются на смене.",
        reply_markup=kb.location_kb(),
    )


async def shift_location(message: Message, state: FSMContext, services: Services) -> None:
    data = await state.get_data()
    lat, lon = message.location.latitude, message.location.longitude
    try:
        services.shifts.validate_location(data["city"], lat, lon)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(lat=lat, lon=lon)
    await state.set_state(CreateShift.description)
    await message.answer(
        "Описание: что делать, требования, дресс-код, питание. Или отправьте «-», чтобы пропустить.",
        reply_markup=kb.cancel_kb(),
    )


async def shift_location_text(message: Message) -> None:
    await message.answer("Нужна именно геопозиция: 📎 → Геопозиция.", reply_markup=kb.location_kb())


async def shift_description(message: Message, state: FSMContext, services: Services) -> None:
    text = message.text.strip()
    description = "" if text in {"-", "—"} else text
    if len(description) > 1000:
        await message.answer("Описание — не длиннее 1000 символов.")
        return
    await state.update_data(description=description)
    await state.set_state(CreateShift.confirm)
    text, markup = await _confirm_view(await state.get_data(), services, message.from_user.id)
    await message.answer(text, reply_markup=markup)


async def shift_publish(call: CallbackQuery, callback_data: PublishCb, state: FSMContext, services: Services) -> None:
    await call.answer()
    if not callback_data.ok:
        await state.clear()
        await call.message.edit_text("Смена не опубликована.")
        await call.message.answer("Главное меню компании 👇", reply_markup=kb.employer_menu())
        return
    try:
        shift = await services.shifts.create(call.from_user.id, _draft_from(await state.get_data()))
    except DomainError as err:
        await call.message.answer(f"{err.message}\nНачните заново: «{kb.BTN_CREATE_SHIFT}».")
        await state.clear()
        return
    await state.clear()
    log.info("shift created id=%s employer=%s", shift.id, shift.employer_id)
    if services.settings.funding_required:
        await _request_funding(call, services, shift)
        return
    await call.message.edit_text(
        f"✅ Смена опубликована (№{shift.id})\n\n" + shift_card(shift)
        + f"\n\n🔑 Код для отметки на месте: <code>{shift.checkin_code}</code> — "
        "сообщите его исполнителям, если у них не сработает геопозиция."
    )
    await call.message.answer("Исполнители уже видят смену в поиске 👇", reply_markup=kb.employer_menu())
    spawn(broadcast_new_shift(call.bot, services, shift))


async def _request_funding(call: CallbackQuery, services: Services, shift) -> None:
    """Безопасная сделка: смену видят исполнители только после оплаты."""
    await call.message.edit_text(
        f"📝 Смена создана (№{shift.id})\n\n" + shift_card(shift)
        + f"\n\n🔑 Код для отметки на месте: <code>{shift.checkin_code}</code>"
    )
    try:
        funding, funded = await services.escrow.start_funding(shift.employer_id, shift.id)
    except DomainError as err:
        await call.message.answer(f"Не удалось создать оплату: {err.message}\nПопробуйте позже из «{kb.BTN_EMPLOYER_SHIFTS}».",
                                  reply_markup=kb.employer_menu())
        return
    if funded:
        await call.message.answer(messages.shift_funded(funding.shift), reply_markup=kb.employer_menu())
        spawn(broadcast_new_shift(call.bot, services, funding.shift))
        return
    url = funding.deposit.confirmation_url if funding.deposit else None
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=f"💳 Оплатить {funding.quote.total} ₽", url=url)]]) if url else None
    await call.message.answer(messages.funding_request(shift, funding.quote), reply_markup=markup)
    await call.message.answer("После оплаты смена появится в поиске автоматически 👇", reply_markup=kb.employer_menu())


# --- Смены компании ---------------------------------------------------------------

ROSTER_STATUS = {
    "booked": "записан",
    "checked_in": "🟢 на месте",
    "checked_out": "⏳ завершил, ждёт подтверждения",
    "completed": "✅ подтверждено",
    "no_show": "🚫 не вышел",
}
SHIFT_STATUS = {"cancelled": "\n❌ Смена отменена", "closed": "\n🏁 Смена закрыта"}


async def employer_shifts(message: Message, services: Services) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None or not user.is_employer:
        await message.answer("Эта функция доступна работодателям.")
        return
    shifts = await services.shifts.list_for_employer(user.id)
    if not shifts:
        await message.answer(f"Активных смен нет. Нажмите «{kb.BTN_CREATE_SHIFT}».")
        return
    rows = [
        [InlineKeyboardButton(
            text=f"{s.starts_at:%d.%m %H:%M} · {s.title} · {s.booked}/{s.slots}"[:64],
            callback_data=kb.EmpShiftCb(id=s.id).pack(),
        )]
        for s in sorted(shifts, key=lambda s: s.starts_at)
    ]
    await message.answer("📋 Смены компании:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _own_shift(call: CallbackQuery, services: Services, shift_id: int):
    shift = await services.shifts.get(shift_id)
    if shift is None or shift.employer_id != call.from_user.id:
        await call.answer("Смена не найдена", show_alert=True)
        return None
    return shift


def roster_text(roster, contacts: set[int] | None = None) -> str:
    """contacts — исполнители, чьи телефоны уже открыты (TeamService.contacts_open); None — все."""
    if not roster:
        return "Пока никто не записался."
    lines = []
    hidden = False
    for i, item in enumerate(roster, 1):
        rating = f" ⭐{item.worker.rating}" if item.worker.rating is not None else ""
        visible = contacts is None or item.worker.id in contacts
        hidden = hidden or not visible
        phone = item.worker.phone if visible else "📵"
        lines.append(
            f"{i}. {h(item.worker.full_name)}{rating} · {phone} — "
            f"{ROSTER_STATUS.get(item.booking.status, item.booking.status)}"
        )
    if hidden:
        lines.append("\n📵 Телефон откроется за 2 часа до начала первой смены с исполнителем. "
                     "Своей команде — сразу.")
    return "\n".join(lines)


def employer_shift_kb(shift, roster, services: Services) -> InlineKeyboardMarkup:
    from .attendance import employer_attendance_buttons

    rows = employer_attendance_buttons(shift, roster, services.clock.now(), services.settings)
    if shift.status == "open":
        rows.append([InlineKeyboardButton(text="❌ Отменить смену", callback_data=kb.CancelShiftCb(id=shift.id).pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def employer_shift_detail(call: CallbackQuery, callback_data: kb.EmpShiftCb, services: Services) -> None:
    shift = await _own_shift(call, services, callback_data.id)
    if shift is None:
        return
    await call.answer()
    roster = await services.bookings.roster(shift.id)
    status = (f"\n🔑 Код для отметки на месте: <code>{shift.checkin_code}</code>" if shift.status == "open"
              else SHIFT_STATUS.get(shift.status, ""))
    markup = employer_shift_kb(shift, roster, services)
    if services.settings.funding_required and shift.status == "open":
        status += await _funding_line(call, services, shift, markup)
    contacts = {item.worker.id for item in roster
                if await services.team.contacts_open(shift.employer_id, item.worker.id, shift)}
    await call.message.answer(
        f"{shift_card(shift)}{status}\n\n<b>Исполнители</b>\n{roster_text(roster, contacts)}",
        reply_markup=markup,
    )


async def _funding_line(call: CallbackQuery, services: Services, shift, markup: InlineKeyboardMarkup) -> str:
    """Статус оплаты в карточке смены; для неоплаченной — кнопка оплаты."""
    if shift.funded:
        return "\n🛡 Оплата внесена — исполнители видят «Оплата гарантирована»."
    try:
        funding, funded = await services.escrow.start_funding(shift.employer_id, shift.id)
    except DomainError as err:
        return f"\n💳 Смена не оплачена: {h(err.message)}"
    if funded:
        spawn(broadcast_new_shift(call.bot, services, funding.shift))
        return "\n🛡 Оплата получена — смена опубликована."
    url = funding.deposit.confirmation_url if funding.deposit else None
    if url:
        markup.inline_keyboard.insert(0, [InlineKeyboardButton(text=f"💳 Оплатить {funding.quote.total} ₽", url=url)])
    return "\n💳 Смена не оплачена — исполнители её пока не видят."


async def cancel_shift(call: CallbackQuery, callback_data: kb.CancelShiftCb, services: Services) -> None:
    shift = await _own_shift(call, services, callback_data.id)
    if shift is None:
        return
    if not callback_data.confirm:
        await call.answer()
        await call.message.answer(
            f"Отменить смену «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M}? "
            f"Записавшиеся ({shift.booked}) получат уведомление.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Да, отменить смену", callback_data=kb.CancelShiftCb(id=shift.id, confirm=True).pack()),
            ]]),
        )
        return
    try:
        worker_ids = await services.bookings.cancel_shift(call.from_user.id, shift.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Смена отменена")
    await call.message.edit_text(f"❌ Смена «{h(shift.title)}» отменена. Уведомлено исполнителей: {len(worker_ids)}.")
    for worker_id in worker_ids:
        await safe_send(call.bot, worker_id, messages.shift_cancelled(shift))


class _PreviewShift:
    """Адаптер черновика под shift_card."""

    def __init__(self, draft: ShiftDraft) -> None:
        self.__dict__.update(draft.__dict__)
        self.slots = draft.slots
        self.free_slots = draft.slots

    @property
    def hours(self) -> float:
        return round((self.ends_at - self.starts_at).total_seconds() / 3600, 1)


def create_router() -> Router:
    router = Router(name="employer")
    router.message.register(start_create, F.text == kb.BTN_CREATE_SHIFT)
    router.message.register(employer_shifts, F.text == kb.BTN_EMPLOYER_SHIFTS)
    router.callback_query.register(employer_shift_detail, kb.EmpShiftCb.filter())
    router.callback_query.register(cancel_shift, kb.CancelShiftCb.filter())
    router.message.register(shift_title, CreateShift.title, F.text)
    router.callback_query.register(shift_category, kb.CategoryCb.filter(), CreateShift.category)
    router.message.register(shift_date, CreateShift.date, F.text)
    router.message.register(shift_time, CreateShift.time, F.text)
    router.message.register(shift_pay, CreateShift.pay, F.text)
    router.message.register(shift_slots, CreateShift.slots, F.text)
    router.message.register(shift_address, CreateShift.address, F.text)
    router.message.register(shift_location, CreateShift.location, F.location)
    router.message.register(shift_location_text, CreateShift.location)
    router.message.register(shift_description, CreateShift.description, F.text)
    router.callback_query.register(shift_publish, PublishCb.filter(), CreateShift.confirm)
    router.callback_query.register(shift_option, OptionCb.filter(), CreateShift.confirm)
    return router
