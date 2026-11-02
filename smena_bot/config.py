from __future__ import annotations

import os
from dataclasses import dataclass, field, fields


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
    login_ttl_s: int = 300           # срок жизни ссылки входа через Telegram
    session_ttl_days: int = 30       # срок жизни сессии приложения
    # Безопасная сделка: работодатель заранее оплачивает смену, деньги у платёжного партнёра.
    payment_provider: str = ""       # "" — выключено (выплаты вручную), "fake" — разработка, "yookassa"
    escrow_required: int = 1         # 1 — смену видят исполнители только после оплаты
    escrow_fee_pct: int = 0          # комиссия сервиса сверх фонда оплаты, %
    dispute_window_h: int = 72       # исполнитель может открыть спор N часов после конца смены
    payout_max_attempts: int = 3     # после N неудачных автоматических выплат — вручную админом
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    payment_return_url: str = "https://api.nasmenu.ru/payment/done"
    # Публичные документы (отдаёт Caddy из deploy/site, см. docs/DEPLOY.md)
    privacy_url: str = "https://api.nasmenu.ru/legal/privacy"
    terms_url: str = "https://api.nasmenu.ru/legal/terms"
    support_contact: str = ""        # e-mail или @username поддержки — показывается в приложениях
    error_alerts: int = 1            # 1 — присылать администраторам ошибки сервера в Telegram

    @property
    def escrow_enabled(self) -> bool:
        return bool(self.payment_provider)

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
        for name in ("privacy_url", "terms_url", "support_contact"):
            value = os.getenv(name.upper(), "").strip()
            if value:
                rules[name] = value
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
