from __future__ import annotations

from html import escape as h

from ..models import User

WELCOME = (
    "👋 Привет! Это <b>Смена</b> — подработка по сменам в Крыму, ДНР и ЛНР.\n\n"
    "Выбирайте смены рядом с домом, работайте когда удобно и получайте оплату "
    "после каждой смены. Работодатели находят проверенных исполнителей за пару минут.\n\n"
    "Кто вы?"
)

CONSENT = (
    "📄 <b>Согласие на обработку персональных данных</b>\n\n"
    "Для работы сервиса мы обрабатываем ваши ФИО, дату рождения, телефон, ИНН, город "
    "и геопозицию во время отметки на смене (152-ФЗ «О персональных данных»). "
    "Данные используются только для подбора смен, расчётов и связи с вами и не передаются "
    "третьим лицам, кроме работодателя смены, на которую вы записались, и платёжного "
    "партнёра (банка), который проводит оплату и выплаты.\n\n"
    "Политика обработки данных: {privacy_url}\n"
    "Вы можете отозвать согласие командой /delete_me."
)

HELP = (
    "<b>Как это работает</b>\n\n"
    "🙋 <b>Исполнителям</b> — самозанятым или ИП (статус проверяем в ФНС, /tax)\n"
    "1. Найдите смену в своём городе и запишитесь.\n"
    "2. Бесплатная отмена — не позже чем за {free_cancel} ч до начала.\n"
    "3. На месте нажмите «Я на месте» и отправьте геопозицию.\n"
    "4. После смены нажмите «Завершить» — работодатель подтвердит, и выплата встанет в очередь.\n"
    "5. Деньги приходят по СБП на ваш номер — укажите банк в «💰 Заработок».\n"
    "6. Оценивайте работодателей — рейтинг виден в карточках смен.\n"
    "⚠️ {max_strikes} поздние отмены или невыхода — блокировка.\n\n"
    "🏢 <b>Работодателям</b>\n"
    "1. После регистрации и заполнения реквизитов в приложении компания проходит проверку.\n"
    "2. Создайте смену: время, адрес, оплата, число мест.\n"
    "3. Подтверждайте выполненные смены и оценивайте исполнителей.\n\n"
    "Команды: /start — меню, /cancel — отменить ввод, /help — помощь, /tax — статус самозанятого, "
    "/delete_me — удалить аккаунт."
)


TAX_ICONS = {"confirmed": "✅", "pending": "⏳", "error": "⏳", "not_registered": "⚠️"}


def tax_line(user: User) -> str:
    """Статус самозанятого/ИП для профиля; без него брать смены нельзя."""
    from ..services.tax import FORM_TITLES

    if user.tax_status == "confirmed":
        return f"🧾 {FORM_TITLES.get(user.tax_form or 'npd')}: ✅ подтверждено ФНС"
    titles = {"pending": "проверяем в ФНС", "error": "ФНС не ответила, проверим позже",
              "not_registered": "не самозанятый — брать смены нельзя (/tax)"}
    return f"🧾 Самозанятость: {TAX_ICONS[user.tax_status]} {titles.get(user.tax_status, '')}"


def tax_text(user: User) -> str:
    """Подробно о статусе самозанятого: что значит и что делать."""
    from ..services.npd import MY_TAX_URL
    from ..services.tax import status_message

    text = f"{TAX_ICONS.get(user.tax_status, '⏳')} {status_message(user)}"
    if user.tax_status == "not_registered":
        text += f"\n\n📲 «Мой налог»: {MY_TAX_URL}\nПосле регистрации отправьте /tax — проверим снова."
    elif user.tax_status in ("pending", "error"):
        text += "\nКогда статус подтвердится, мы пришлём сообщение. Проверить вручную: /tax"
    return text


def profile_text(user: User) -> str:
    rating = f"⭐ {user.rating} ({user.rating_count})" if user.rating is not None else "⭐ нет оценок"
    if user.is_worker:
        status = "🚫 заблокирован" if user.blocked else "✅ активен"
        notify = "вкл" if user.notify_new else "выкл"
        return (
            f"👤 <b>{h(user.full_name)}</b>\n"
            f"📍 {user.city} ({user.region})\n"
            f"📱 {user.phone}\n"
            f"{rating}\n"
            f"Штрафы: {user.strikes}\n"
            f"Статус: {status}\n"
            f"{tax_line(user)}\n"
            f"🔔 Уведомления о новых сменах: {notify}"
        )
    status = "✅ проверена" if user.verified else "⏳ на проверке"
    return (
        f"🏢 <b>{h(user.company_name or '')}</b>\n"
        f"ИНН: {user.inn}\n"
        f"Контакт: {h(user.full_name)}, {user.phone}\n"
        f"📍 {user.city} ({user.region})\n"
        f"{rating}\n"
        f"Статус: {status}"
    )


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def fmt_dt_range(start, end) -> str:
    day = f"{start:%d.%m} ({WEEKDAYS[start.weekday()]})"
    return f"{day}, {start:%H:%M}–{end:%H:%M}"


def fmt_money(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₽"


def shift_badges(shift) -> str:
    badges = []
    if getattr(shift, "urgent", False):
        badges.append("🔥 Срочно")
    if getattr(shift, "audience", "all") == "team":
        badges.append("👥 Для своей команды")
    if getattr(shift, "guarantee", False):
        badges.append("🛟 Гарантия выхода")
    if getattr(shift, "insurance", False):
        badges.append("🩺 Страховка НС")
    return " · ".join(badges)


def shift_card(shift, *, employer=None, show_slots: bool = True, badges: bool = True) -> str:
    from ..categories import category_title

    lines = [f"<b>{h(shift.title)}</b>"]
    if badges and shift_badges(shift):
        lines.append(shift_badges(shift))
    lines += [
        category_title(shift.category),
        f"🗓 {fmt_dt_range(shift.starts_at, shift.ends_at)} · {shift.hours:g} ч",
        f"💰 {fmt_money(shift.pay)} за смену",
        f"📍 {shift.city}, {h(shift.address)}",
    ]
    if employer is not None:
        rating = f" · ⭐ {employer.rating}" if employer.rating is not None else ""
        lines.append(f"🏢 {h(employer.display_name)}{rating}")
    if show_slots:
        lines.append(f"👥 Свободно мест: {shift.free_slots} из {shift.slots}")
    if shift.description:
        lines.append(f"\n{h(shift.description)}")
    return "\n".join(lines)
