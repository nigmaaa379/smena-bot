"""Сквозные сценарии регистрации через Telegram-апдейты."""
from datetime import timedelta

from smena_bot.bot import keyboards as kb
from smena_bot.services.companies import CompanyDraft
from tests.factories import COMPANY_INN, PERSON_INN, company_body

WORKER = 100
EMPLOYER = 200
ADMIN = 999


async def register_worker_via_bot(h, user_id=WORKER, city="Мариуполь", region="ДНР"):
    await h.send(user_id, "/start")
    await h.click(user_id, "Ищу подработку")
    await h.click(user_id, "Согласен")
    await h.send(user_id, "Петров Иван Сергеевич")
    await h.send(user_id, "05.03.2001")
    await h.send_contact(user_id, "+79491234567")
    await h.click(user_id, region)
    await h.click(user_id, city)
    await h.send(user_id, PERSON_INN)


async def test_worker_registration_end_to_end(harness):
    await register_worker_via_bot(harness)
    user = await harness.services.users.get(WORKER)
    assert user is not None and user.is_worker
    assert user.city == "Мариуполь" and user.region == "ДНР"
    assert user.phone == "+79491234567"
    assert any("Готово" in (getattr(m, "text", "") or "") for m in harness.sent_to(WORKER))
    # статус самозанятого проверен в ФНС сразу после ИНН
    assert user.can_book and "Статус подтверждён" in harness.last_text(WORKER)


async def test_bot_worker_not_self_employed_gets_hint_and_rechecks(harness):
    harness.services.tax.npd.unregistered.add(PERSON_INN)
    harness.services.tax.registry.missing.add(PERSON_INN)
    await register_worker_via_bot(harness)
    assert "Мой налог" in harness.last_text(WORKER)
    assert not (await harness.services.users.get(WORKER)).can_book
    harness.services.tax.npd.unregistered.clear()
    harness.services.clock.advance(timedelta(minutes=2))
    await harness.send(WORKER, "/tax")
    assert "Статус подтверждён" in harness.last_text(WORKER)


async def test_start_shows_menu_for_registered_user(harness):
    await register_worker_via_bot(harness)
    await harness.send(WORKER, "/start")
    last = harness.sent_to(WORKER)[-1]
    assert "Главное меню" in last.text
    assert last.reply_markup.keyboard[0][0].text == kb.BTN_FIND


async def test_consent_refusal_stops_registration(harness):
    await harness.send(WORKER, "/start")
    await harness.click(WORKER, "Ищу подработку")
    await harness.click(WORKER, "Отказаться")
    await harness.send(WORKER, "Петров Иван")
    assert await harness.services.users.get(WORKER) is None


async def test_invalid_inputs_are_reprompted(harness):
    h = harness
    await h.send(WORKER, "/start")
    await h.click(WORKER, "Ищу подработку")
    await h.click(WORKER, "Согласен")
    await h.send(WORKER, "П")
    assert "слишком коротко" in h.last_text(WORKER)
    await h.send(WORKER, "Петров Иван")
    await h.send(WORKER, "01.01.2015")
    assert "18 лет" in h.last_text(WORKER)
    await h.send(WORKER, "05.03.2001")
    await h.send(WORKER, "+79781234567")  # текстом вместо кнопки
    assert "Отправить мой номер" in h.last_text(WORKER)
    await h.send_contact(WORKER, "+79781234567", owner_id=555)  # чужой контакт
    assert "свой номер" in h.last_text(WORKER)
    await h.send_contact(WORKER, "+79781234567")
    await h.click(WORKER, "Крым")
    await h.click(WORKER, "Ялта")
    await h.send(WORKER, "123")
    assert "12 цифр" in h.last_text(WORKER)
    await h.send(WORKER, PERSON_INN)
    assert (await h.services.users.get(WORKER)).city == "Ялта"


async def test_cancel_during_registration(harness):
    await harness.send(WORKER, "/start")
    await harness.click(WORKER, "Ищу подработку")
    await harness.click(WORKER, "Согласен")
    await harness.send(WORKER, kb.BTN_CANCEL)
    assert "отменено" in harness.last_text(WORKER)
    await harness.send(WORKER, "Петров Иван")  # больше не в FSM — ничего не регистрируется
    assert await harness.services.users.get(WORKER) is None


async def register_employer_via_bot(h, user_id=EMPLOYER):
    await h.send(user_id, "/start")
    await h.click(user_id, "Я работодатель")
    await h.click(user_id, "Согласен")
    await h.send(user_id, "ООО «Южный берег»")
    await h.send(user_id, COMPANY_INN)
    await h.send(user_id, "Анна Смирнова")
    await h.send_contact(user_id, "+79787654321")
    await h.click(user_id, "Крым")
    await h.click(user_id, "Севастополь")


async def test_employer_registration_and_admin_verification(harness):
    h = harness
    await register_employer_via_bot(h)
    user = await h.services.users.get(EMPLOYER)
    assert user.is_employer and not user.verified
    assert user.company_name == "ООО «Южный берег»"
    assert "Заявка отправлена" in h.last_text(EMPLOYER) and "реквизиты" in h.last_text(EMPLOYER)
    # Админ получил карточку с кнопками
    assert "Новая компания" in h.last_text(ADMIN) and "Реквизиты не заполнены" in h.last_text(ADMIN)
    # Не-админ не может подтвердить
    data = h.button_data(ADMIN, "Подтвердить")
    await h.press(WORKER, data)
    assert not (await h.services.users.get(EMPLOYER)).verified
    assert "Недостаточно прав" in h.alerts()[-1]
    # Без реквизитов подтвердить нельзя
    await h.press(ADMIN, data)
    assert not (await h.services.users.get(EMPLOYER)).verified
    assert "реквизиты" in h.alerts()[-1]
    # Компания заполнила реквизиты в приложении — админ подтверждает
    draft = await h.services.companies.prepare(CompanyDraft.from_mapping(company_body()))
    await h.services.companies.save(EMPLOYER, draft)
    await h.press(ADMIN, data)
    assert (await h.services.users.get(EMPLOYER)).verified
    assert "Компания проверена" in h.last_text(EMPLOYER)


async def test_admin_rejects_employer(harness):
    await register_employer_via_bot(harness)
    await harness.press(ADMIN, harness.button_data(ADMIN, "Отклонить"))
    assert (await harness.services.users.get(EMPLOYER)).blocked


async def test_employer_company_html_is_escaped_in_profile(harness):
    h = harness
    await h.send(EMPLOYER, "/start")
    await h.click(EMPLOYER, "Я работодатель")
    await h.click(EMPLOYER, "Согласен")
    await h.send(EMPLOYER, "<b>Хак</b>")
    await h.send(EMPLOYER, COMPANY_INN)
    await h.send(EMPLOYER, "Анна Смирнова")
    await h.send_contact(EMPLOYER, "+79787654321")
    await h.click(EMPLOYER, "ЛНР")
    await h.click(EMPLOYER, "Луганск")
    await h.send(EMPLOYER, kb.BTN_PROFILE)
    assert "&lt;b&gt;Хак&lt;/b&gt;" in h.last_text(EMPLOYER)


async def test_delete_account_and_register_again(harness):
    h = harness
    await register_worker_via_bot(h)
    await h.send(WORKER, "/delete_me")
    assert "Удалить аккаунт?" in h.last_text(WORKER)
    await h.click(WORKER, "Да, удалить")
    assert "удалены" in h.last_text(WORKER)
    assert await h.services.users.get(WORKER) is None
    await register_worker_via_bot(h, city="Донецк")
    assert (await h.services.users.get(WORKER)).city == "Донецк"


async def test_admin_block_command(harness):
    await register_worker_via_bot(harness)
    await harness.send(WORKER, f"/block {WORKER}")  # не админ — игнор
    assert not (await harness.services.users.get(WORKER)).blocked
    await harness.send(ADMIN, f"/block {WORKER}")
    assert (await harness.services.users.get(WORKER)).blocked
    await harness.send(WORKER, "/start")
    assert "заблокирован" in harness.last_text(WORKER)
    await harness.send(ADMIN, f"/unblock {WORKER}")
    assert not (await harness.services.users.get(WORKER)).blocked
