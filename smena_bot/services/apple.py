"""Sign in with Apple: проверка identity token (JWT RS256) на сервере.

Подпись проверяем открытыми ключами Apple (JWKS, кэш на 12 часов) без сторонних библиотек:
RSASSA-PKCS1-v1_5 + SHA-256 сравнивается с эталонным блоком целиком. Затем — iss, aud (bundle id),
exp и nonce: приложение передаёт исходный nonce, в токене — его SHA-256."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import aiohttp

from ..config import Settings
from .errors import DomainError

log = logging.getLogger(__name__)

ISSUER = "https://appleid.apple.com"
KEYS_URL = "https://appleid.apple.com/auth/keys"
KEYS_TTL_S = 12 * 3600
LEEWAY_S = 60
# DigestInfo SHA-256 (RFC 8017, 9.2): префикс перед хэшем в блоке подписи
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


class AppleTokenInvalid(DomainError):
    code = "apple_token_invalid"


@dataclass(frozen=True)
class AppleIdentity:
    subject: str
    email: str
    private_email: bool


def b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def rsa_verify(message: bytes, signature: bytes, n: int, e: int) -> bool:
    size = (n.bit_length() + 7) // 8
    if len(signature) != size or size < 256:  # ключи Apple — 2048 бит
        return False
    em = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    digest_info = SHA256_PREFIX + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    return hmac.compare_digest(em, expected)


KeyFetcher = Callable[[], Awaitable[list[dict[str, Any]]]]


async def fetch_apple_keys() -> list[dict[str, Any]]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(KEYS_URL) as resp:
                body = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        log.warning("apple keys fetch failed: %s", type(err).__name__)
        raise AppleTokenInvalid("Apple не ответил. Попробуйте ещё раз.") from None
    keys = body.get("keys") if isinstance(body, dict) else None
    if not isinstance(keys, list):
        raise AppleTokenInvalid("Apple не ответил. Попробуйте ещё раз.")
    return keys


class AppleVerifier:
    def __init__(self, settings: Settings, fetch_keys: KeyFetcher = fetch_apple_keys,
                 now: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.fetch_keys = fetch_keys
        self.now = now
        self._keys: dict[str, tuple[int, int]] = {}
        self._fetched_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.settings.apple_fake or self.settings.apple_audience_set)

    async def verify(self, token: str, nonce: str) -> AppleIdentity:
        if self.settings.apple_fake and token.startswith("fake:"):
            # Разработка: «fake:<sub>:<email>» — только при APPLE_FAKE=1.
            _, sub, email = (token.split(":", 2) + ["", ""])[:3]
            return AppleIdentity(sub or "dev", email, False)
        if not self.settings.apple_audience_set:
            raise AppleTokenInvalid("Вход через Apple не настроен.")
        parts = token.split(".")
        if len(parts) != 3 or len(token) > 8192:
            raise AppleTokenInvalid("Некорректный токен Apple.")
        try:
            header = json.loads(b64url(parts[0]))
            claims = json.loads(b64url(parts[1]))
            signature = b64url(parts[2])
        except (ValueError, UnicodeDecodeError):
            raise AppleTokenInvalid("Некорректный токен Apple.") from None
        if not isinstance(header, dict) or not isinstance(claims, dict) or header.get("alg") != "RS256":
            raise AppleTokenInvalid("Некорректный токен Apple.")
        key = await self._key(str(header.get("kid", "")))
        if key is None or not rsa_verify(f"{parts[0]}.{parts[1]}".encode(), signature, *key):
            raise AppleTokenInvalid("Подпись токена Apple не прошла проверку.")
        self._check_claims(claims, nonce)
        email = str(claims.get("email") or "").lower()
        private = str(claims.get("is_private_email", "")).lower() == "true"
        return AppleIdentity(str(claims["sub"]), email, private)

    def _check_claims(self, claims: dict[str, Any], nonce: str) -> None:
        now = self.now()
        if claims.get("iss") != ISSUER:
            raise AppleTokenInvalid("Токен выпущен не Apple.")
        if claims.get("aud") not in self.settings.apple_audience_set:
            raise AppleTokenInvalid("Токен Apple выпущен для другого приложения.")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or exp + LEEWAY_S < now:
            raise AppleTokenInvalid("Токен Apple устарел. Войдите ещё раз.")
        if not claims.get("sub"):
            raise AppleTokenInvalid("Некорректный токен Apple.")
        expected = hashlib.sha256(nonce.encode()).hexdigest()
        if not nonce or not hmac.compare_digest(str(claims.get("nonce", "")), expected):
            raise AppleTokenInvalid("Токен Apple не относится к этому входу.")

    async def _key(self, kid: str) -> tuple[int, int] | None:
        stale = self.now() - self._fetched_at > KEYS_TTL_S
        if stale or kid not in self._keys:
            # Новый kid — Apple мог сменить ключи; но не чаще раза в минуту, чтобы не DoS-ить Apple.
            if stale or self.now() - self._fetched_at > 60:
                self._keys = self._parse(await self.fetch_keys())
                self._fetched_at = self.now()
        return self._keys.get(kid)

    @staticmethod
    def _parse(keys: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
        parsed = {}
        for key in keys:
            if key.get("kty") != "RSA" or not key.get("kid"):
                continue
            try:
                parsed[key["kid"]] = (int.from_bytes(b64url(key["n"]), "big"), int.from_bytes(b64url(key["e"]), "big"))
            except (KeyError, ValueError, TypeError):
                continue
        return parsed
