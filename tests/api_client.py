"""Тестовый клиент REST API: настоящий aiohttp-сервер на случайном порту."""
from __future__ import annotations

from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from smena_bot.api.app import create_app
from smena_bot.api.context import CTX


class RecordingNotifier:
    """Запоминает уведомления, чтобы тест проверил, кому и что ушло."""

    def __init__(self) -> None:
        self.events: list[tuple[str, tuple]] = []

    def __getattr__(self, name: str):
        async def record(*args, **kwargs) -> None:
            self.events.append((name, args))
        return record

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


class ApiClient:
    def __init__(self, client: TestClient, notifier: RecordingNotifier) -> None:
        self.client = client
        self.notifier = notifier

    @classmethod
    async def start(cls, services, app=None) -> "ApiClient":
        notifier = RecordingNotifier()
        app = app or create_app(services, notifier=notifier, bot_username="smena_test_bot")
        client = TestClient(TestServer(app))
        await client.start_server()
        return cls(client, notifier)

    @property
    def context(self):
        return self.client.server.app[CTX]

    async def close(self) -> None:
        await self.client.close()

    async def request(self, method: str, path: str, *, token: str | None = None, json: Any = None,
                      data: bytes | None = None, headers: dict | None = None) -> tuple[int, Any, dict]:
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with self.client.request(method, path, json=json, data=data, headers=headers,
                                       allow_redirects=False) as resp:
            body = await resp.json() if resp.content_type == "application/json" else await resp.text()
            await self.context.drain()
            return resp.status, body, dict(resp.headers)

    async def login(self, telegram_id: int) -> str:
        """Полный вход как в приложении: создать вход → подтвердить в боте → обменять на токен."""
        _, body, _ = await self.post("/api/v1/auth/logins")
        login = body["data"]
        services = self.context.services
        assert await services.auth.approve(login["id"], telegram_id)
        status, body, _ = await self.post(f"/api/v1/auth/logins/{login['id']}/session", {"secret": login["secret"]})
        assert status == 201, body
        return body["data"]["access_token"]

    async def get(self, path: str, **kw):
        return await self.request("GET", path, **kw)

    async def post(self, path: str, json: Any = None, **kw):
        return await self.request("POST", path, json=json, **kw)

    async def patch(self, path: str, json: Any = None, **kw):
        return await self.request("PATCH", path, json=json, **kw)

    async def delete(self, path: str, **kw):
        return await self.request("DELETE", path, **kw)

    async def put(self, path: str, json: Any = None, **kw):
        return await self.request("PUT", path, json=json, **kw)
