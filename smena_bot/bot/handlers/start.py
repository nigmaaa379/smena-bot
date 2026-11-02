"""Старт, регистрация исполнителей и работодателей, отмена ввода, помощь."""
from __future__ import annotations

import logging
from html import escape as h

from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ...models import User
from ...regions import REGIONS
from ...services.container import Services
from ...services.errors import DomainError
from ...services.validation import clean_inn, clean_name, normalize_phone, parse_birth_date
from .. import keyboards as kb
from ..states import EmployerReg, WorkerReg
from ..texts import CONSENT, HELP, WELCOME, tax_text
from .admin import notify_admins_new_employer

log = logging.getLogger(__name__)


def menu_for(user: User):
    return kb.worker_menu() if user.is_worker else kb.employer_menu()


async def show_menu(message: Message, user: User) -> None:
    if user.is_worker:
        text = "Главное меню. Ищите смены и следите за записями 👇"
    elif user.verified:
        text = "Главное меню компании 👇"
    else:
        text = "⏳ Компания на проверке. Мы сообщим, как только можно будет публиковать смены."
    await message.answer(text, reply_markup=menu_for(user))


LINKED_TEXT = (
    "Этот Telegram привязан к аккаунту в приложении «насмену». Смены, записи и выплаты — в приложении, "
    "а сюда будут приходить уведомления."
)


async def linked_elsewhere(services: Services, telegram_id: int) -> bool:
    owner = await services.accounts.telegram_account(telegram_id)
    return owner is not None and owner != telegram_id


async def cmd_start(message: Message, state: FSMContext, services: Services) -> None:
    await state.clear()
    user = await services.users.get(message.from_user.id)
    if user is not None:
        if user.blocked:
            await message.answer("🚫 Аккаунт заблокирован. Напишите в поддержку, если это ошибка.")
            return
        await show_menu(message, user)
        return
    if await linked_elsewhere(services, message.from_user.id):
        await message.answer(LINKED_TEXT, reply_markup=kb.REMOVE)
        return
    await message.answer(WELCOME, reply_markup=kb.role_kb())


async def cmd_help(message: Message, services: Services) -> None:
    s = services.settings
    await message.answer(HELP.format(free_cancel=s.free_cancel_hours, max_strikes=s.max_strikes))


async def cmd_cancel(message: Message, state: FSMContext, services: Services) -> None:
    await state.clear()
    user = await services.users.get(message.from_user.id)
    if user is None:
        await message.answer("Действие отменено. Нажмите /start, чтобы начать заново.", reply_markup=kb.REMOVE)
    else:
        await message.answer("Действие отменено.", reply_markup=menu_for(user))


# --- Выбор роли и согласие ---------------------------------------------------

async def choose_role(call: CallbackQuery, callback_data: kb.RoleCb, state: FSMContext, services: Services) -> None:
    if await services.users.get(call.from_user.id) is not None:
        await call.answer("Вы уже зарегистрированы", show_alert=True)
        return
    if await linked_elsewhere(services, call.from_user.id):
        await call.answer(LINKED_TEXT, show_alert=True)
        return
    group = WorkerReg if callback_data.role == "worker" else EmployerReg
    await state.set_state(group.consent)
    await call.message.edit_text(CONSENT.format(privacy_url=services.settings.privacy_url),
                                  reply_markup=kb.consent_kb(), disable_web_page_preview=True)
    await call.answer()


async def consent(call: CallbackQuery, callback_data: kb.ConsentCb, state: FSMContext) -> None:
    await call.answer()
    if not callback_data.ok:
        await state.clear()
        await call.message.edit_text("Без согласия на обработку данных зарегистрироваться нельзя. /start — начать заново.")
        return
    await call.message.edit_reply_markup(reply_markup=None)
    if await state.get_state() == WorkerReg.consent.state:
        await state.set_state(WorkerReg.full_name)
        await call.message.answer("Как вас зовут? Напишите фамилию, имя и отчество.", reply_markup=kb.cancel_kb())
    else:
        await state.set_state(EmployerReg.company_name)
        await call.message.answer(
            "Название компании или ИП (как в документах):", reply_markup=kb.cancel_kb()
        )


# --- Исполнитель ---------------------------------------------------------------

async def worker_name(message: Message, state: FSMContext) -> None:
    try:
        name = clean_name(message.text, field="ФИО")
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(full_name=name)
    await state.set_state(WorkerReg.birth_date)
    await message.answer("Дата рождения в формате ДД.ММ.ГГГГ:")


async def worker_birth_date(message: Message, state: FSMContext, services: Services) -> None:
    try:
        parse_birth_date(message.text, services.clock.now().date())
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(birth_date=message.text.strip())
    await state.set_state(WorkerReg.phone)
    await message.answer("Поделитесь номером телефона — кнопка ниже 👇", reply_markup=kb.contact_kb())


async def reg_phone(message: Message, state: FSMContext) -> None:
    # Принимаем только собственный контакт — чужой номер можно переслать.
    if message.contact.user_id != message.from_user.id:
        await message.answer("Отправьте свой номер кнопкой «📱 Отправить мой номер».")
        return
    try:
        phone = normalize_phone(message.contact.phone_number)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(phone=phone)
    current = await state.get_state()
    await state.set_state(WorkerReg.city if current == WorkerReg.phone.state else EmployerReg.city)
    await message.answer("✅ Номер сохранён.", reply_markup=kb.cancel_kb())
    await message.answer("Выберите регион:", reply_markup=kb.regions_kb("reg"))


async def reg_phone_text(message: Message) -> None:
    await message.answer("Нажмите кнопку «📱 Отправить мой номер» ниже.", reply_markup=kb.contact_kb())


async def reg_region(call: CallbackQuery, callback_data: kb.RegionCb) -> None:
    await call.answer()
    if callback_data.region == "*" or callback_data.region not in REGIONS:
        await call.message.edit_text("Выберите регион:", reply_markup=kb.regions_kb("reg"))
        return
    await call.message.edit_text(
        f"Регион: <b>{callback_data.region}</b>. Выберите город:",
        reply_markup=kb.cities_kb("reg", callback_data.region),
    )


async def reg_city(call: CallbackQuery, callback_data: kb.CityCb, state: FSMContext, services: Services) -> None:
    await call.answer()
    await state.update_data(city=callback_data.city)
    await call.message.edit_text(f"Город: <b>{callback_data.city}</b> ✅")
    if await state.get_state() == WorkerReg.city.state:
        await state.set_state(WorkerReg.inn)
        await call.message.answer(
            "Укажите ИНН (12 цифр). Брать смены могут только самозанятые или ИП — статус мы "
            "проверим в ФНС автоматически. Оформить самозанятость можно за 5–10 минут "
            "в приложении «Мой налог»."
        )
    else:
        await _finish_employer(call, state, services)


async def worker_inn(message: Message, state: FSMContext, services: Services) -> None:
    data = await state.get_data()
    try:
        user = await services.users.register_worker(
            message.from_user.id,
            full_name=data["full_name"], birth_date=data["birth_date"], phone=data["phone"],
            city=data["city"], inn=message.text,
        )
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.clear()
    log.info("worker registered id=%s city=%s", user.id, user.city)
    user = await services.tax.check(user.id)
    await message.answer(
        f"🎉 Готово, {h(user.full_name)}! Вы зарегистрированы в городе {user.city}.\n"
        "Нажмите «🔍 Найти смену», чтобы посмотреть свободные смены.",
        reply_markup=kb.worker_menu(),
    )
    await message.answer(tax_text(user))


# --- Работодатель ------------------------------------------------------------

async def employer_company(message: Message, state: FSMContext) -> None:
    try:
        company = clean_name(message.text, field="Название компании", max_len=150)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(company_name=company)
    await state.set_state(EmployerReg.inn)
    await message.answer("ИНН компании (10 цифр) или ИП (12 цифр):")


async def employer_inn(message: Message, state: FSMContext) -> None:
    try:
        inn = clean_inn(message.text, person_only=False)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(inn=inn)
    await state.set_state(EmployerReg.contact_name)
    await message.answer("Контактное лицо — имя и фамилия:")


async def employer_contact(message: Message, state: FSMContext) -> None:
    try:
        name = clean_name(message.text, field="Контактное лицо")
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.update_data(contact_name=name)
    await state.set_state(EmployerReg.phone)
    await message.answer("Поделитесь номером телефона — кнопка ниже 👇", reply_markup=kb.contact_kb())


async def _finish_employer(call: CallbackQuery, state: FSMContext, services: Services) -> None:
    data = await state.get_data()
    try:
        user = await services.users.register_employer(
            call.from_user.id, company_name=data["company_name"], contact_name=data["contact_name"],
            phone=data["phone"], city=data["city"], inn=data["inn"],
        )
    except DomainError as err:
        await call.message.answer(err.message)
        return
    await state.clear()
    log.info("employer registered id=%s", user.id)
    await call.message.answer(
        "✅ Заявка отправлена. Чтобы пройти проверку, заполните реквизиты компании "
        "(подписант, банковский счёт, почта для документов) в приложении «НаСмену» — "
        "войдите через Telegram. После проверки сообщим о результате — обычно в течение дня.",
        reply_markup=kb.employer_menu(),
    )
    await notify_admins_new_employer(call.bot, services, user)


def create_router() -> Router:
    router = Router(name="start")
    router.message.register(cmd_start, CommandStart())
    router.message.register(cmd_help, Command("help"))
    router.message.register(cmd_help, F.text == kb.BTN_HELP)
    router.message.register(cmd_cancel, Command("cancel"))
    router.message.register(cmd_cancel, F.text == kb.BTN_CANCEL)
    router.callback_query.register(choose_role, kb.RoleCb.filter())
    router.callback_query.register(consent, kb.ConsentCb.filter(), StateFilter(WorkerReg.consent, EmployerReg.consent))
    router.message.register(worker_name, WorkerReg.full_name, F.text)
    router.message.register(worker_birth_date, WorkerReg.birth_date, F.text)
    router.message.register(reg_phone, StateFilter(WorkerReg.phone, EmployerReg.phone), F.contact)
    router.message.register(reg_phone_text, StateFilter(WorkerReg.phone, EmployerReg.phone))
    router.callback_query.register(reg_region, kb.RegionCb.filter(F.scope == "reg"), StateFilter(WorkerReg.city, EmployerReg.city))
    router.callback_query.register(reg_city, kb.CityCb.filter(F.scope == "reg"), StateFilter(WorkerReg.city, EmployerReg.city))
    router.message.register(worker_inn, WorkerReg.inn, F.text)
    router.message.register(employer_company, EmployerReg.company_name, F.text)
    router.message.register(employer_inn, EmployerReg.inn, F.text)
    router.message.register(employer_contact, EmployerReg.contact_name, F.text)
    return router
