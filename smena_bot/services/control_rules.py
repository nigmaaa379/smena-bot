"""Центр контроля: правила, пороги и форматирование. Сами проверки — в control_checks, сервис — в control."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

SEVERITIES = ("critical", "warning", "info")
SEVERITY_RANK = {"critical": 3, "warning": 2, "info": 1}
STATUSES = ("open", "resolved", "ignored")
CATEGORIES = {
    "compliance": "Закон и налоги",
    "leakage": "Уход мимо платформы",
    "fraud": "Мошенничество",
    "money": "Деньги",
    "ops": "Операционка",
    "quality": "Качество",
    "tech": "Приложения",
}
WORKING = ("booked", "checked_in", "checked_out", "completed")   # запись в силе / смена отработана
FAILED = ("no_show", "late_cancel")
RETENTION_DAYS = 180


@dataclass(frozen=True)
class Limits:
    pair_month_hours: int = 60          # часов у одного заказчика в месяц — ориентир, сверить с юристом
    pair_month_hours_warn: int = 48
    pair_streak_warn: int = 3           # месяцев подряд у одного заказчика
    pair_streak_critical: int = 5
    dependence_share: float = 0.8       # доля дохода исполнителя от одного заказчика за 90 дней
    dependence_min_shifts: int = 10
    regular_pair_shifts: int = 16       # смен пары за 30 дней — похоже на полную занятость
    tax_stale_days: int = 40            # статус самозанятого проверяли давно
    act_unsigned_days: int = 7
    leak_min_shifts: int = 3            # пара «сработалась» — минимум смен за lookback
    leak_silence_days: int = 21
    leak_lookback_days: int = 90
    drop_prev_min: int = 10             # смен у компании в прошлые 30 дней
    drop_ratio: float = 0.4             # сейчас ≤ 40 % от прошлого периода
    short_shift_ratio: float = 0.5      # фактически отработано < 50 % смены
    payout_stuck_hours: int = 48
    payout_stuck_critical_days: int = 7
    payout_missing_hours: int = 48
    deposit_unsettled_days: int = 7
    dispute_open_hours: int = 72
    dispute_critical_days: int = 7
    topup_waiting_days: int = 3
    employer_pending_hours: int = 24
    support_unanswered_hours: int = 24
    unfilled_soon_hours: int = 12
    guarantee_gap_hours: int = 3        # гарантированная смена: за столько часов до начала замена обязана быть
    tariff_renew_days: int = 3          # предупреждать о нехватке денег на продление тарифа
    unreliable_failures: int = 2        # невыходов и поздних отмен за 30 дней
    low_rating: float = 3.5
    low_rating_min_count: int = 5
    crash_days: int = 7                 # новые падения приложений за столько дней
    crash_critical_count: int = 10      # столько повторов — критично


@dataclass(frozen=True)
class Rule:
    code: str
    category: str
    severity: str        # серьёзность по умолчанию; проверка может повысить
    title: str
    why: str


RULES: tuple[Rule, ...] = (
    # --- закон и налоги -------------------------------------------------------------------------
    Rule("pair_hours", "compliance", "critical", "Много часов у одного заказчика за месяц",
         "Регулярная работа на одного заказчика в объёме, близком к штатному, — главный признак "
         "подмены трудовых отношений: риск переквалификации договора и доначисления налогов и взносов."),
    Rule("pair_streak", "compliance", "warning", "Исполнитель месяцами работает на одного заказчика",
         "Длительная устойчивая связь «исполнитель — заказчик» ФНС рассматривает как признак трудовых отношений."),
    Rule("dependence", "compliance", "warning", "Почти весь доход исполнителя — от одного заказчика",
         "Экономическая зависимость от одного заказчика — признак трудовых отношений для ФНС и суда."),
    Rule("regular_pair", "compliance", "warning", "График похож на полную занятость",
         "Смены почти каждый день у одного заказчика выглядят как работа по графику, а не разовые услуги."),
    Rule("tax_booked", "compliance", "critical", "Записан на смену без подтверждённого статуса",
         "Платить можно только самозанятым и ИП: без статуса заказчик обязан удержать НДФЛ и платить взносы."),
    Rule("tax_stale", "compliance", "warning", "Статус самозанятого давно не перепроверялся",
         "Исполнитель мог сняться с учёта НПД — выплата ему станет облагаемой для заказчика."),
    Rule("minor", "compliance", "critical", "Исполнитель младше 18 лет",
         "Работа с несовершеннолетними требует особых условий; сервис принимает исполнителей с 18 лет."),
    Rule("contract_missing", "compliance", "warning", "Нет договора по записи",
         "Без договора оказания услуг нет основания для оплаты и защиты в споре."),
    Rule("act_unsigned", "compliance", "info", "Акт давно ждёт подписи",
         "Неподписанный акт ослабляет позицию сторон в споре и мешает закрывающим документам."),
    Rule("employer_no_company", "compliance", "warning", "Компания работает без реквизитов",
         "В договорах и актах нет ОГРН, банка и подписанта — документы будут неполными."),
    # --- уход мимо платформы --------------------------------------------------------------------
    Rule("contacts_in_shift", "leakage", "warning", "Контакты в описании смены",
         "Телефон или мессенджер в смене — приглашение договориться напрямую, мимо комиссии и проверок."),
    Rule("pair_gone", "leakage", "warning", "Сработавшаяся пара пропала с платформы",
         "Заказчик продолжает публиковать смены, а постоянный исполнитель к нему больше не записывается — "
         "возможно, они работают напрямую."),
    Rule("employer_drop", "leakage", "warning", "Резко упал объём у компании",
         "Падение больше чем вдвое — либо компания уходит, либо переводит людей мимо платформы."),
    # --- мошенничество --------------------------------------------------------------------------
    Rule("self_dealing", "fraud", "warning", "Исполнитель и заказчик — похоже, одно лицо",
         "Совпадение телефона или ИНН — схема «сам себе плачу»: обналичивание, накрутка рейтинга, отмыв."),
    Rule("duplicate_worker", "fraud", "critical", "Несколько аккаунтов исполнителя с одними данными",
         "Дубли обходят штрафы и блокировки, позволяют накручивать записи."),
    Rule("shared_payout", "fraud", "warning", "Один реквизит выплат у разных людей",
         "Деньги разных исполнителей уходят одному человеку — признак «мёртвых душ» или посредника."),
    Rule("short_shift", "fraud", "warning", "Смена подтверждена, а отработано мало",
         "Оплата полной смены за короткий фактический интервал — сговор или ошибка подтверждения."),
    # --- деньги ---------------------------------------------------------------------------------
    Rule("payout_stuck", "money", "warning", "Выплата зависла",
         "Исполнитель ждёт деньги — это главная причина ухода людей с платформы."),
    Rule("payout_over_pay", "money", "critical", "Выплата больше оплаты смены",
         "Сумма начисления превышает цену смены — ошибка расчёта или вмешательство."),
    Rule("payout_missing", "money", "critical", "Смена выполнена, а начисления нет",
         "Исполнитель не получит деньги, пока начисление не создано."),
    Rule("balance_mismatch", "money", "critical", "Баланс компании не сходится с историей",
         "Остаток не равен сумме операций — деньги могли задвоиться или потеряться."),
    Rule("deposit_unsettled", "money", "warning", "Оплата смены не рассчитана",
         "Смена давно закончилась, а депозит не закрыт: остаток не вернулся заказчику."),
    Rule("dispute_open", "money", "warning", "Спор ждёт решения",
         "Пока спор открыт, деньги заморожены, а обе стороны недовольны."),
    Rule("topup_waiting", "money", "info", "Пополнение по счёту не подтверждено",
         "Компания могла оплатить счёт — сверьте выписку, иначе смены не будут оплачены."),
    # --- операционка ----------------------------------------------------------------------------
    Rule("employer_pending", "ops", "warning", "Компания ждёт проверки",
         "Каждый час ожидания — риск, что компания уйдёт к конкуренту."),
    Rule("support_unanswered", "ops", "warning", "Обращение без ответа",
         "Пользователь ждёт ответа поддержки больше суток."),
    Rule("unfilled_soon", "ops", "info", "Смена скоро, а людей не хватает",
         "Незакрытая смена — прямая потеря для заказчика и повод уйти с платформы."),
    Rule("guarantee_gap", "ops", "critical", "Гарантированная смена без замены",
         "За гарантию выхода компания доплатила: если места не закрыты — нужна ручная замена, иначе "
         "возврат платы за гарантию и удар по доверию к тарифу."),
    Rule("tariff_low_balance", "money", "info", "Не хватает денег на продление тарифа",
         "Без пополнения компанию автоматически переведёт на «Старт» и комиссия вырастет — лучше предупредить."),
    # --- качество -------------------------------------------------------------------------------
    Rule("unreliable_worker", "quality", "warning", "Исполнитель часто подводит",
         "Невыходы и поздние отмены бьют по выходимости — главной метрике для заказчика."),
    Rule("low_rating", "quality", "warning", "Низкий рейтинг",
         "Систематически низкие оценки — сигнал проверить пользователя."),
    # --- приложения -----------------------------------------------------------------------------
    Rule("app_crash", "tech", "warning", "Приложение падает",
         "Падение или зависание на телефоне — пользователь не может записаться на смену или отметиться и "
         "уходит. Отчёты собирает наш сервер, без сторонних SDK."),
)
RULES_BY_CODE = {r.code: r for r in RULES}


@dataclass(frozen=True)
class Finding:
    code: str
    subject: str            # устойчивый ключ объекта проверки: одна находка на объект
    title: str
    detail: str
    action: str
    severity: str | None = None
    user_ids: tuple[int, ...] = ()
    shift_id: int | None = None
    booking_id: int | None = None


@dataclass(frozen=True)
class RunReport:
    started_at: datetime
    finished_at: datetime
    total: int              # открытых находок после проверки
    new: int                # новых и открытых заново
    resolved: int           # закрыто автоматически
    failed: tuple[str, ...]  # проверки, упавшие с ошибкой


# --- распознавание контактов в тексте ---------------------------------------------------------

_CONTACT_PATTERNS = (
    ("телефон", re.compile(r"(?:\+7|\b8)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}\b")),
    ("телефон", re.compile(r"\b9\d{2}[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}\b")),
    ("e-mail", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("ник в мессенджере", re.compile(r"(?<![\w@])@[A-Za-z][\w]{4,31}\b")),
    ("ссылка на мессенджер", re.compile(r"(?:t\.me|wa\.me|telegram\.me|vk\.com|vk\.me)/", re.I)),
    ("мессенджер", re.compile(r"whats\s?app|ватс\s?ап|вотсап|вацап|телеграм|телеграмм|viber|вайбер|"
                              r"звоните|пишите в лс|пишите в личку", re.I)),
)


def find_contacts(text: str) -> list[str]:
    """Какие виды контактов есть в тексте (без самих значений — в находку их не копируем)."""
    kinds: list[str] = []
    for kind, pattern in _CONTACT_PATTERNS:
        if pattern.search(text or "") and kind not in kinds:
            kinds.append(kind)
    return kinds


def _age(born: date, today: date) -> int:
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _money(value: int | float) -> str:
    return f"{int(round(value)):,}".replace(",", " ") + " ₽"


def _months_back(month: str, n: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    total = y * 12 + (m - 1) - n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def _in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)   # только константы модуля, не данные пользователя


def digest_text(findings: list[dict], summary: dict, *, more: int = 0, base_url: str = "") -> str:
    """Короткий дайджест для Telegram (HTML). Только новые critical и warning."""
    from html import escape as h

    icons = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
    lines = [f"🛡 <b>Центр контроля</b>: новых проблем — {len(findings) + more}"]
    for f in findings:
        lines.append(f"\n{icons.get(f['severity'], '•')} <b>{h(f['title'])}</b>\n{h(f['detail'])}\n"
                     f"→ {h(f['action'])}")
    if more:
        lines.append(f"\n…и ещё {more}.")
    s = summary["by_severity"]
    lines.append(f"\nВсего открыто: 🔴 {s['critical']} · 🟠 {s['warning']} · 🔵 {s['info']}")
    lines.append("Подробнее: /control" + (f" или {h(base_url.rstrip('/'))}/admin" if base_url else ""))
    return "\n".join(lines)
