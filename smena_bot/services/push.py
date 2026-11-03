"""Push-уведомления в приложения: APNs (iOS), Firebase Cloud Messaging HTTP v1 и RuStore Push (Android).

Приложение регистрирует токен устройства (`POST /api/v1/devices`); сервер шлёт пуш вместе с сообщением
в Telegram (см. `bot.handlers.admin.safe_send`), поэтому уведомления получают и аккаунты без Telegram.

APNs — JWT ES256 по ключу .p8 (APNS_KEY_ID, APNS_TEAM_ID, APNS_KEY_PATH, APNS_TOPIC = bundle id), HTTP/2.
FCM — OAuth 2.0 по сервисному аккаунту Firebase (FCM_SERVICE_ACCOUNT_PATH, JSON из консоли Firebase).
RuStore Push — для Android без сервисов Google (Huawei, телефоны без GMS): API совместим с FCM v1,
авторизация сервисным токеном проекта (RUSTORE_PROJECT_ID, RUSTORE_SERVICE_TOKEN из консоли RuStore).
Приложение само выбирает провайдера: FCM, если есть Google Play Services, иначе RuStore (`provider`).
PUSH_FAKE=1 — фейковый отправитель для разработки: ничего не шлёт, запоминает сообщения.
Токены, которые платформа отвергла (приложение удалено, токен устарел), удаляются сразу."""
from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Protocol

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .errors import DomainError

log = logging.getLogger(__name__)

PLATFORMS = ("ios", "android")
PROVIDERS = {"ios": ("apns",), "android": ("fcm", "rustore")}   # первый — по умолчанию
ENVIRONMENTS = ("production", "sandbox")
MAX_DEVICES_PER_USER = 10
TIMEOUT_S = 10
TITLE_MAX = 80
BODY_MAX = 300
APNS_HOSTS = {"production": "https://api.push.apple.com", "sandbox": "https://api.sandbox.push.apple.com"}
APNS_TOKEN_TTL_S = 40 * 60            # Apple принимает токен до часа и не чаще раза в 20 минут
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_TOKEN_URI = "https://oauth2.googleapis.com/token"
ANDROID_CHANNEL = "events"
RUSTORE_URL = "https://vkpns.rustore.ru/v1/projects/{project_id}/messages:send"
RUSTORE_MAX_BYTES = 4096              # RuStore отвергает сообщения больше 4 КБ

_IOS_TOKEN = re.compile(r"^[0-9a-f]{64,200}$")
_ANDROID_TOKEN = re.compile(r"^[A-Za-z0-9_:\-.]{20,4096}$")
_RUSTORE_TOKEN = re.compile(r"^[A-Za-z0-9_:\-.=+/]{20,4096}$")
_TAG = re.compile(r"<[^>]+>")

# post(url, headers, body) -> (HTTP-статус, тело ответа)
Post = Callable[[str, dict[str, str], bytes], Awaitable[tuple[int, str]]]


class InvalidDevice(DomainError):
    code = "validation_failed"


class Result(Enum):
    OK = "ok"
    INVALID = "invalid"     # токен больше не действует — удалить
    ERROR = "error"         # временный сбой — оставить токен


@dataclass(frozen=True)
class PushMessage:
    title: str
    body: str
    data: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Device:
    id: int
    user_id: int
    platform: str
    token: str
    environment: str
    app_version: str
    provider: str = ""

    @property
    def sender_key(self) -> str:
        """Ключ отправителя: ios и android (APNs и FCM) или rustore."""
        return "rustore" if self.provider == "rustore" else self.platform


class PushSender(Protocol):
    async def send(self, device: Device, message: PushMessage) -> Result: ...


def message_from_text(text: str, data: dict[str, str] | None = None) -> PushMessage:
    """Пуш из текста сообщения бота: первая строка — заголовок, остальное — текст (без HTML-разметки)."""
    plain = html.unescape(_TAG.sub("", text or ""))
    lines = [re.sub(r"\s+", " ", line).strip() for line in plain.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return PushMessage("НаСмену", "", data or {})
    title, rest = (lines[0], lines[1:]) if len(lines) > 1 else ("НаСмену", lines)
    return PushMessage(_clip(title, TITLE_MAX), _clip("\n".join(rest), BODY_MAX), data or {})


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwt(header: dict, claims: dict, sign: Callable[[bytes], bytes]) -> str:
    head = _b64url(json.dumps(header, separators=(",", ":")).encode())
    body = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}".encode()
    return f"{head}.{body}.{_b64url(sign(signing_input))}"


# --- APNs ---------------------------------------------------------------------------------------------

class ApnsSender:
    def __init__(self, key_pem: bytes, key_id: str, team_id: str, topic: str, *, post: Post | None = None,
                 now: Callable[[], float] = time.time) -> None:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        self._key = load_pem_private_key(key_pem, password=None)
        self.key_id, self.team_id, self.topic = key_id, team_id, topic
        self._post = post or _http2_post()
        self._now = now
        self._token: tuple[str, float] | None = None

    def provider_token(self) -> str:
        now = self._now()
        if self._token and now - self._token[1] < APNS_TOKEN_TTL_S:
            return self._token[0]
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        def sign(data: bytes) -> bytes:
            r, s = decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")   # JWS ES256: r||s, не DER

        token = _jwt({"alg": "ES256", "kid": self.key_id}, {"iss": self.team_id, "iat": int(now)}, sign)
        self._token = (token, now)
        return token

    async def send(self, device: Device, message: PushMessage) -> Result:
        payload: dict[str, Any] = {"aps": {"alert": {"title": message.title, "body": message.body},
                                           "sound": "default"}}
        payload.update(message.data)
        url = f"{APNS_HOSTS.get(device.environment, APNS_HOSTS['production'])}/3/device/{device.token}"
        headers = {"authorization": f"bearer {self.provider_token()}", "apns-topic": self.topic,
                   "apns-push-type": "alert", "apns-priority": "10"}
        status, body = await self._post(url, headers, json.dumps(payload, ensure_ascii=False).encode())
        if status == 200:
            return Result.OK
        reason = _json_field(body, "reason")
        if status == 410 or reason in ("BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"):
            return Result.INVALID
        if status == 403 and reason in ("ExpiredProviderToken", "InvalidProviderToken"):
            self._token = None
        log.warning("APNs %s: %s", status, reason or body[:200])
        return Result.ERROR


def _http2_post() -> Post:
    client = None

    async def post(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
        nonlocal client
        import httpx

        if client is None:
            client = httpx.AsyncClient(http2=True, timeout=TIMEOUT_S)
        response = await client.post(url, headers=headers, content=body)
        return response.status_code, response.text

    return post


# --- FCM ----------------------------------------------------------------------------------------------

class FcmSender:
    def __init__(self, account: dict[str, str], *, post: Post | None = None,
                 now: Callable[[], float] = time.time) -> None:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        for key in ("project_id", "client_email", "private_key"):
            if not account.get(key):
                raise RuntimeError(f"В сервисном аккаунте Firebase нет поля {key}")
        self.project_id = account["project_id"]
        self.client_email = account["client_email"]
        self.token_uri = account.get("token_uri") or FCM_TOKEN_URI
        self._key = load_pem_private_key(account["private_key"].encode(), password=None)
        self._post = post or _http1_post()
        self._now = now
        self._access: tuple[str, float] | None = None
        self._lock = asyncio.Lock()

    def assertion(self) -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        now = int(self._now())
        claims = {"iss": self.client_email, "scope": FCM_SCOPE, "aud": self.token_uri, "iat": now, "exp": now + 3600}
        return _jwt({"alg": "RS256", "typ": "JWT"}, claims,
                    lambda data: self._key.sign(data, padding.PKCS1v15(), hashes.SHA256()))

    async def access_token(self) -> str:
        async with self._lock:
            if self._access and self._now() < self._access[1]:
                return self._access[0]
            form = f"grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer&assertion={self.assertion()}"
            status, body = await self._post(self.token_uri, {"content-type": "application/x-www-form-urlencoded"},
                                            form.encode())
            token = _json_field(body, "access_token")
            if status != 200 or not token:
                raise RuntimeError(f"FCM OAuth {status}: {body[:200]}")
            expires = _json_field(body, "expires_in")
            self._access = (token, self._now() + max(60, int(expires or 3600) - 120))
            return token

    async def send(self, device: Device, message: PushMessage) -> Result:
        try:
            token = await self.access_token()
        except Exception as err:   # сеть или ключ — токен устройства не трогаем
            log.warning("FCM auth failed: %s", err)
            return Result.ERROR
        payload = {"message": {
            "token": device.token,
            "notification": {"title": message.title, "body": message.body},
            "data": {k: str(v) for k, v in message.data.items()},
            "android": {"priority": "high", "notification": {"channel_id": ANDROID_CHANNEL}},
        }}
        url = f"https://fcm.googleapis.com/v1/projects/{self.project_id}/messages:send"
        status, body = await self._post(url, {"authorization": f"Bearer {token}", "content-type": "application/json"},
                                        json.dumps(payload, ensure_ascii=False).encode())
        if status == 200:
            return Result.OK
        if status == 401:
            self._access = None
        details = (_json_field(body, "error") or {}) if body.startswith("{") else {}
        codes = {d.get("errorCode") for d in details.get("details", []) if isinstance(d, dict)}
        if status == 404 or "UNREGISTERED" in codes or (
                status == 400 and "registration token" in str(details.get("message", "")).lower()):
            return Result.INVALID
        log.warning("FCM %s: %s", status, body[:200])
        return Result.ERROR


# --- RuStore Push ---------------------------------------------------------------------------------------

class RuStoreSender:
    """RuStore Push API: тот же формат, что FCM HTTP v1, но авторизация — сервисным токеном проекта."""

    def __init__(self, project_id: str, service_token: str, *, post: Post | None = None) -> None:
        if not project_id or not service_token:
            raise RuntimeError("Для RuStore Push нужны RUSTORE_PROJECT_ID и RUSTORE_SERVICE_TOKEN")
        self.project_id = project_id
        self.service_token = service_token
        self._post = post or _http1_post()

    def payload(self, device: Device, message: PushMessage) -> bytes:
        body = message.body
        while True:
            raw = json.dumps({"message": {
                "token": device.token,
                "notification": {"title": message.title, "body": body},
                "data": {k: str(v) for k, v in message.data.items()},
                "android": {"notification": {"channel_id": ANDROID_CHANNEL}},
            }}, ensure_ascii=False).encode()
            if len(raw) <= RUSTORE_MAX_BYTES or not body:
                return raw
            body = _clip(body, max(len(body) // 2, 1)) if len(body) > 1 else ""

    async def send(self, device: Device, message: PushMessage) -> Result:
        url = RUSTORE_URL.format(project_id=self.project_id)
        status, body = await self._post(url, {"authorization": f"Bearer {self.service_token}",
                                              "content-type": "application/json"}, self.payload(device, message))
        if status == 200:
            return Result.OK
        error = (_json_field(body, "error") or {}) if body.startswith("{") else {}
        code = str(error.get("status", "")) if isinstance(error, dict) else ""
        if status == 404 or code in ("NOT_FOUND", "UNREGISTERED") or (
                status == 400 and "token" in str(error.get("message", "")).lower()):
            return Result.INVALID
        log.warning("RuStore Push %s: %s", status, code or body[:200])
        return Result.ERROR


def _http1_post() -> Post:
    async def post(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
        import aiohttp

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as session:
            async with session.post(url, headers=headers, data=body) as response:
                return response.status, await response.text()

    return post


def _json_field(body: str, name: str):
    try:
        value = json.loads(body)
    except (ValueError, TypeError):
        return None
    return value.get(name) if isinstance(value, dict) else None


# --- Фейк для разработки и тестов ------------------------------------------------------------------------

class FakePushSender:
    def __init__(self, platform: str) -> None:
        self.platform = platform
        self.sent: deque[tuple[Device, PushMessage]] = deque(maxlen=200)
        self.invalid: set[str] = set()

    async def send(self, device: Device, message: PushMessage) -> Result:
        if device.token in self.invalid:
            return Result.INVALID
        self.sent.append((device, message))
        log.info("push(fake) %s → %s: %s", device.platform, device.user_id, message.title)
        return Result.OK


def build_push_senders(settings: Settings) -> dict[str, PushSender]:
    if settings.push_fake:
        return {"ios": FakePushSender("ios"), "android": FakePushSender("android"),
                "rustore": FakePushSender("rustore")}
    senders: dict[str, PushSender] = {}
    if settings.apns_key_path and settings.apns_key_id and settings.apns_team_id and settings.apns_topic:
        try:
            with open(settings.apns_key_path, "rb") as f:
                senders["ios"] = ApnsSender(f.read(), settings.apns_key_id, settings.apns_team_id, settings.apns_topic)
        except Exception:
            log.exception("APNs: ключ %s не загружен — пуши на iOS выключены", settings.apns_key_path)
    if settings.fcm_service_account_path:
        try:
            with open(settings.fcm_service_account_path, encoding="utf-8") as f:
                senders["android"] = FcmSender(json.load(f))
        except Exception:
            log.exception("FCM: сервисный аккаунт %s не загружен — пуши на Android выключены",
                          settings.fcm_service_account_path)
    if settings.rustore_project_id and settings.rustore_service_token:
        senders["rustore"] = RuStoreSender(settings.rustore_project_id, settings.rustore_service_token)
    return senders


# --- Сервис -------------------------------------------------------------------------------------------

class PushService:
    def __init__(self, db: Database, clock: Clock, settings: Settings,
                 senders: dict[str, PushSender] | None = None) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.senders = build_push_senders(settings) if senders is None else senders

    @property
    def platforms(self) -> dict[str, bool]:
        """Куда сервер умеет слать пуши: ios (APNs), android (FCM), rustore (RuStore Push)."""
        return {p: p in self.senders for p in (*PLATFORMS, "rustore")}

    def enabled_for(self, device: Device) -> bool:
        return device.sender_key in self.senders

    async def register(self, user_id: int, platform: str, token: str, *, environment: str = "production",
                       app_version: str = "", session_id: int | None = None, provider: str = "") -> Device:
        platform = (platform or "").strip().lower()
        token = (token or "").strip()
        environment = (environment or "production").strip().lower()
        provider = (provider or "").strip().lower()
        if platform not in PLATFORMS:
            raise InvalidDevice("Платформа: ios или android.")
        provider = provider or PROVIDERS[platform][0]
        if provider not in PROVIDERS[platform]:
            raise InvalidDevice(f"Провайдер пушей для {platform}: {', '.join(PROVIDERS[platform])}.")
        if platform == "ios":
            token = token.lower()
        pattern = _IOS_TOKEN if platform == "ios" else _RUSTORE_TOKEN if provider == "rustore" else _ANDROID_TOKEN
        if not pattern.match(token):
            raise InvalidDevice("Некорректный токен устройства.")
        if environment not in ENVIRONMENTS:
            raise InvalidDevice("Окружение: production или sandbox.")
        now = self.clock.now().isoformat()
        # Токен принадлежит устройству: при входе в другой аккаунт он переезжает к новому владельцу.
        await self.db.execute(
            """INSERT INTO devices (user_id, platform, provider, token, environment, app_version, session_id,
                   created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(token) DO UPDATE SET user_id = excluded.user_id, platform = excluded.platform,
                   provider = excluded.provider, environment = excluded.environment,
                   app_version = excluded.app_version, session_id = excluded.session_id,
                   updated_at = excluded.updated_at""",
            (user_id, platform, provider, token, environment, app_version[:40], session_id, now, now))
        await self.db.execute(
            """DELETE FROM devices WHERE user_id = ? AND id NOT IN (
                   SELECT id FROM devices WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?)""",
            (user_id, user_id, MAX_DEVICES_PER_USER))
        row = await self.db.fetchone("SELECT * FROM devices WHERE token = ?", (token,))
        return _device(row)

    async def unregister(self, user_id: int, token: str) -> bool:
        token = (token or "").strip()
        removed = await self.db.execute_rowcount("DELETE FROM devices WHERE user_id = ? AND token IN (?, ?)",
                                                 (user_id, token, token.lower()))
        return removed > 0

    async def forget_user(self, user_id: int) -> None:
        await self.db.execute("DELETE FROM devices WHERE user_id = ?", (user_id,))

    async def forget_session(self, session_id: int) -> None:
        await self.db.execute("DELETE FROM devices WHERE session_id = ?", (session_id,))

    async def devices(self, user_id: int) -> list[Device]:
        rows = await self.db.fetchall("SELECT * FROM devices WHERE user_id = ? ORDER BY id", (user_id,))
        return [_device(r) for r in rows]

    async def send(self, user_id: int, message: PushMessage) -> int:
        """Отправить пуш на все устройства пользователя. Возвращает, сколько доставлено платформе."""
        if not self.senders:
            return 0
        targets = [(d, self.senders[d.sender_key]) for d in await self.devices(user_id) if self.enabled_for(d)]
        if not targets:
            return 0
        results = await asyncio.gather(*(self._send_one(sender, d, message) for d, sender in targets))
        return sum(1 for r in results if r is Result.OK)

    async def send_text(self, user_id: int, text: str, data: dict[str, str] | None = None) -> int:
        return await self.send(user_id, message_from_text(text, data))

    async def _send_one(self, sender: PushSender, device: Device, message: PushMessage) -> Result:
        try:
            result = await asyncio.wait_for(sender.send(device, message), TIMEOUT_S + 5)
        except Exception as err:
            log.warning("push to device %s failed: %s", device.id, err)
            return Result.ERROR
        if result is Result.INVALID:
            await self.db.execute("DELETE FROM devices WHERE id = ?", (device.id,))
            log.info("push token of device %s rejected — removed", device.id)
        return result


def _device(row) -> Device:
    provider = row["provider"] if "provider" in row.keys() else ""
    return Device(id=row["id"], user_id=row["user_id"], platform=row["platform"], token=row["token"],
                  environment=row["environment"], app_version=row["app_version"],
                  provider=provider or PROVIDERS.get(row["platform"], ("",))[0])
