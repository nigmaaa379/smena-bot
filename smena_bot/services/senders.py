"""Доставка одноразовых кодов: письмо или SMS.

fake — для разработки и тестов: ничего не отправляет, запоминает последние сообщения.
smtp — любой SMTP (Яндекс 360, Unisender Go, Mail.ru для бизнеса). smsru — HTTP API SMS.ru."""
from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from collections import deque
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Protocol

import aiohttp

from ..config import Settings
from .errors import DomainError

log = logging.getLogger(__name__)

TIMEOUT_S = 15


class DeliveryFailed(DomainError):
    code = "delivery_failed"


@dataclass(frozen=True)
class Outgoing:
    channel: str
    destination: str
    text: str
    code: str


class Sender(Protocol):
    async def send_code(self, destination: str, code: str) -> None: ...


def code_text(code: str) -> str:
    return f"Код для входа в «насмену»: {code}. Никому не сообщайте его."


class FakeSender:
    def __init__(self, channel: str) -> None:
        self.channel = channel
        self.sent: deque[Outgoing] = deque(maxlen=100)

    async def send_code(self, destination: str, code: str) -> None:
        self.sent.append(Outgoing(self.channel, destination, code_text(code), code))
        log.info("dev %s code for %s: %s", self.channel, mask(destination), code)

    def last_code(self, destination: str) -> str | None:
        return next((m.code for m in reversed(self.sent) if m.destination == destination), None)


class SmtpEmailSender:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def send_code(self, destination: str, code: str) -> None:
        message = EmailMessage()
        message["Subject"] = f"{code} — код для входа в «насмену»"
        message["From"] = self.settings.smtp_from
        message["To"] = destination
        message.set_content(
            f"Здравствуйте!\n\n{code_text(code)}\nКод действует {self.settings.otp_ttl_s // 60} минут.\n\n"
            "Если вы не входили в «насмену», просто удалите это письмо."
        )
        try:
            await asyncio.wait_for(asyncio.to_thread(self._send, message), TIMEOUT_S + 5)
        except (OSError, smtplib.SMTPException, asyncio.TimeoutError) as err:
            log.warning("smtp delivery to %s failed: %s", mask(destination), type(err).__name__)
            raise DeliveryFailed("Не удалось отправить письмо. Попробуйте ещё раз через минуту.") from None

    def _send(self, message: EmailMessage) -> None:
        s = self.settings
        context = ssl.create_default_context()
        if s.smtp_starttls:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=TIMEOUT_S) as smtp:
                smtp.starttls(context=context)
                self._login_and_send(smtp, message)
        else:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=TIMEOUT_S, context=context) as smtp:
                self._login_and_send(smtp, message)

    def _login_and_send(self, smtp: smtplib.SMTP, message: EmailMessage) -> None:
        if self.settings.smtp_user:
            smtp.login(self.settings.smtp_user, self.settings.smtp_password)
        smtp.send_message(message)


class SmsRuSender:
    URL = "https://sms.ru/sms/send"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def send_code(self, destination: str, code: str) -> None:
        params = {"api_id": self.settings.smsru_api_id, "to": destination.lstrip("+"), "msg": code_text(code),
                  "json": "1"}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
                async with http.post(self.URL, data=params) as resp:
                    body = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            log.warning("sms.ru request failed: %s", type(err).__name__)
            raise DeliveryFailed("Не удалось отправить SMS. Попробуйте ещё раз через минуту.") from None
        sms = (body.get("sms") or {}).get(destination.lstrip("+"), {}) if isinstance(body, dict) else {}
        if body.get("status") != "OK" or sms.get("status") != "OK":
            log.warning("sms.ru rejected: %s %s", body.get("status_code"), sms.get("status_code"))
            raise DeliveryFailed("Не удалось отправить SMS на этот номер. Проверьте номер или войдите иначе.")


def build_sender(kind: str, channel: str, settings: Settings) -> Sender | None:
    if not kind:
        return None
    if kind == "fake":
        return FakeSender(channel)
    if kind == "smtp":
        return SmtpEmailSender(settings)
    if kind == "smsru":
        return SmsRuSender(settings)
    raise RuntimeError(f"Неизвестный отправитель: {kind}")


def mask(destination: str) -> str:
    """Почта и телефон в логах и ответах — частично скрыты."""
    if "@" in destination:
        name, _, domain = destination.partition("@")
        return (name[:2] + "•" * max(len(name) - 2, 1)) + "@" + domain
    return destination[:2] + "•" * max(len(destination) - 6, 0) + destination[-4:]
