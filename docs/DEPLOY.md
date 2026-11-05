# Запуск в продакшене

Схема: один сервер в России → Docker Compose:

| Сервис | Что делает |
|---|---|
| `bot` | Telegram-бот + REST API приложений (порт 8080 внутри сети Docker) |
| `caddy` | HTTPS для `api.nasmenu.ru` (сертификат Let's Encrypt — автоматически), проксирует `/api/*` в бота, отдаёт `/legal/*` и `/payment/done` |
| `backup` | Копия базы раз в сутки в `./backups`, хранит последние 14 |

Ошибки сервера (уровень ERROR) приходят администраторам из `ADMIN_IDS` в Telegram — не чаще раза в 10 минут на одинаковую ошибку и не больше 20 в час.

## 1. Что нужно заранее

- **VPS в РФ** (152-ФЗ: базы с ПДн граждан РФ — в России): Timeweb Cloud, Selectel, Yandex Cloud, REG.RU и т. п. Хватит 1 vCPU / 1–2 ГБ RAM / 20 ГБ SSD, Ubuntu 22.04 или 24.04.
- **Домен** `nasmenu.ru` и A-запись `api.nasmenu.ru` → IP сервера.
- **Токен бота** от @BotFather и Telegram ID администраторов (@userinfobot).
- Для безопасной сделки — `YOOKASSA_SHOP_ID` и `YOOKASSA_SECRET_KEY` (сначала тестового магазина).

## 2. Установка

### 2.1. DNS

У регистратора домена `nasmenu.ru` добавьте A-запись `api` → IP сервера (TTL 300–3600). Проверка: `dig +short api.nasmenu.ru` показывает IP. Без этого Caddy не получит сертификат.

### 2.2. Доступ сервера к приватному репозиторию (deploy key)

```bash
ssh root@<IP>
ssh-keygen -t ed25519 -N "" -f ~/.ssh/smena_deploy
cat ~/.ssh/smena_deploy.pub
```

GitHub → `nigmaaa379/smena-bot` → Settings → Deploy keys → Add deploy key, вставьте ключ (без «Allow write access»). Затем:

```bash
cat >> ~/.ssh/config <<'CFG'
Host github.com
  IdentityFile ~/.ssh/smena_deploy
CFG
git clone git@github.com:nigmaaa379/smena-bot.git /opt/smena-bot
```

### 2.3. Настройки и ключи

```bash
cd /opt/smena-bot
bash deploy/setup.sh        # поставит Docker, создаст .env и каталоги, остановится
nano .env                   # BOT_TOKEN, ADMIN_IDS, ACME_EMAIL, SUPPORT_CONTACT, секреты — см. ниже
```

Файлы ключей — в `/opt/smena-bot/data/keys/` (в контейнере это `/data/keys/`). С Mac:

```bash
scp ~/Downloads/nasmenu-bf8e6-firebase-adminsdk-*.json root@<IP>:/opt/smena-bot/data/keys/firebase-service-account.json
scp ~/Downloads/AuthKey_XXXXXXXXXX.p8 root@<IP>:/opt/smena-bot/data/keys/
```

| Переменная | Где взять |
|---|---|
| `BOT_TOKEN` | @BotFather → /newbot (или /token) |
| `ADMIN_IDS` | свой Telegram ID — @userinfobot |
| `ACME_EMAIL` | почта для писем Let's Encrypt |
| `SUPPORT_CONTACT` | почта или @username поддержки |
| `YANDEX_CLIENT_SECRET` | oauth.yandex.ru → приложение (ClientID уже вписан) |
| `VK_CLIENT_ID` | уже вписан (54879407); в VK ID → «Доступы» включите почту и телефон |
| `EMAIL_SENDER=smtp`, `SMTP_*` | Яндекс 360 / Mail.ru для бизнеса: ящик `no-reply@nasmenu.ru` и пароль приложения |
| `SMS_SENDER=smsru`, `SMSRU_API_ID` | sms.ru → API ключ, зарегистрируйте имя отправителя |
| `APNS_KEY_PATH`, `APNS_KEY_ID`, `APNS_TEAM_ID` | developer.apple.com → Keys → «+» → Apple Push Notifications service |
| `FCM_SERVICE_ACCOUNT_PATH` | уже вписан — положите JSON сервисного аккаунта Firebase |
| `RUSTORE_PROJECT_ID`, `RUSTORE_SERVICE_TOKEN` | консоль RuStore → приложение → Push-уведомления → Проекты |
| `OPERATOR_*` | реквизиты ИП/ООО владельца сервиса (оферта, договоры) |
| `PAYMENT_PROVIDER`, `YOOKASSA_*`, `RECEIPTS` | раздел 3 |
| `DADATA_API_KEY` | необязательно: dadata.ru → API-ключ (автозаполнение по ИНН) |

### 2.4. Запуск

```bash
bash deploy/setup.sh        # соберёт, проверит настройки (ops.doctor), запустит и проверит HTTPS
```

Проверка настроек отдельно — что включено и чего не хватает:

```bash
docker compose -f docker-compose.prod.yml run --rm --no-deps bot python -m smena_bot.ops.doctor
```

Проверка вручную:

```bash
curl https://api.nasmenu.ru/api/v1/health        # {"data":{"status":"ok"}}
docker compose -f docker-compose.prod.yml ps     # bot — healthy
docker compose -f docker-compose.prod.yml logs -f bot
```

## 3. Безопасная сделка и чеки (ЮKassa)

1. Подключите магазин ЮKassa на ИП/ООО, затем у менеджера: «Безопасная сделка», выплаты по СБП и на карты, **автоплатежи** (продление тарифа с сохранённой карты) — их включает только менеджер.
2. HTTP-уведомления: `https://api.nasmenu.ru/api/v1/payments/webhook` (события оплат, выплат и возвратов). Тело уведомления сервер перепроверяет запросом к ЮKassa, поэтому подделать оплату нельзя.
3. **Чеки 54-ФЗ**: ЛК → «Чеки от ЮKassa» (или своя онлайн-касса: АТОЛ Онлайн, OrangeData…) с регистрацией кассы в ФНС, сценарий «сначала платёж, потом чек». Сервер сам отправляет чеки (`POST /v3/receipts`):
   - на комиссию сервиса по смене, оплаченной картой (деньги исполнителей в чек не входят — это требование «Безопасной сделки»);
   - чек возврата на неиспользованную часть комиссии после расчёта по смене;
   - на автоплатёж за тариф.
   Пополнение баланса по счёту — безналичный расчёт между организациями, чек не нужен. Чек уходит на почту для документов компании. Если касса не ответила — повтор каждую минуту, после 10 неудач — ошибка администраторам (пробейте чек вручную в ЛК). Ставку НДС (`RECEIPT_VAT_CODE`: 11 — 22 %, 1 — без НДС) и систему налогообложения согласуйте с бухгалтером.
4. В `.env`: `PAYMENT_PROVIDER=yookassa`, `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `RECEIPTS=1`, `PAYMENT_RETURN_URL=https://api.nasmenu.ru/payment/done`.
5. Пройдите в **тестовом магазине** (ключ `test_…`): оплата смены → подтверждение → выплата; спор → частичная выплата и возврат; отмена → возврат; чеки видны в ЛК → «Чеки». Только потом ключи боевого магазина.

## 4. Документы

`deploy/site/legal/*.html` — **черновики** политики, соглашения и страницы удаления аккаунта. Впишите реквизиты в `[квадратных скобках]`, согласуйте с юристом и перезапустите caddy. Ссылки:

- https://api.nasmenu.ru/legal/privacy — политика (App Store Connect, Google Play, RuStore);
- https://api.nasmenu.ru/legal/terms — соглашение;
- https://api.nasmenu.ru/legal/delete-account — удаление аккаунта (обязательная ссылка в Google Play).

## 5. Обновление

```bash
cd /opt/smena-bot && git pull
bash deploy/setup.sh
```

Миграции базы применяются при старте бота. Перед крупным обновлением снимите внеплановую копию:

```bash
docker compose -f docker-compose.prod.yml run --rm backup python -m smena_bot.ops.backup
```

## 6. Резервные копии

- Лежат в `/opt/smena-bot/backups/smena-YYYYMMDD-HHMMSS.db.gz`, каждая проверена `PRAGMA integrity_check`.
- **Копируйте их с сервера** — иначе при потере сервера пропадут и копии. Например, `rclone` в Yandex Object Storage по cron:
  `0 4 * * * rclone copy /opt/smena-bot/backups yandex:smena-backups --max-age 48h`
- Восстановление:

```bash
docker compose -f docker-compose.prod.yml stop bot
docker compose -f docker-compose.prod.yml run --rm backup \
  python -m smena_bot.ops.backup --restore /backups/smena-20261101-030000.db.gz
docker compose -f docker-compose.prod.yml start bot
```

## 7. Мониторинг

- Внешняя проверка доступности: UptimeRobot, Яндекс Мониторинг или аналог — `GET https://api.nasmenu.ru/api/v1/health` раз в минуту, оповещение в Telegram/на почту.
- Docker сам перезапускает упавший контейнер (`restart: unless-stopped`), healthcheck помечает зависший API как `unhealthy`.
- Логи: `docker compose -f docker-compose.prod.yml logs --since 1h bot` (ротация 5×10 МБ). Access-лог API выключен — в логах нет токенов и персональных данных.

## 8. Безопасность сервера

- Вход по SSH-ключу, `PasswordAuthentication no`, отдельный пользователь вместо root.
- Открыты только 22, 80, 443 (`deploy/setup.sh` включает ufw).
- `.env` — права 600, не коммитить. Ключи ЮKassa и токен бота при утечке — перевыпустить.
- `unattended-upgrades` для обновлений безопасности ОС.
