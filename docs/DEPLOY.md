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

```bash
ssh root@<IP>
git clone https://github.com/nigmaaa379/smena-bot.git /opt/smena-bot   # приватный репозиторий: deploy key или токен
cd /opt/smena-bot
bash deploy/setup.sh        # поставит Docker, создаст .env и остановится
nano .env                   # BOT_TOKEN, ADMIN_IDS, ACME_EMAIL, SUPPORT_CONTACT, PAYMENT_*
bash deploy/setup.sh        # соберёт и запустит, проверит https://api.nasmenu.ru/api/v1/health
```

Проверка вручную:

```bash
curl https://api.nasmenu.ru/api/v1/health        # {"data":{"status":"ok"}}
docker compose -f docker-compose.prod.yml ps     # bot — healthy
docker compose -f docker-compose.prod.yml logs -f bot
```

## 3. Безопасная сделка (ЮKassa)

1. В личном кабинете ЮKassa подключите «Безопасную сделку» и выплаты по СБП.
2. HTTP-уведомления: `https://api.nasmenu.ru/api/v1/payments/webhook` (события оплат, выплат и возвратов). Тело уведомления сервер перепроверяет запросом к ЮKassa, поэтому подделать оплату нельзя.
3. В `.env`: `PAYMENT_PROVIDER=yookassa`, ключи, `PAYMENT_RETURN_URL=https://api.nasmenu.ru/payment/done`.
4. Пройдите в тестовом магазине: оплата смены → подтверждение → выплата; спор → частичная выплата и возврат; отмена → возврат. Только потом ключи боевого магазина.

## 4. Документы

`deploy/site/legal/*.html` — **черновики** политики, соглашения и страницы удаления аккаунта. Впишите реквизиты в `[квадратных скобках]`, согласуйте с юристом и перезапустите caddy. Ссылки:

- https://api.nasmenu.ru/legal/privacy — политика (App Store Connect, Google Play, RuStore);
- https://api.nasmenu.ru/legal/terms — соглашение;
- https://api.nasmenu.ru/legal/delete-account — удаление аккаунта (обязательная ссылка в Google Play).

## 5. Обновление

```bash
cd /opt/smena-bot && git pull
docker compose -f docker-compose.prod.yml up -d --build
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
