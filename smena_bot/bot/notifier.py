"""Уведомления в Telegram о действиях, сделанных в iOS-приложении (реализация api.Notifier)."""
from __future__ import annotations

from aiogram import Bot

from ..models import Shift, User
from ..services.container import Services
from . import messages
from .handlers import notifications
from .handlers.admin import notify_admins_new_employer, safe_send, set_chat_resolver, set_pusher
from .handlers.attendance import _rating_kb, confirm_kb, notify_no_show


class TelegramNotifier:
    def __init__(self, bot: Bot, services: Services) -> None:
        self.bot = bot
        self.services = services
        set_chat_resolver(services.accounts.telegram_chat)
        set_pusher(services.push.send_text)

    async def employer_registered(self, employer: User) -> None:
        await notify_admins_new_employer(self.bot, self.services, employer)

    async def employer_reviewed(self, employer: User, approved: bool) -> None:
        text = messages.EMPLOYER_APPROVED if approved else messages.EMPLOYER_REJECTED
        await safe_send(self.bot, employer.id, text)

    async def shift_published(self, shift: Shift) -> None:
        await notifications.broadcast_new_shift(self.bot, self.services, shift)

    async def shift_cancelled(self, shift: Shift, worker_ids: list[int]) -> None:
        for worker_id in worker_ids:
            await safe_send(self.bot, worker_id, messages.shift_cancelled(shift))

    async def shift_booked(self, shift: Shift, worker: User) -> None:
        await safe_send(self.bot, shift.employer_id, messages.shift_booked(shift, worker))

    async def booking_cancelled(self, result) -> None:
        await safe_send(self.bot, result.shift.employer_id, messages.booking_cancelled(result))
        if result.late and result.shift.guarantee:
            await notifications.guarantee_replacement(self.bot, self.services, result.shift)

    async def checked_in(self, result) -> None:
        await safe_send(self.bot, result.shift.employer_id, messages.checked_in(result))

    async def checked_out(self, result) -> None:
        await safe_send(self.bot, result.shift.employer_id, messages.checked_out(result),
                        reply_markup=confirm_kb(result.booking.id))

    async def booking_confirmed(self, result) -> None:
        await safe_send(self.bot, result.worker.id, messages.booking_confirmed(result),
                        reply_markup=_rating_kb(result.booking.id))

    async def no_show(self, result) -> None:
        await notify_no_show(self.bot, self.services, result)

    async def payout_paid(self, view) -> None:
        await safe_send(self.bot, view.worker.id, messages.payout_paid(view))

    async def shift_funded(self, shift: Shift) -> None:
        await safe_send(self.bot, shift.employer_id, messages.shift_funded(shift))
        await notifications.broadcast_new_shift(self.bot, self.services, shift)

    async def dispute_opened(self, view) -> None:
        opener = view.dispute.opened_by
        for user in (view.worker, view.employer):
            if user is not None and user.id != opener:
                await safe_send(self.bot, user.id, messages.dispute_opened(view))
        for admin_id in self.services.settings.admin_ids:
            await safe_send(self.bot, admin_id, messages.dispute_opened(view, for_admin=True))

    async def dispute_resolved(self, view) -> None:
        for user in (view.worker, view.employer):
            if user is not None:
                await safe_send(self.bot, user.id, messages.dispute_resolved(view))

    async def support_message(self, ticket, user, message, *, new: bool) -> None:
        for admin_id in self.services.settings.admin_ids:
            await safe_send(self.bot, admin_id, messages.support_to_admins(ticket, user, message, new=new))

    async def support_reply(self, ticket, message) -> None:
        await safe_send(self.bot, ticket.user_id, messages.support_reply(ticket, message))

    async def team_joined(self, worker: User, employer: User) -> None:
        await safe_send(self.bot, employer.id, messages.team_joined(worker, employer))

    async def hire_offered(self, transfer, employer: User) -> None:
        from .handlers.team import hire_offer_kb

        await safe_send(self.bot, transfer.worker_id, messages.hire_offer(transfer, employer),
                        reply_markup=hire_offer_kb(transfer.id))

    async def hire_decided(self, transfer, worker: User) -> None:
        await safe_send(self.bot, transfer.employer_id, messages.hire_decided(transfer, worker))
