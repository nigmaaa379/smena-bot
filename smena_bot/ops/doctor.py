"""Проверка настроек перед запуском: что включено, чего не хватает для продакшена.

    docker compose -f docker-compose.prod.yml run --rm --no-deps bot python -m smena_bot.ops.doctor

Код выхода 1 — настройки не загрузились (бот не запустится); предупреждения запуск не блокируют.
"""
from __future__ import annotations

import json
import os
import sys

from ..config import Settings

OK, WARN, OFF = "✓", "!", "–"


def _file(path: str) -> str | None:
    if not path:
        return "путь не задан"
    if not os.path.isfile(path):
        return f"файл {path} не найден (положите его в ./data/keys на сервере)"
    if not os.access(path, os.R_OK):
        return f"файл {path} не читается (chown 10001 ./data/keys/*)"
    return None


def checks(s: Settings) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    def add(status: str, name: str, note: str = "") -> None:
        out.append((status, name, note))

    add(OK if s.admin_ids else WARN, "Администраторы (ADMIN_IDS)",
        "" if s.admin_ids else "нет — некому присылать ошибки и проверку компаний")
    add(OK if s.support_contact else WARN, "Поддержка (SUPPORT_CONTACT)", s.support_contact or "не задана")
    add(OK if s.public_url.startswith("https://") else WARN, "Адрес API (PUBLIC_URL)", s.public_url)

    # вход
    add(OK if s.email_sender == "smtp" else WARN, "Коды на почту (EMAIL_SENDER=smtp)",
        s.smtp_host if s.email_sender == "smtp" else f"сейчас: {s.email_sender or 'выключено'}")
    add(OK if s.sms_sender == "smsru" else WARN, "Коды по SMS (SMS_SENDER=smsru)",
        "" if s.sms_sender == "smsru" else f"сейчас: {s.sms_sender or 'выключено'}")
    yandex = bool(s.yandex_client_id and s.yandex_client_secret)
    add(OK if yandex else OFF, "Яндекс ID", "" if yandex else "нужны YANDEX_CLIENT_ID и YANDEX_CLIENT_SECRET")
    add(OK if s.vk_client_id else OFF, "VK ID", "" if s.vk_client_id else "нужен VK_CLIENT_ID")
    add(OK if s.apple_audiences else OFF, "Sign in with Apple (APPLE_AUDIENCES)", s.apple_audiences)
    for flag in ("oauth_fake", "apple_fake", "push_fake", "registry_fake"):
        if getattr(s, flag):
            add(WARN, flag.upper(), "фейковый режим для разработки — выключите в продакшене")
    if s.npd_check == "fake" or s.dev_fixed_code:
        add(WARN, "NPD_CHECK / DEV_FIXED_CODE", "режим разработки — выключите в продакшене")

    # деньги
    if s.payment_provider == "yookassa":
        add(OK, "ЮKassa (PAYMENT_PROVIDER=yookassa)", f"магазин {s.yookassa_shop_id}"
            + (" — ТЕСТОВЫЙ ключ" if s.yookassa_secret_key.startswith("test_") else ""))
        add(OK if s.receipts else WARN, "Чеки 54-ФЗ (RECEIPTS=1)",
            f"НДС-код {s.receipt_vat_code}" if s.receipts else "выключены — подключите «Чеки от ЮKassa»")
    elif s.payment_provider == "fake":
        add(WARN, "Оплата (PAYMENT_PROVIDER=fake)", "деньги не двигаются — только для разработки")
    else:
        add(OFF, "Безопасная сделка", "выключена: выплаты вручную")
    add(OK if s.invoice_recipient is not None and s.payment_provider == "yookassa" else OFF,
        "Пополнение по счёту (INVOICE_RECIPIENT_*)", "")
    operator = all((s.operator_name, s.operator_inn, s.operator_ogrn, s.operator_address))
    add(OK if operator else WARN, "Реквизиты оператора (OPERATOR_*)",
        s.operator_name if operator else "не заполнены — попадут в оферту и договоры")

    # пуши
    if s.apns_key_path or s.apns_key_id:
        problem = _file(s.apns_key_path) or (None if s.apns_key_id and s.apns_team_id and s.apns_topic
                                             else "нужны APNS_KEY_ID, APNS_TEAM_ID, APNS_TOPIC")
        add(WARN if problem else OK, "Пуши iOS (APNs)", problem or s.apns_topic)
    else:
        add(OFF, "Пуши iOS (APNs)", "APNS_* не заданы")
    if s.fcm_service_account_path:
        problem = _file(s.fcm_service_account_path)
        note = ""
        if problem is None:
            try:
                with open(s.fcm_service_account_path, encoding="utf-8") as f:
                    data = json.load(f)
                note = data.get("project_id", "")
                if data.get("type") != "service_account" or "private_key" not in data:
                    problem = "это не JSON сервисного аккаунта (Firebase → Service accounts → Generate key)"
            except (OSError, ValueError) as err:
                problem = f"JSON не читается: {err}"
        add(WARN if problem else OK, "Пуши Android (FCM)", problem or note)
    else:
        add(OFF, "Пуши Android (FCM)", "FCM_SERVICE_ACCOUNT_PATH не задан")
    rustore = bool(s.rustore_project_id and s.rustore_service_token)
    add(OK if rustore else OFF, "Пуши RuStore", "" if rustore else "RUSTORE_PROJECT_ID и RUSTORE_SERVICE_TOKEN")
    return out


def main() -> int:
    try:
        settings = Settings.from_env()
    except RuntimeError as err:
        print(f"✗ Настройки не загрузились: {err}")
        return 1
    rows = checks(settings)
    for status, name, note in rows:
        print(f" {status} {name}" + (f" — {note}" if note else ""))
    warnings = sum(1 for status, _, _ in rows if status == WARN)
    print(f"\nПредупреждений: {warnings}. «–» — функция выключена (это нормально, если она не нужна).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
