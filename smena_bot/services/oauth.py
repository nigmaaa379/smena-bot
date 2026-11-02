"""Вход через Яндекс ID и VK ID: OAuth 2.0 Authorization Code + PKCE.

Код авторизации обменивается на сервере — секрет приложения Яндекса не попадает в телефон.
Провайдер возвращает пользователя на /api/v1/auth/oauth/<provider>/callback, сервер узнаёт, кто это,
и перенаправляет в приложение (nasmenu://auth) с одноразовым кодом завершения."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlencode

import aiohttp

from ..config import Settings
from .errors import DomainError

log = logging.getLogger(__name__)

TIMEOUT_S = 15


class OAuthFailed(DomainError):
    code = "oauth_failed"


@dataclass(frozen=True)
class OAuthProfile:
    subject: str
    display: str
    profile: dict[str, str] = field(default_factory=dict)


class OAuthProvider(Protocol):
    name: str

    def authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str: ...

    async def fetch_profile(self, *, code: str, code_verifier: str, redirect_uri: str,
                            params: dict[str, str]) -> OAuthProfile: ...


def code_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _full_name(first: Any, last: Any) -> str:
    return " ".join(str(p).strip() for p in (last, first) if p and str(p).strip())


def _birth_date(raw: Any) -> str:
    """Яндекс: ГГГГ-ММ-ДД, VK: ДД.ММ.ГГГГ. Приводим к ISO; неполные даты не берём."""
    if not raw or not isinstance(raw, str):
        return ""
    parts = raw.replace(".", "-").split("-")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return ""
    if len(parts[0]) == 4:
        year, month, day = parts
    else:
        day, month, year = parts
    if year == "0000" or len(year) != 4:
        return ""
    return f"{year}-{int(month):02d}-{int(day):02d}"


def _phone(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    return ""


async def _request(method: str, url: str, **kwargs) -> dict[str, Any]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
            async with http.request(method, url, **kwargs) as resp:
                body = await resp.json(content_type=None)
                status = resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        log.warning("oauth request %s failed: %s", url.split("?")[0], type(err).__name__)
        raise OAuthFailed("Сервис входа не ответил. Попробуйте ещё раз.") from None
    if status >= 400 or not isinstance(body, dict) or body.get("error"):
        error = body.get("error") if isinstance(body, dict) else None
        log.warning("oauth %s rejected: %s %s", url.split("?")[0], status, error)
        raise OAuthFailed("Не удалось войти. Попробуйте ещё раз.")
    return body


class YandexProvider:
    name = "yandex"
    AUTHORIZE = "https://oauth.yandex.ru/authorize"
    TOKEN = "https://oauth.yandex.ru/token"
    INFO = "https://login.yandex.ru/info"

    def __init__(self, client_id: str, client_secret: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret

    def authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        return self.AUTHORIZE + "?" + urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri,
            "state": state, "code_challenge": code_challenge, "code_challenge_method": "S256",
            "force_confirm": "no",
        })

    async def fetch_profile(self, *, code: str, code_verifier: str, redirect_uri: str,
                            params: dict[str, str]) -> OAuthProfile:
        token = await _request("POST", self.TOKEN, data={
            "grant_type": "authorization_code", "code": code, "client_id": self.client_id,
            "client_secret": self.client_secret, "code_verifier": code_verifier,
        })
        access = token.get("access_token")
        if not access:
            raise OAuthFailed("Не удалось войти через Яндекс ID.")
        info = await _request("GET", self.INFO, params={"format": "json"},
                              headers={"Authorization": f"OAuth {access}"})
        subject = str(info.get("id") or "")
        if not subject:
            raise OAuthFailed("Яндекс ID не вернул идентификатор пользователя.")
        email = str(info.get("default_email") or "").lower()
        phone = _phone((info.get("default_phone") or {}).get("number"))
        name = _full_name(info.get("first_name"), info.get("last_name")) or str(info.get("real_name") or "")
        return OAuthProfile(subject, email or str(info.get("login") or name), {
            "full_name": name, "email": email, "phone": phone, "birth_date": _birth_date(info.get("birthday")),
        })


class VkProvider:
    """VK ID (id.vk.com): OAuth 2.1, PKCE обязателен, client_secret для обмена не нужен."""

    name = "vk"
    AUTHORIZE = "https://id.vk.com/authorize"
    TOKEN = "https://id.vk.com/oauth2/auth"
    INFO = "https://id.vk.com/oauth2/user_info"

    def __init__(self, client_id: str) -> None:
        self.client_id = client_id

    def authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        return self.AUTHORIZE + "?" + urlencode({
            "response_type": "code", "client_id": self.client_id, "redirect_uri": redirect_uri,
            "state": state, "code_challenge": code_challenge, "code_challenge_method": "S256",
            "scope": "email phone", "lang_id": "0",
        })

    async def fetch_profile(self, *, code: str, code_verifier: str, redirect_uri: str,
                            params: dict[str, str]) -> OAuthProfile:
        device_id = params.get("device_id", "")
        if not device_id:
            raise OAuthFailed("VK ID не передал устройство. Попробуйте ещё раз.")
        token = await _request("POST", self.TOKEN, data={
            "grant_type": "authorization_code", "code": code, "code_verifier": code_verifier,
            "client_id": self.client_id, "device_id": device_id, "redirect_uri": redirect_uri,
            "state": params.get("state", ""),
        })
        access = token.get("access_token")
        if not access:
            raise OAuthFailed("Не удалось войти через VK ID.")
        info = await _request("POST", self.INFO, data={"client_id": self.client_id, "access_token": access})
        user = info.get("user") or {}
        subject = str(user.get("user_id") or token.get("user_id") or "")
        if not subject:
            raise OAuthFailed("VK ID не вернул идентификатор пользователя.")
        name = _full_name(user.get("first_name"), user.get("last_name"))
        email = str(user.get("email") or "").lower()
        return OAuthProfile(subject, name or email or f"id{subject}", {
            "full_name": name, "email": email, "phone": _phone(user.get("phone")),
            "birth_date": _birth_date(user.get("birthday")),
        })


class FakeProvider:
    """Разработка: «провайдер» сразу возвращает пользователя на callback. Код = будущий subject."""

    def __init__(self, name: str, settings: Settings) -> None:
        self.name = name
        self.settings = settings

    def authorize_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        return redirect_uri + "?" + urlencode({"code": f"fake-{self.name}-user", "state": state,
                                               "device_id": "dev"})

    async def fetch_profile(self, *, code: str, code_verifier: str, redirect_uri: str,
                            params: dict[str, str]) -> OAuthProfile:
        if not code.startswith("fake-"):
            raise OAuthFailed("Не удалось войти.")
        title = "Яндекс" if self.name == "yandex" else "VK"
        return OAuthProfile(code, f"Тестовый пользователь {title}", {
            "full_name": "Тестов Тест Тестович", "email": f"{code}@example.com", "birth_date": "1999-04-12",
        })


def build_oauth_providers(settings: Settings) -> dict[str, OAuthProvider]:
    if settings.oauth_fake:
        return {name: FakeProvider(name, settings) for name in ("yandex", "vk")}
    providers: dict[str, OAuthProvider] = {}
    if settings.yandex_client_id and settings.yandex_client_secret:
        providers["yandex"] = YandexProvider(settings.yandex_client_id, settings.yandex_client_secret)
    if settings.vk_client_id:
        providers["vk"] = VkProvider(settings.vk_client_id)
    return providers
