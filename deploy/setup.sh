#!/usr/bin/env bash
# Первичная настройка чистого сервера Ubuntu 22.04/24.04 (запускать от root):
#   git clone https://github.com/nigmaaa379/smena-bot.git /opt/smena-bot && cd /opt/smena-bot
#   bash deploy/setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null 2>&1; then
  echo "→ ставлю Docker"
  curl -fsSL https://get.docker.com | sh
fi

echo "→ каталоги базы и резервных копий (в контейнере бот работает от uid 10001)"
mkdir -p data/keys backups
chown -R 10001:10001 data backups
chmod 750 data data/keys backups

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "→ создан .env — впишите BOT_TOKEN, ADMIN_IDS, ACME_EMAIL и платёжные ключи, затем запустите скрипт ещё раз"
  exit 0
fi

if command -v ufw >/dev/null 2>&1; then
  ufw allow OpenSSH >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443 >/dev/null
  ufw --force enable >/dev/null
fi

set -a; . ./.env; set +a
docker compose -f docker-compose.prod.yml build
echo "→ проверка настроек"
chown -R 10001:10001 data/keys
if ! docker compose -f docker-compose.prod.yml run --rm --no-deps bot python -m smena_bot.ops.doctor; then
  echo "✗ Исправьте .env и запустите скрипт ещё раз"
  exit 1
fi
docker compose -f docker-compose.prod.yml up -d
echo "→ жду запуска…"
for _ in $(seq 1 30); do
  if curl -fsS "https://${API_DOMAIN:-api.nasmenu.ru}/api/v1/health" >/dev/null 2>&1; then
    echo "✓ API работает: https://${API_DOMAIN:-api.nasmenu.ru}/api/v1/health"
    exit 0
  fi
  sleep 5
done
echo "✗ API не ответил по HTTPS. Проверьте DNS (A-запись) и логи: docker compose -f docker-compose.prod.yml logs --tail 100"
exit 1
