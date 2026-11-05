from __future__ import annotations

import os
from dataclasses import dataclass, field, fields


STRING_SETTINGS = (
    "privacy_url", "terms_url", "support_contact", "smtp_host", "smtp_user", "smtp_password", "smtp_from",
    "smsru_api_id", "dev_fixed_code", "public_url", "app_redirect_url", "yandex_client_id",
    "yandex_client_secret", "vk_client_id", "apple_audiences", "npd_check", "npd_api_url",
    "dadata_api_key", "dadata_url", "yookassa_payout_account_id", "invoice_recipient_name",
    "invoice_recipient_inn", "invoice_recipient_kpp", "invoice_recipient_account", "invoice_recipient_bik",
    "invoice_recipient_bank", "invoice_recipient_corr", "operator_name", "operator_inn", "operator_ogrn",
    "operator_address", "pdf_font", "pdf_font_bold", "apns_key_path", "apns_key_id", "apns_team_id", "apns_topic",
    "fcm_service_account_path", "pricing", "rustore_project_id", "rustore_service_token",
)
INVOICE_FIELDS = ("name", "inn", "kpp", "account", "bik", "bank", "corr")


@dataclass(frozen=True)
class Settings:
    bot_token: str
    db_path: str = "smena.db"
    admin_ids: frozenset[int] = field(default_factory=frozenset)
    timezone: str = "Europe/Moscow"
    # Бизнес-правила
    free_cancel_hours: int = 12      # бесплатная отмена — не позже чем за N часов до начала
    max_strikes: int = 3             # после N штрафов исполнитель блокируется
    checkin_before_min: int = 30     # отметка прихода открывается за N минут до начала
    checkin_after_min: int = 60      # ... и закрывается через N минут после начала
    checkin_radius_m: int = 300      # допустимое расстояние геоотметки от адреса смены
    reminder_before_min: int = 120   # напоминание исполнителю за N минут до начала
    no_show_after_min: int = 60      # авто-невыход через N минут после начала без отметки
    rating_window_days: int = 7      # оценить смену можно в течение N дней после окончания
    auto_confirm_after_h: int = 24   # работодатель молчит N часов после конца смены → автоподтверждение
    scheduler_interval_s: int = 60   # период фоновых задач (напоминания, невыходы, автоподтверждение)
    # REST API для iOS-приложения. 0 — API выключен. Наружу — только через reverse-proxy с TLS.
    api_port: int = 0
    api_host: str = "127.0.0.1"
    api_trust_proxy: int = 0         # 1 — брать IP клиента из X-Forwarded-For (только за своим прокси)
    api_rate_limit: int = 120        # запросов в минуту на сессию или IP
    api_login_rate_limit: int = 10   # новых входов в минуту на IP
    api_lookup_rate_limit: int = 20  # запросов автозаполнения по ИНН/БИК в минуту на пользователя
    api_crash_rate_limit: int = 10   # отчётов о падениях в минуту с одного IP
    login_ttl_s: int = 300           # срок жизни входа через Telegram / Яндекс / VK
    access_ttl_min: int = 60         # срок жизни access-токена приложения
    session_ttl_days: int = 60       # срок жизни refresh-токена (продлевается при каждом обновлении)
    # Вход по коду из письма или SMS
    otp_ttl_s: int = 600             # код действует N секунд
    otp_resend_s: int = 60           # повторная отправка не чаще раза в N секунд на адрес
    otp_max_per_hour: int = 5        # не больше N кодов в час на адрес
    otp_max_attempts: int = 5        # после N неверных вводов код сгорает
    otp_daily_limit: int = 3000      # предохранитель бюджета: не больше N кодов в сутки на канал
    email_sender: str = ""           # "" — вход по почте выключен, "fake" — разработка, "smtp"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: int = 0           # 1 — STARTTLS (порт 587), 0 — SSL (порт 465)
    sms_sender: str = ""             # "" — вход по SMS выключен, "fake" — разработка, "smsru"
    smsru_api_id: str = ""
    dev_fixed_code: str = ""         # только для fake-отправителей: одинаковый код для тестировщиков
    # Вход через Яндекс ID и VK ID (OAuth 2.0 + PKCE, обмен кода — на сервере)
    public_url: str = "https://api.nasmenu.ru"   # адрес API снаружи: из него строятся redirect_uri
    app_redirect_url: str = "nasmenu://auth"     # куда вернуть пользователя в приложение
    oauth_fake: int = 0              # 1 — фейковые Яндекс и VK для разработки
    yandex_client_id: str = ""
    yandex_client_secret: str = ""
    vk_client_id: str = ""
    # Sign in with Apple (iOS): bundle id приложений через запятую — допустимые audience токена
    apple_audiences: str = ""
    apple_fake: int = 0              # 1 — фейковые токены Apple для разработки
    # Исполнители — только самозанятые (НПД) или ИП: статус проверяется в ФНС автоматически
    npd_check: str = "fns"           # "fns" — публичный сервис ФНС, "fake" — разработка и тесты
    npd_api_url: str = "https://statusnpd.nalog.ru/api/v1/tracker/taxpayer_status"
    npd_rate_per_min: int = 2        # лимит ФНС на запросы с одного IP; остальное — в фоне
    npd_recheck_days: int = 30       # подтверждённый статус перепроверяется раз в N дней
    npd_retry_min: int = 10          # после сбоя ФНС повторяем проверку через N минут
    # Автозаполнение реквизитов по ИНН (ЕГРЮЛ/ЕГРИП) и банка по БИК через DaData
    dadata_api_key: str = ""         # пусто — реквизиты вводятся вручную, проверяет администратор
    dadata_url: str = "https://suggestions.dadata.ru/suggestions/api/4_1/rs"
    registry_fake: int = 0           # 1 — фейковый справочник компаний для разработки
    # Безопасная сделка: работодатель заранее оплачивает смену, деньги у платёжного партнёра.
    payment_provider: str = ""       # "" — выключено (выплаты вручную), "fake" — разработка, "yookassa"
    escrow_required: int = 1         # 1 — смену видят исполнители только после оплаты
    escrow_fee_pct: int = 0          # только PRICING=flat: одна комиссия сверх фонда оплаты, %
    pricing: str = "tariffs"         # "tariffs" — тарифы Старт/Бизнес/Сеть (services/pricing.py), "flat" — escrow_fee_pct
    vat_pct: int = 22                # НДС на услуги сервиса, начисляется сверх цен тарифов
    payout_delay_h: int = 24         # обычная выплата — через N часов после начисления; мгновенная — сразу за 1%
    early_access_min: int = 15       # первые N минут смену видят только своя команда и «Надёжные»
    hire_offer_days: int = 7         # предложение перейти в штат действует N дней
    dispute_window_h: int = 72       # исполнитель может открыть спор N часов после конца смены
    payout_max_attempts: int = 3     # после N неудачных автоматических выплат — вручную админом
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    payment_return_url: str = "https://api.nasmenu.ru/payment/done"
    # Кошелёк: выплаты на карту — виджет ЮKassa (account_id; пусто — id магазина)
    yookassa_payout_account_id: str = ""
    # Чеки 54-ФЗ на выручку сервиса (комиссия по смене, тариф с карты) — через «Чеки от ЮKassa»
    receipts: int = 0                # 1 — отправлять чеки через ЮKassa (сначала подключите кассу в ЛК)
    receipt_vat_code: int = 11       # код НДС ЮKassa: 11 — 22%, 1 — без НДС (УСН)
    receipt_tax_system_code: int = 0  # система налогообложения ЮKassa: 0 — не передавать, 1 — ОСН, 2 — УСН доход…
    card_session_ttl_min: int = 30   # ссылка на ввод карты для выплат действует N минут
    # Пополнение баланса работодателя по счёту: реквизиты номинального счёта платёжного партнёра.
    # Пока не заполнены все (КПП — кроме ИП) — пополнение по счёту выключено.
    invoice_recipient_name: str = ""
    invoice_recipient_inn: str = ""
    invoice_recipient_kpp: str = ""
    invoice_recipient_account: str = ""
    invoice_recipient_bik: str = ""
    invoice_recipient_bank: str = ""
    invoice_recipient_corr: str = ""
    topup_min: int = 1000            # минимальная сумма пополнения, ₽
    # Публичные документы (отдаёт Caddy из deploy/site, см. docs/DEPLOY.md)
    privacy_url: str = "https://api.nasmenu.ru/legal/privacy"
    terms_url: str = "https://api.nasmenu.ru/legal/terms"
    support_contact: str = ""        # e-mail или @username поддержки — показывается в приложениях
    error_alerts: int = 1            # 1 — присылать администраторам ошибки сервера в Telegram
    # Документы: оферта, договоры, акты, счета (PDF) и простая электронная подпись
    offer_required: int = 1          # 1 — записаться, опубликовать смену и выставить счёт можно после принятия оферты
    operator_name: str = ""          # владелец сервиса — указывается в оферте и договорах
    operator_inn: str = ""
    operator_ogrn: str = ""
    operator_address: str = ""
    pdf_font: str = ""               # путь к TTF с кириллицей; пусто — DejaVu/Liberation из системы
    pdf_font_bold: str = ""
    # Push-уведомления: APNs (ключ .p8 из Apple Developer) и Firebase Cloud Messaging (сервисный аккаунт)
    apns_key_path: str = ""          # путь к AuthKey_XXXX.p8 внутри контейнера
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_topic: str = ""             # bundle id приложения, например ru.nasmenu.app
    fcm_service_account_path: str = ""   # путь к JSON сервисного аккаунта Firebase
    # RuStore Push — Android без сервисов Google: консоль RuStore → приложение → Push-уведомления → Проекты
    rustore_project_id: str = ""
    rustore_service_token: str = ""
    push_fake: int = 0               # 1 — фейковая отправка пушей для разработки

    @property
    def auth_methods(self) -> list[str]:
        """Способы входа, которые сейчас настроены (без Telegram — он зависит от бота)."""
        methods = []
        if self.email_sender:
            methods.append("email")
        if self.sms_sender:
            methods.append("phone")
        if self.oauth_fake or (self.yandex_client_id and self.yandex_client_secret):
            methods.append("yandex")
        if self.oauth_fake or self.vk_client_id:
            methods.append("vk")
        if self.apple_fake or self.apple_audiences:
            methods.append("apple")
        return methods

    @property
    def apple_audience_set(self) -> frozenset[str]:
        return frozenset(a.strip() for a in self.apple_audiences.split(",") if a.strip())

    @property
    def tariffs_enabled(self) -> bool:
        """Тарифы и платные опции (иначе — одна комиссия escrow_fee_pct, как раньше)."""
        return self.pricing == "tariffs"

    @property
    def escrow_enabled(self) -> bool:
        return bool(self.payment_provider)

    @property
    def invoice_recipient(self) -> dict[str, str] | None:
        """Получатель платежа по счёту на пополнение. Для fake-провайдера — демонстрационные реквизиты."""
        values = {name: getattr(self, f"invoice_recipient_{name}") for name in INVOICE_FIELDS}
        if all(v for k, v in values.items() if k != "kpp"):
            return values
        if self.payment_provider == "fake":
            return {"name": "ООО «Демо-получатель» (тестовый режим)", "inn": "7700000000", "kpp": "770001001",
                    "account": "40702810000000000000", "bik": "044525000", "bank": "ДЕМО-БАНК",
                    "corr": "30101810000000000000"}
        return None

    @property
    def funding_required(self) -> bool:
        """Смену нужно оплатить до публикации."""
        return self.escrow_enabled and bool(self.escrow_required)

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError("BOT_TOKEN не задан (см. .env.example)")
        raw_admins = os.getenv("ADMIN_IDS", "").replace(" ", "")
        try:
            admins = frozenset(int(x) for x in raw_admins.split(",") if x)
        except ValueError as exc:
            raise RuntimeError("ADMIN_IDS должен содержать числовые Telegram ID через запятую") from exc
        # Бизнес-правила можно переопределить переменными окружения: FREE_CANCEL_HOURS=6 и т.п.
        rules: dict[str, int] = {}
        for f in fields(cls):
            raw = os.getenv(f.name.upper())
            if f.type != "int" or raw is None or not raw.strip():
                continue
            if not raw.strip().isdigit():
                raise RuntimeError(f"{f.name.upper()} должен быть неотрицательным целым числом")
            rules[f.name] = int(raw)
        provider = os.getenv("PAYMENT_PROVIDER", "").strip().lower()
        if provider not in ("", "fake", "yookassa"):
            raise RuntimeError("PAYMENT_PROVIDER: пусто, fake или yookassa")
        shop_id = os.getenv("YOOKASSA_SHOP_ID", "").strip()
        secret_key = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
        if provider == "yookassa" and not (shop_id and secret_key):
            raise RuntimeError("Для PAYMENT_PROVIDER=yookassa нужны YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY")
        return_url = os.getenv("PAYMENT_RETURN_URL", "").strip()
        if return_url:
            rules["payment_return_url"] = return_url
        email_sender = os.getenv("EMAIL_SENDER", "").strip().lower()
        if email_sender not in ("", "fake", "smtp"):
            raise RuntimeError("EMAIL_SENDER: пусто, fake или smtp")
        sms_sender = os.getenv("SMS_SENDER", "").strip().lower()
        if sms_sender not in ("", "fake", "smsru"):
            raise RuntimeError("SMS_SENDER: пусто, fake или smsru")
        rules["email_sender"], rules["sms_sender"] = email_sender, sms_sender
        for name in STRING_SETTINGS:
            value = os.getenv(name.upper(), "").strip()
            if value:
                rules[name] = value
        if email_sender == "smtp" and not (rules.get("smtp_host") and rules.get("smtp_from")):
            raise RuntimeError("Для EMAIL_SENDER=smtp нужны SMTP_HOST и SMTP_FROM")
        if sms_sender == "smsru" and not rules.get("smsru_api_id"):
            raise RuntimeError("Для SMS_SENDER=smsru нужен SMSRU_API_ID")
        if rules.get("pricing", "tariffs") not in ("tariffs", "flat"):
            raise RuntimeError("PRICING: tariffs или flat")
        if rules.get("npd_check", "fns") not in ("fns", "fake"):
            raise RuntimeError("NPD_CHECK: fns или fake")
        if rules.get("dev_fixed_code") and "fake" not in (email_sender, sms_sender):
            raise RuntimeError("DEV_FIXED_CODE допустим только с фейковыми отправителями")
        return cls(
            bot_token=token,
            payment_provider=provider,
            yookassa_shop_id=shop_id,
            yookassa_secret_key=secret_key,
            db_path=os.getenv("DB_PATH", "smena.db"),
            admin_ids=admins,
            timezone=os.getenv("TZ", "Europe/Moscow"),
            api_host=os.getenv("API_HOST", "127.0.0.1"),
            **rules,
        )
