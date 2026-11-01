"""Проверки доступа: кто вызывает API и что ему разрешено."""
from __future__ import annotations

from aiohttp import web

from ..models import User
from ..services.auth import Principal
from .context import PRINCIPAL, ctx
from .responses import ApiError, forbidden, unauthorized


def principal(request: web.Request) -> Principal:
    found = request.get(PRINCIPAL)
    if found is None:
        raise unauthorized("Нужно войти в приложение.")
    return found


def is_admin(request: web.Request) -> bool:
    found = request.get(PRINCIPAL)
    return found is not None and found.telegram_id in ctx(request).services.settings.admin_ids


async def current_user(request: web.Request) -> User:
    user = await ctx(request).services.users.get(principal(request).telegram_id)
    if user is None:
        raise ApiError(403, "registration_required", "Сначала заполните профиль.")
    return user


async def current_worker(request: web.Request) -> User:
    user = await current_user(request)
    if not user.is_worker:
        raise forbidden("Доступно только исполнителям.")
    return user


async def current_employer(request: web.Request) -> User:
    user = await current_user(request)
    if not user.is_employer:
        raise forbidden("Доступно только работодателям.")
    return user


def require_admin(request: web.Request) -> int:
    telegram_id = principal(request).telegram_id  # аноним — 401, не администратор — 403
    if not is_admin(request):
        raise forbidden()
    return telegram_id
