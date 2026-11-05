"""Фоновые задачи: напоминания, авто-невыходы, автоподтверждение и закрытие смен."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup

from ..services.container import Services
from .handlers import notifications
from .handlers.admin import safe_send
from .handlers.attendance import attendance_buttons, notify_no_show
from .handlers.ratings import rating_kb
from ..services.control import digest_text
from .notifier import TelegramNotifier
from .texts import fmt_money, h

log = logging.getLogger(__name__)

CONTROL_EVERY = timedelta(minutes=15)
DIGEST_SIZE = 10


class Scheduler:
    def __init__(self, bot: Bot, services: Services, interval_s: float | None = None) -> None:
        self.bot = bot
        self.services = services
        self.interval_s = interval_s if interval_s is not None else services.settings.scheduler_interval_s
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._control_at = None   # время последнего прогона Центра контроля

    # --- цикл -------------------------------------------------------------------------
    async def tick(self) -> dict[str, int]:
        """Один проход всех задач. Ошибка одной задачи не мешает остальным (-1 в отчёте)."""
        report: dict[str, int] = {}
        jobs = (("reminders", self._reminders), ("no_shows", self._no_shows),
                ("auto_confirmed", self._auto_confirm), ("closed", self._close),
                ("funded", self._funding), ("paid_out", self._payouts), ("settled", self._settle),
                ("tax_checked", self._tax_checks), ("second_wave", self._second_wave),
                ("tariffs", self._tariffs), ("hire_expired", self._hire_offers), ("control", self._control),
                ("receipts", self._receipts))
        for name, job in jobs:
            try:
                report[name] = await job()
            except Exception:
                log.exception("scheduler job %s failed", name)
                report[name] = -1
        if any(report.values()):
            log.info("scheduler tick: %s", report)
        return report

    async def run(self) -> None:
        log.info("scheduler started, interval=%ss", self.interval_s)
        while not self._stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass
        log.info("scheduler stopped")

    def start(self) -> asyncio.Task:
        self._stop.clear()
        self._task = asyncio.create_task(self.run())
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task
            self._task = None

    # --- задачи -----------------------------------------------------------------------
    async def _pause(self) -> None:
        await asyncio.sleep(notifications.BROADCAST_DELAY_S)  # бережём лимиты Telegram

    async def _reminders(self) -> int:
        views = await self.services.bookings.claim_due_reminders()
        for view in views:
            s = view.shift
            await safe_send(
                self.bot, view.booking.worker_id,
                f"⏰ Напоминание: смена «{h(s.title)}» {s.starts_at:%d.%m в %H:%M}\n"
                f"📍 {s.city}, {h(s.address)}\n"
                f"Отметка откроется за {self.services.settings.checkin_before_min} мин до начала — "
                "на месте нажмите «📍 Я на месте».",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=attendance_buttons(view.booking.id, "booked")),
            )
            await self._pause()
        return len(views)

    async def _no_shows(self) -> int:
        results = await self.services.attendance.auto_no_shows()
        for result in results:
            await notify_no_show(self.bot, self.services, result)
            await safe_send(self.bot, result.shift.employer_id,
                            f"🚫 {h(result.worker.full_name)} не отметился на смене «{h(result.shift.title)}» "
                            f"{result.shift.starts_at:%d.%m %H:%M} — засчитан невыход.")
            await self._pause()
        return len(results)

    async def _auto_confirm(self) -> int:
        results = await self.services.attendance.auto_confirm()
        hours = self.services.settings.auto_confirm_after_h
        for result in results:
            await safe_send(
                self.bot, result.worker.id,
                f"✅ Смена «{h(result.shift.title)}» подтверждена автоматически.\n"
                f"💰 К выплате: {fmt_money(result.shift.pay)}. Оцените работодателя:",
                reply_markup=rating_kb(result.booking.id),
            )
            await safe_send(
                self.bot, result.shift.employer_id,
                f"✅ Смена {h(result.worker.full_name)} «{h(result.shift.title)}» подтверждена автоматически: "
                f"не было подтверждения {hours} ч после окончания. Оцените исполнителя:",
                reply_markup=rating_kb(result.booking.id),
            )
            await self._pause()
        return len(results)

    async def _close(self) -> int:
        return await self.services.shifts.close_finished()

    # --- безопасная сделка ------------------------------------------------------------
    async def _funding(self) -> int:
        """Оплаты, о которых не пришёл вебхук: смена становится видна исполнителям."""
        shifts = await self.services.escrow.sync_pending()
        notifier = TelegramNotifier(self.bot, self.services)
        for shift in shifts:
            await notifier.shift_funded(shift)
        return len(shifts)

    async def _payouts(self) -> int:
        paid = await self.services.escrow.execute_payouts()
        notifier = TelegramNotifier(self.bot, self.services)
        for payout_id in paid:
            view = await self.services.payouts.get(payout_id)
            if view is not None:
                await notifier.payout_paid(view)
                await self._pause()
        return len(paid)

    async def _settle(self) -> int:
        deposits = await self.services.escrow.settle_finished()
        for deposit in deposits:
            if deposit.refunded_amount:
                shift = await self.services.shifts.require(deposit.shift_id)
                await safe_send(self.bot, deposit.employer_id,
                                f"↩️ По смене «{h(shift.title)}» {shift.starts_at:%d.%m} возвращён остаток оплаты: "
                                f"{fmt_money(deposit.refunded_amount)}. Деньги поступят на карту в течение нескольких дней.")
        return len(deposits)

    async def _receipts(self) -> int:
        """Чеки 54-ФЗ, которые не ушли сразу (касса не ответила)."""
        return await self.services.receipts.process_pending()

    async def _tax_checks(self) -> int:
        """Статус самозанятого: новые, после сбоя ФНС и ежемесячная перепроверка — в пределах лимита ФНС."""
        from ..services.accounts import is_telegram_born
        from .texts import tax_text

        changed = await self.services.tax.process_due()
        for user, _before in changed:
            if is_telegram_born(user.id) and user.tax_status in ("confirmed", "not_registered"):
                await safe_send(self.bot, user.id, tax_text(user))
                await self._pause()
        return len(changed)

    # --- бизнес-модель ----------------------------------------------------------------
    async def _second_wave(self) -> int:
        """Ранний доступ закончился — рассылаем смену остальным исполнителям города."""
        shifts = await self.services.shifts.claim_second_wave()
        for shift in shifts:
            await notifications.broadcast_new_shift(self.bot, self.services, shift, "rest")
        return len(shifts)

    async def _tariffs(self) -> int:
        from . import messages

        events = await self.services.billing.renew_due()
        for event in events:
            await safe_send(self.bot, event.user.id,
                            messages.tariff_event(event.event, self.services.billing.subscription(event.user),
                                                  via=event.via, card=event.card))
            await self._pause()
        return len(events)

    async def _hire_offers(self) -> int:
        from . import messages

        expired = await self.services.team.expire_offers()
        for transfer in expired:
            worker = await self.services.users.get(transfer.worker_id)
            if worker is not None:
                await safe_send(self.bot, transfer.employer_id, messages.hire_decided(transfer, worker))
        return len(expired)

    # --- Центр контроля ---------------------------------------------------------------
    async def _control(self) -> int:
        """Раз в CONTROL_EVERY прогоняет проверки и шлёт администраторам дайджест новых проблем."""
        now = self.services.clock.now()
        if self._control_at is not None and self._control_at <= now < self._control_at + CONTROL_EVERY:
            return 0
        self._control_at = now
        await self.services.crashes.prune()
        report = await self.services.control.run()
        fresh = await self.services.control.unnotified(limit=200)
        admins = self.services.settings.admin_ids
        if fresh and admins:
            text = digest_text(fresh[:DIGEST_SIZE], await self.services.control.summary(),
                               more=max(0, len(fresh) - DIGEST_SIZE), base_url=self.services.settings.public_url)
            for admin_id in sorted(admins):
                await safe_send(self.bot, admin_id, text, disable_web_page_preview=True)
        if fresh:
            await self.services.control.mark_notified([f["id"] for f in fresh])
        return report.new
