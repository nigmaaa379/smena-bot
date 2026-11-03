"""Сборка aiohttp-приложения API."""
from __future__ import annotations

from aiohttp import web

from ..services.container import Services
from .context import CTX, ApiContext
from .middlewares import auth_middleware, errors_middleware, on_prepare, rate_limit_middleware
from .notifier import Notifier, NullNotifier
from .routes import (admin, auth, bookings, business, control, crashes, documents, escrow, identities, meta, profile,
                     shifts, support, wallet)

MAX_BODY_BYTES = 64 * 1024  # формы приложения маленькие; большие тела — отказ 413


def create_app(services: Services, *, notifier: Notifier | None = None, bot_username: str = "",
               context: ApiContext | None = None) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY_BYTES,
                          middlewares=[errors_middleware, auth_middleware, rate_limit_middleware])
    app[CTX] = context or ApiContext(services, notifier=notifier or NullNotifier(), bot_username=bot_username)
    app.on_response_prepare.append(on_prepare)
    for module in (meta, auth, identities, profile, shifts, bookings, escrow, wallet, documents, support, admin,
                   control, business, crashes):
        app.add_routes(module.routes)
    return app


async def start_api(app: web.Application, host: str, port: int) -> web.AppRunner:
    """Запуск рядом с ботом в том же event loop (общее подключение к SQLite)."""
    runner = web.AppRunner(app, access_log=None)  # access-лог без токенов и персональных данных
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner
