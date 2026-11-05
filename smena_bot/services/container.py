from __future__ import annotations

from dataclasses import dataclass

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .accounts import AccountService
from .apple import AppleVerifier
from .attendance import AttendanceService
from .auth import AppAuthService
from .billing import BillingService
from .bookings import BookingService
from .companies import CompanyService
from .control import ControlService
from .crashes import CrashService
from .documents import DocumentService
from .escrow import EscrowService
from .npd import NpdChecker, build_npd_checker
from .payments import PaymentProvider, build_provider
from .oauth import OAuthProvider, build_oauth_providers
from .otp import OtpService
from .payouts import PayoutService
from .push import PushSender, PushService
from .ratings import RatingService
from .receipts import ReceiptService
from .registry import Registry, build_registry
from .stats import StatsService
from .support import SupportService
from .shifts import ShiftService
from .tax import TaxService
from .team import TeamService
from .senders import Sender, build_sender
from .users import UserService
from .wallet import WalletService


@dataclass
class Services:
    """Все сервисы приложения — передаются в хендлеры через workflow_data."""

    db: Database
    clock: Clock
    settings: Settings
    users: UserService
    shifts: ShiftService
    bookings: BookingService
    attendance: AttendanceService
    payouts: PayoutService
    ratings: RatingService
    stats: StatsService
    auth: AppAuthService
    escrow: EscrowService
    accounts: AccountService
    otp: OtpService
    oauth: dict[str, OAuthProvider]
    apple: AppleVerifier
    companies: CompanyService
    tax: TaxService
    wallet: WalletService
    documents: DocumentService
    push: PushService
    support: SupportService
    control: ControlService
    team: TeamService
    billing: BillingService
    crashes: CrashService
    receipts: ReceiptService

    @classmethod
    def build(cls, db: Database, clock: Clock, settings: Settings,
              provider: PaymentProvider | None = None, senders: dict[str, Sender | None] | None = None,
              oauth: dict[str, OAuthProvider] | None = None, apple: AppleVerifier | None = None,
              npd: NpdChecker | None = None, registry: Registry | None = None,
              push: dict[str, PushSender] | None = None) -> "Services":
        accounts = AccountService(db, clock)
        registry = registry or build_registry(settings)
        companies = CompanyService(db, clock, registry)
        users = UserService(db, clock, settings, accounts, companies)
        tax = TaxService(db, clock, settings, npd or build_npd_checker(settings), registry, users)
        shifts = ShiftService(db, clock, settings, users)
        bookings = BookingService(db, clock, settings, users, shifts)
        attendance = AttendanceService(db, clock, settings, users, shifts, bookings)
        payouts = PayoutService(db, clock, settings, shifts)
        ratings = RatingService(db, clock, settings, shifts, bookings)
        if provider is None and settings.escrow_enabled:
            provider = build_provider(settings)
        escrow = EscrowService(db, clock, settings, users, shifts, bookings, provider)
        team = TeamService(db, clock, settings, users)
        billing = BillingService(db, clock, settings, users, provider)
        # Своя команда и тарифы: ставки при оплате и расчёте, начисления, ранний доступ и запрет после найма.
        bookings.team = attendance.team = escrow.team = team
        escrow.billing = billing
        receipts = ReceiptService(db, clock, settings, provider)
        escrow.receipts = billing.receipts = receipts
        wallet = WalletService(db, clock, settings, provider, escrow, payouts, companies)
        documents = DocumentService(db, clock, settings, users, companies, shifts, bookings)
        documents.wallet = wallet
        # Договоры, акты и счета создаются по событиям сервисов (запись, отмена, подтверждение, пополнение).
        for service in (bookings, attendance, escrow, wallet):
            service.documents = documents
        if senders is None:
            senders = {"email": build_sender(settings.email_sender, "email", settings),
                       "phone": build_sender(settings.sms_sender, "phone", settings)}
        return cls(db=db, clock=clock, settings=settings, users=users, shifts=shifts,
                   bookings=bookings, attendance=attendance, payouts=payouts, ratings=ratings,
                   stats=StatsService(db, clock), auth=AppAuthService(db, clock, settings, accounts),
                   escrow=escrow, accounts=accounts, otp=OtpService(db, clock, settings, senders),
                   oauth=build_oauth_providers(settings) if oauth is None else oauth,
                   apple=apple or AppleVerifier(settings), companies=companies, tax=tax, wallet=wallet,
                   documents=documents, push=PushService(db, clock, settings, push),
                   support=SupportService(db, clock, settings),
                   control=ControlService(db, clock, vat_pct=settings.vat_pct),
                   team=team, billing=billing, crashes=CrashService(db, clock), receipts=receipts)
