from __future__ import annotations

from typing import Any, Iterable

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY,           -- Telegram ID или id аккаунта (accounts)
    role            TEXT NOT NULL CHECK (role IN ('worker', 'employer')),
    full_name       TEXT NOT NULL,
    phone           TEXT NOT NULL,
    region          TEXT NOT NULL,
    city            TEXT NOT NULL,
    inn             TEXT NOT NULL,
    birth_date      TEXT,                          -- только для исполнителей
    company_name    TEXT,                          -- только для работодателей
    verified        INTEGER NOT NULL DEFAULT 0,    -- работодатель проверен админом
    blocked         INTEGER NOT NULL DEFAULT 0,
    strikes         INTEGER NOT NULL DEFAULT 0,
    notify_new      INTEGER NOT NULL DEFAULT 1,    -- уведомлять о новых сменах в городе
    rating_sum      INTEGER NOT NULL DEFAULT 0,
    rating_count    INTEGER NOT NULL DEFAULT 0,
    consent_at      TEXT NOT NULL,                 -- согласие на обработку ПДн (152-ФЗ)
    deleted         INTEGER NOT NULL DEFAULT 0,    -- согласие отозвано, данные обезличены
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shifts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    employer_id     INTEGER NOT NULL REFERENCES users(id),
    title           TEXT NOT NULL,
    category        TEXT NOT NULL,
    region          TEXT NOT NULL,
    city            TEXT NOT NULL,
    address         TEXT NOT NULL,
    lat             REAL NOT NULL,
    lon             REAL NOT NULL,
    starts_at       TEXT NOT NULL,
    ends_at         TEXT NOT NULL,
    pay             INTEGER NOT NULL,              -- оплата за смену, ₽
    slots           INTEGER NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'cancelled', 'closed')),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shifts_city_start ON shifts(city, starts_at);

CREATE TABLE IF NOT EXISTS bookings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id        INTEGER NOT NULL REFERENCES shifts(id),
    worker_id       INTEGER NOT NULL REFERENCES users(id),
    status          TEXT NOT NULL CHECK (status IN
                    ('booked', 'cancelled', 'late_cancel', 'checked_in', 'checked_out',
                     'completed', 'no_show', 'shift_cancelled')),
    created_at      TEXT NOT NULL,
    cancelled_at    TEXT,
    checkin_at      TEXT,
    checkout_at     TEXT,
    reminded        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bookings_worker ON bookings(worker_id);
CREATE INDEX IF NOT EXISTS idx_bookings_shift ON bookings(shift_id);

CREATE TABLE IF NOT EXISTS payouts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
    worker_id       INTEGER NOT NULL REFERENCES users(id),
    amount          INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'paid')),
    created_at      TEXT NOT NULL,
    paid_at         TEXT
);

CREATE TABLE IF NOT EXISTS ratings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER NOT NULL REFERENCES bookings(id),
    from_id         INTEGER NOT NULL REFERENCES users(id),
    to_id           INTEGER NOT NULL REFERENCES users(id),
    score           INTEGER NOT NULL CHECK (score BETWEEN 1 AND 5),
    created_at      TEXT NOT NULL,
    UNIQUE (booking_id, from_id)
);
"""


# Миграции поверх SCHEMA. Номер версии хранится в PRAGMA user_version.
# Добавляйте только в конец списка; уже применённые миграции не меняйте.
MIGRATIONS: list[str] = [
    # 1: код для отметки прихода без геопозиции
    "ALTER TABLE shifts ADD COLUMN checkin_code TEXT NOT NULL DEFAULT ''",
    # 2: банк для выплат по СБП и аудит отметки «выплачено»
    """
    ALTER TABLE users ADD COLUMN payout_bank TEXT;
    ALTER TABLE payouts ADD COLUMN paid_by INTEGER;
    CREATE INDEX IF NOT EXISTS idx_payouts_worker ON payouts(worker_id, status);
    CREATE INDEX IF NOT EXISTS idx_payouts_status ON payouts(status, created_at);
    """,
    # 3: рейтинг пересчитывается триггером атомарно вместе со вставкой оценки
    """
    CREATE TRIGGER IF NOT EXISTS trg_ratings_apply AFTER INSERT ON ratings
    BEGIN
        UPDATE users SET rating_sum = rating_sum + NEW.score, rating_count = rating_count + 1
        WHERE id = NEW.to_id;
    END;
    """,
    # 4: вход в iOS-приложение через Telegram и сессии приложения (храним только хэши секретов)
    """
    CREATE TABLE IF NOT EXISTS app_logins (
        id              TEXT PRIMARY KEY,              -- публичный id, уходит в deep-link бота
        secret_hash     TEXT NOT NULL,                 -- sha256 секрета опроса (секрет знает только приложение)
        telegram_id     INTEGER,                       -- кто подтвердил вход в боте
        status          TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'approved', 'denied', 'consumed')),
        created_at      TEXT NOT NULL,
        expires_at      TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS app_sessions (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash      TEXT NOT NULL UNIQUE,          -- sha256 токена; сам токен не храним
        telegram_id     INTEGER NOT NULL,
        created_at      TEXT NOT NULL,
        expires_at      TEXT NOT NULL,
        last_used_at    TEXT NOT NULL,
        revoked         INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_app_sessions_user ON app_sessions(telegram_id);
    """,
    # 5: счётчик неверных кодов отметки — 4 цифры нельзя перебирать
    "ALTER TABLE bookings ADD COLUMN code_attempts INTEGER NOT NULL DEFAULT 0",
    # 6: безопасная сделка — оплата смены заранее, споры, автоматические выплаты через провайдера
    """
    ALTER TABLE shifts ADD COLUMN funded INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE IF NOT EXISTS escrow_deposits (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        shift_id            INTEGER NOT NULL REFERENCES shifts(id),
        employer_id         INTEGER NOT NULL REFERENCES users(id),
        amount              INTEGER NOT NULL,          -- фонд оплаты исполнителям: pay × slots, ₽
        fee                 INTEGER NOT NULL DEFAULT 0, -- комиссия сервиса, ₽
        status              TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'succeeded', 'cancelled', 'settled')),
        provider            TEXT NOT NULL,
        provider_payment_id TEXT UNIQUE,
        provider_deal_id    TEXT,
        confirmation_url    TEXT,
        refunded_amount     INTEGER NOT NULL DEFAULT 0,
        provider_refund_id  TEXT,
        created_at          TEXT NOT NULL,
        paid_at             TEXT,
        settled_at          TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_deposits_live ON escrow_deposits(shift_id) WHERE status != 'cancelled';
    CREATE INDEX IF NOT EXISTS idx_deposits_status ON escrow_deposits(status);
    CREATE TABLE IF NOT EXISTS disputes (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        booking_id          INTEGER NOT NULL UNIQUE REFERENCES bookings(id),
        opened_by           INTEGER NOT NULL REFERENCES users(id),
        opened_role         TEXT NOT NULL CHECK (opened_role IN ('worker', 'employer')),
        reason              TEXT NOT NULL,
        comment             TEXT NOT NULL DEFAULT '',
        status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
        resolution          TEXT CHECK (resolution IN ('worker', 'employer', 'split')),
        worker_amount       INTEGER,
        resolution_comment  TEXT,
        resolved_by         INTEGER,
        created_at          TEXT NOT NULL,
        resolved_at         TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_disputes_status ON disputes(status, created_at);
    ALTER TABLE payouts ADD COLUMN provider_payout_id TEXT;
    ALTER TABLE payouts ADD COLUMN payout_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE payouts ADD COLUMN payout_error TEXT;
    """,
    # 7: аккаунты независимо от Telegram — вход по почте, SMS, Яндекс ID, VK ID, Apple; refresh-токены
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id              INTEGER PRIMARY KEY AUTOINCREMENT, -- id аккаунтов не из Telegram: от 2^52
        created_at      TEXT NOT NULL
    );
    INSERT INTO sqlite_sequence (name, seq)
        SELECT 'accounts', 4503599627370496
        WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'accounts');
    CREATE TABLE IF NOT EXISTS identities (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id         INTEGER NOT NULL,              -- id аккаунта (= users.id после регистрации)
        provider        TEXT NOT NULL CHECK (provider IN ('telegram', 'email', 'phone', 'yandex', 'vk', 'apple')),
        subject         TEXT NOT NULL,                 -- Telegram ID, e-mail, +7…, id у провайдера
        display         TEXT NOT NULL DEFAULT '',      -- что показать в профиле: почта, телефон, имя
        profile         TEXT,                          -- JSON от провайдера для автозаполнения анкеты
        created_at      TEXT NOT NULL,
        last_login_at   TEXT,
        UNIQUE (provider, subject)
    );
    CREATE INDEX IF NOT EXISTS idx_identities_user ON identities(user_id);
    INSERT OR IGNORE INTO identities (user_id, provider, subject, created_at)
        SELECT id, 'telegram', CAST(id AS TEXT), created_at FROM users WHERE id > 0 AND deleted = 0;
    CREATE TABLE IF NOT EXISTS otp_challenges (
        id              TEXT PRIMARY KEY,
        channel         TEXT NOT NULL CHECK (channel IN ('email', 'phone')),
        destination     TEXT NOT NULL,                 -- нормализованный адрес или номер
        code_hash       TEXT NOT NULL,
        attempts        INTEGER NOT NULL DEFAULT 0,
        status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'consumed', 'failed')),
        link_user_id    INTEGER,                       -- привязка к уже вошедшему аккаунту
        created_at      TEXT NOT NULL,
        expires_at      TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_otp_destination ON otp_challenges(destination, created_at);
    ALTER TABLE app_logins ADD COLUMN provider TEXT NOT NULL DEFAULT 'telegram';
    ALTER TABLE app_logins ADD COLUMN subject TEXT;
    ALTER TABLE app_logins ADD COLUMN display TEXT NOT NULL DEFAULT '';
    ALTER TABLE app_logins ADD COLUMN profile TEXT;
    ALTER TABLE app_logins ADD COLUMN link_user_id INTEGER;
    ALTER TABLE app_logins ADD COLUMN pkce_verifier TEXT;
    ALTER TABLE app_logins ADD COLUMN completion_hash TEXT;
    ALTER TABLE app_sessions RENAME COLUMN telegram_id TO user_id;
    ALTER TABLE app_sessions ADD COLUMN method TEXT NOT NULL DEFAULT 'telegram';
    ALTER TABLE app_sessions ADD COLUMN refresh_hash TEXT;
    ALTER TABLE app_sessions ADD COLUMN prev_refresh_hash TEXT;
    ALTER TABLE app_sessions ADD COLUMN refreshed_at TEXT;
    ALTER TABLE app_sessions ADD COLUMN refresh_expires_at TEXT;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_app_sessions_refresh ON app_sessions(refresh_hash);
    CREATE INDEX IF NOT EXISTS idx_app_sessions_prev ON app_sessions(prev_refresh_hash);
    """,
    # 8: исполнители — только самозанятые или ИП (проверка в ФНС); реквизиты компаний для договоров
    """
    ALTER TABLE users ADD COLUMN tax_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (tax_status IN ('pending', 'confirmed', 'not_registered', 'error'));
    ALTER TABLE users ADD COLUMN tax_form TEXT CHECK (tax_form IN ('npd', 'ip'));
    ALTER TABLE users ADD COLUMN tax_ogrnip TEXT;
    ALTER TABLE users ADD COLUMN tax_checked_at TEXT;
    CREATE INDEX IF NOT EXISTS idx_users_tax ON users(role, tax_status, tax_checked_at);
    CREATE TABLE IF NOT EXISTS companies (
        user_id             INTEGER PRIMARY KEY REFERENCES users(id),
        legal_form          TEXT NOT NULL CHECK (legal_form IN ('ooo', 'ip')),
        inn                 TEXT NOT NULL,
        kpp                 TEXT NOT NULL DEFAULT '',
        ogrn                TEXT NOT NULL,             -- ОГРН или ОГРНИП
        full_name           TEXT NOT NULL,
        short_name          TEXT NOT NULL,
        legal_address       TEXT NOT NULL DEFAULT '',
        registry_status     TEXT NOT NULL DEFAULT '',  -- статус в ЕГРЮЛ/ЕГРИП на момент проверки
        source              TEXT NOT NULL CHECK (source IN ('registry', 'manual')),
        signatory_name      TEXT NOT NULL,
        signatory_position  TEXT NOT NULL,
        signatory_basis     TEXT NOT NULL CHECK (signatory_basis IN ('charter', 'power_of_attorney', 'egrip')),
        signatory_doc       TEXT NOT NULL DEFAULT '',  -- номер и дата доверенности
        bik                 TEXT NOT NULL,
        bank_name           TEXT NOT NULL,
        account             TEXT NOT NULL,
        corr_account        TEXT NOT NULL,
        doc_email           TEXT NOT NULL,
        checked_at          TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    );
    """,
    # 9: кошелёк — сохранённые карты, СБП и карты для выплат, баланс компании с пополнением по счёту
    """
    CREATE TABLE IF NOT EXISTS payment_methods (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        purpose             TEXT NOT NULL CHECK (purpose IN ('payment', 'payout')),
        type                TEXT NOT NULL CHECK (type IN ('card', 'sbp')),
        status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('pending', 'active', 'removed')),
        provider            TEXT NOT NULL,
        token               TEXT,                      -- id сохранённой карты / payout_token; номер карты не храним
        title               TEXT NOT NULL,             -- «Visa •• 4242», «СБП · Т-Банк · +7 999 ***-**-12»
        card_last4          TEXT,
        card_type           TEXT,
        bank                TEXT,
        phone               TEXT,
        is_default          INTEGER NOT NULL DEFAULT 0,
        provider_ref        TEXT,                      -- id привязки у провайдера или хеш ключа страницы виджета
        confirmation_url    TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_methods_user ON payment_methods(user_id, purpose, status);
    CREATE INDEX IF NOT EXISTS idx_methods_ref ON payment_methods(provider_ref);
    CREATE TABLE IF NOT EXISTS balances (
        user_id             INTEGER PRIMARY KEY REFERENCES users(id),
        available           INTEGER NOT NULL DEFAULT 0 CHECK (available >= 0),
        updated_at          TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS balance_entries (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        amount              INTEGER NOT NULL,          -- со знаком: + зачисление, − списание
        kind                TEXT NOT NULL CHECK (kind IN ('topup', 'funding', 'refund', 'adjustment')),
        shift_id            INTEGER,
        topup_id            INTEGER,
        comment             TEXT NOT NULL DEFAULT '',
        created_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_balance_entries_user ON balance_entries(user_id, id);
    CREATE TABLE IF NOT EXISTS topups (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        amount              INTEGER NOT NULL CHECK (amount > 0),
        status              TEXT NOT NULL DEFAULT 'awaiting' CHECK (status IN ('awaiting', 'paid', 'cancelled')),
        number              TEXT NOT NULL UNIQUE,
        bank_ref            TEXT,
        confirmed_by        INTEGER,
        created_at          TEXT NOT NULL,
        paid_at             TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_topups_status ON topups(status, id);
    ALTER TABLE escrow_deposits ADD COLUMN source TEXT NOT NULL DEFAULT 'checkout'
        CHECK (source IN ('checkout', 'card', 'balance'));
    ALTER TABLE escrow_deposits ADD COLUMN method_id INTEGER;
    ALTER TABLE payouts ADD COLUMN method_id INTEGER;
    INSERT INTO payment_methods (user_id, purpose, type, status, provider, title, bank, phone, is_default,
                                 created_at, updated_at)
        SELECT id, 'payout', 'sbp', 'active', 'sbp',
               'СБП · ' || payout_bank || ' · +7 ' || substr(phone, 3, 3) || ' ***-**-' || substr(phone, -2),
               payout_bank, phone, 1, created_at, created_at
        FROM users WHERE role = 'worker' AND deleted = 0 AND payout_bank IS NOT NULL AND payout_bank != ''
             AND length(phone) = 12;
    """,
    # 10: документы (оферта, договор, акт, счёт) и журнал простой электронной подписи
    """
    CREATE TABLE IF NOT EXISTS documents (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        kind                TEXT NOT NULL CHECK (kind IN ('offer', 'contract', 'act', 'invoice')),
        number              TEXT NOT NULL UNIQUE,
        title               TEXT NOT NULL,
        status              TEXT NOT NULL CHECK (status IN ('signed', 'awaiting', 'cancelled', 'issued', 'paid')),
        employer_id         INTEGER,
        worker_id           INTEGER,
        shift_id            INTEGER,
        booking_id          INTEGER,
        topup_id            INTEGER,
        amount              INTEGER NOT NULL DEFAULT 0,
        content             TEXT NOT NULL,             -- снимок данных документа (JSON) на момент создания
        content_hash        TEXT NOT NULL,             -- SHA-256 канонического JSON снимка
        version             TEXT NOT NULL DEFAULT '',  -- редакция оферты
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_documents_employer ON documents(employer_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_documents_worker ON documents(worker_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_documents_booking ON documents(booking_id);
    CREATE TABLE IF NOT EXISTS signatures (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id         INTEGER NOT NULL REFERENCES documents(id),
        party               TEXT NOT NULL CHECK (party IN ('worker', 'employer')),
        user_id             INTEGER NOT NULL,
        signer              TEXT NOT NULL,
        method              TEXT NOT NULL,             -- offer_accept | shift_publish | booking | confirm | sign
        channel             TEXT NOT NULL DEFAULT '',  -- app | telegram
        auth_method         TEXT NOT NULL DEFAULT '',  -- способ входа в приложение (ключ ПЭП)
        session_id          INTEGER,
        ip                  TEXT NOT NULL DEFAULT '',
        user_agent          TEXT NOT NULL DEFAULT '',
        content_hash        TEXT NOT NULL,
        signed_at           TEXT NOT NULL,
        UNIQUE (document_id, party)
    );
    """,
    # 11: push-уведомления (токены устройств) и обращения в поддержку
    """
    CREATE TABLE IF NOT EXISTS devices (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL,
        platform            TEXT NOT NULL CHECK (platform IN ('ios', 'android')),
        token               TEXT NOT NULL UNIQUE,
        environment         TEXT NOT NULL DEFAULT 'production' CHECK (environment IN ('production', 'sandbox')),
        app_version         TEXT NOT NULL DEFAULT '',
        session_id          INTEGER,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_devices_user ON devices(user_id);
    CREATE TABLE IF NOT EXISTS support_tickets (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL,
        topic               TEXT NOT NULL DEFAULT 'other',
        subject             TEXT NOT NULL,
        status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'closed')),
        booking_id          INTEGER,
        user_unread         INTEGER NOT NULL DEFAULT 0,   -- есть ответ, который пользователь ещё не открыл
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_support_user ON support_tickets(user_id, updated_at);
    CREATE INDEX IF NOT EXISTS idx_support_status ON support_tickets(status, updated_at);
    CREATE TABLE IF NOT EXISTS support_messages (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id           INTEGER NOT NULL REFERENCES support_tickets(id),
        author              TEXT NOT NULL CHECK (author IN ('user', 'support')),
        author_id           INTEGER NOT NULL,
        body                TEXT NOT NULL,
        channel             TEXT NOT NULL DEFAULT 'app',  -- app | telegram
        created_at          TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_support_messages ON support_messages(ticket_id, id);
    """,
    # 12: центр контроля — находки автоматических проверок и журнал запусков
    """
    CREATE TABLE IF NOT EXISTS control_findings (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        code                TEXT NOT NULL,                 -- правило (services/control.py RULES)
        subject             TEXT NOT NULL,                 -- объект проверки: «100:200:2027-06», id записи…
        category            TEXT NOT NULL,
        severity            TEXT NOT NULL CHECK (severity IN ('critical', 'warning', 'info')),
        title               TEXT NOT NULL,
        detail              TEXT NOT NULL DEFAULT '',
        action              TEXT NOT NULL DEFAULT '',
        user_ids            TEXT NOT NULL DEFAULT '',      -- затронутые пользователи через запятую
        shift_id            INTEGER,
        booking_id          INTEGER,
        status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'ignored')),
        first_seen_at       TEXT NOT NULL,
        last_seen_at        TEXT NOT NULL,
        resolved_at         TEXT,
        resolved_by         INTEGER,                       -- NULL — закрыта автоматически
        note                TEXT NOT NULL DEFAULT '',
        notified            INTEGER NOT NULL DEFAULT 0,    -- ушла в дайджест администраторам
        UNIQUE (code, subject)
    );
    CREATE INDEX IF NOT EXISTS idx_control_status ON control_findings(status, severity);
    CREATE TABLE IF NOT EXISTS control_runs (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at          TEXT NOT NULL,
        finished_at         TEXT NOT NULL,
        total               INTEGER NOT NULL,
        new                 INTEGER NOT NULL,
        resolved            INTEGER NOT NULL,
        failed              TEXT NOT NULL DEFAULT ''
    );
    """,
    # 13: бизнес-модель — тарифы компаний, своя команда, опции смен, мгновенные выплаты, перевод в штат
    """
    ALTER TABLE users ADD COLUMN tariff TEXT NOT NULL DEFAULT 'start';
    ALTER TABLE users ADD COLUMN tariff_points INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN tariff_until TEXT;              -- оплачено до (платные тарифы)
    ALTER TABLE users ADD COLUMN tariff_next TEXT;               -- переход с конца периода: 'start' и т.п.
    ALTER TABLE users ADD COLUMN team_code TEXT;                 -- код приглашения в свою команду
    ALTER TABLE users ADD COLUMN instant_payouts INTEGER NOT NULL DEFAULT 0;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_users_team_code ON users(team_code) WHERE team_code IS NOT NULL;
    ALTER TABLE shifts ADD COLUMN audience TEXT NOT NULL DEFAULT 'all' CHECK (audience IN ('all', 'team'));
    ALTER TABLE shifts ADD COLUMN guarantee INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE shifts ADD COLUMN urgent INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE shifts ADD COLUMN insurance INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE shifts ADD COLUMN published_at TEXT;             -- смену стало видно исполнителям
    ALTER TABLE shifts ADD COLUMN rest_notified INTEGER NOT NULL DEFAULT 1;  -- 0 — ждёт второй волны рассылки
    ALTER TABLE escrow_deposits ADD COLUMN rates TEXT;           -- ставки на момент оплаты (JSON)
    ALTER TABLE escrow_deposits ADD COLUMN fee_charged INTEGER;  -- фактическая выручка сервиса после расчёта
    ALTER TABLE payouts ADD COLUMN instant INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE payouts ADD COLUMN instant_fee INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE payouts ADD COLUMN available_at TEXT;            -- обычная выплата уходит не раньше этого времени
    UPDATE shifts SET published_at = created_at WHERE published_at IS NULL;
    CREATE TABLE IF NOT EXISTS team_members (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        employer_id         INTEGER NOT NULL REFERENCES users(id),
        worker_id           INTEGER NOT NULL REFERENCES users(id),
        source              TEXT NOT NULL CHECK (source IN ('invite', 'platform', 'auto')),
        status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed', 'hired')),
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        UNIQUE (employer_id, worker_id)
    );
    CREATE INDEX IF NOT EXISTS idx_team_worker ON team_members(worker_id, status);
    CREATE TABLE IF NOT EXISTS staff_transfers (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        employer_id         INTEGER NOT NULL REFERENCES users(id),
        worker_id           INTEGER NOT NULL REFERENCES users(id),
        fee                 INTEGER NOT NULL DEFAULT 0,          -- ₽ с НДС, списано с баланса при предложении
        hours               REAL NOT NULL DEFAULT 0,             -- часов пары на момент предложения
        message             TEXT NOT NULL DEFAULT '',
        status              TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'accepted', 'declined', 'cancelled', 'expired')),
        created_at          TEXT NOT NULL,
        decided_at          TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_transfers_worker ON staff_transfers(worker_id, status);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_pending ON staff_transfers(employer_id, worker_id)
        WHERE status = 'pending';
    CREATE TABLE balance_entries_new (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        amount              INTEGER NOT NULL,
        kind                TEXT NOT NULL CHECK (kind IN ('topup', 'funding', 'refund', 'adjustment',
                                                           'subscription', 'hire')),
        shift_id            INTEGER,
        topup_id            INTEGER,
        comment             TEXT NOT NULL DEFAULT '',
        created_at          TEXT NOT NULL
    );
    INSERT INTO balance_entries_new SELECT id, user_id, amount, kind, shift_id, topup_id, comment, created_at
        FROM balance_entries;
    DROP TABLE balance_entries;
    ALTER TABLE balance_entries_new RENAME TO balance_entries;
    CREATE INDEX IF NOT EXISTS idx_balance_entries_user ON balance_entries(user_id, id);
    """,
    # свои отчёты о падениях приложений, RuStore Push (провайдер токена), автопродление тарифа с карты
    """
    CREATE TABLE IF NOT EXISTS crash_reports (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        signature           TEXT NOT NULL UNIQUE,      -- группа одинаковых падений
        platform            TEXT NOT NULL CHECK (platform IN ('ios', 'android')),
        kind                TEXT NOT NULL CHECK (kind IN ('crash', 'anr', 'native', 'hang')),
        title               TEXT NOT NULL,             -- тип исключения или причина
        message             TEXT NOT NULL DEFAULT '',
        stack               TEXT NOT NULL DEFAULT '',  -- последний пример стека
        app_version         TEXT NOT NULL DEFAULT '',  -- версия последнего падения
        first_version       TEXT NOT NULL DEFAULT '',
        os_version          TEXT NOT NULL DEFAULT '',
        device              TEXT NOT NULL DEFAULT '',
        user_id             INTEGER,                   -- последний пострадавший (если вошёл)
        count               INTEGER NOT NULL DEFAULT 1,
        status              TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'resolved', 'ignored')),
        resolved_version    TEXT,
        first_seen          TEXT NOT NULL,
        last_seen           TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_crash_status ON crash_reports(status, last_seen);
    ALTER TABLE devices ADD COLUMN provider TEXT NOT NULL DEFAULT '';   -- apns | fcm | rustore
    UPDATE devices SET provider = CASE platform WHEN 'ios' THEN 'apns' ELSE 'fcm' END;
    ALTER TABLE users ADD COLUMN autopay_method_id INTEGER;            -- карта для автопродления тарифа
    CREATE TABLE IF NOT EXISTS subscription_charges (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        method_id           INTEGER REFERENCES payment_methods(id),
        tariff              TEXT NOT NULL,
        points              INTEGER NOT NULL DEFAULT 1,
        amount              INTEGER NOT NULL CHECK (amount > 0),       -- ₽ с НДС
        period_from         TEXT NOT NULL,                             -- оплачиваемый период начинается с
        payment_id          TEXT,
        status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'succeeded', 'failed')),
        error               TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        UNIQUE (user_id, period_from)
    );
    """,
    # 15: чеки 54-ФЗ на выручку сервиса — очередь с повторами, по одному чеку на событие
    """
    CREATE TABLE IF NOT EXISTS fiscal_receipts (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        source              TEXT NOT NULL CHECK (source IN ('deposit', 'subscription')),
        ref_id              INTEGER NOT NULL,              -- escrow_deposits.id или subscription_charges.id
        kind                TEXT NOT NULL CHECK (kind IN ('payment', 'refund')),
        payment_id          TEXT NOT NULL,                 -- платёж у провайдера, к которому относится чек
        user_id             INTEGER NOT NULL REFERENCES users(id),
        amount              INTEGER NOT NULL,
        description         TEXT NOT NULL,
        status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
        provider_receipt_id TEXT,
        attempts            INTEGER NOT NULL DEFAULT 0,
        error               TEXT,
        created_at          TEXT NOT NULL,
        updated_at          TEXT NOT NULL,
        UNIQUE (source, ref_id, kind)
    );
    CREATE INDEX IF NOT EXISTS idx_fiscal_receipts_status ON fiscal_receipts(status);
    """,
]


class Database:
    """Тонкая обёртка над aiosqlite. Все запросы — только параметризованные."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        cur = await self._conn.execute("PRAGMA user_version")
        version = (await cur.fetchone())[0]
        for number, statement in enumerate(MIGRATIONS[version:], start=version + 1):
            await self._conn.executescript(statement)
            await self._conn.execute(f"PRAGMA user_version = {number}")
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не подключена")
        return self._conn

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.lastrowid

    async def execute_rowcount(self, sql: str, params: Iterable[Any] = ()) -> int:
        cur = await self.conn.execute(sql, tuple(params))
        await self.conn.commit()
        return cur.rowcount

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> aiosqlite.Row | None:
        cur = await self.conn.execute(sql, tuple(params))
        return await cur.fetchone()

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[aiosqlite.Row]:
        cur = await self.conn.execute(sql, tuple(params))
        return list(await cur.fetchall())
