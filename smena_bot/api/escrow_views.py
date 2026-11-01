"""Данные безопасной сделки для ответов API — общие для смен, записей и споров."""
from __future__ import annotations

from ..models import Booking, Shift
from .context import ApiContext
from .serializers import dispute_json, escrow_json, funding_json


async def funding_for(c: ApiContext, shift: Shift) -> dict | None:
    """Блок оплаты для владельца смены; None — безопасная сделка не подключена."""
    if not c.services.escrow.enabled:
        return None
    return funding_json(await c.services.escrow.funding(shift), c.tz)


async def booking_extras(c: ApiContext, booking: Booking, shift: Shift, role: str) -> dict:
    escrow = c.services.escrow
    state = await escrow.booking_escrow(booking, shift)
    dispute = await escrow.dispute_for(booking.id)
    can = await escrow.can_dispute(booking, shift, role)
    return {
        "escrow": escrow_json(state, c.tz, can_dispute=can) if state else None,
        "dispute": dispute_json(dispute, c.tz) if dispute else None,
    }


async def run_payouts(c: ApiContext, booking_id: int | None = None) -> None:
    """Автовыплата сразу после подтверждения (в фоне); неудачи доделает планировщик."""
    for payout_id in await c.services.escrow.execute_payouts(booking_id):
        view = await c.services.payouts.get(payout_id)
        if view is not None:
            await c.notifier.payout_paid(view)


async def announce_funded(c: ApiContext, shift: Shift) -> None:
    await c.notifier.shift_funded(shift)
