"""Проверка и нормализация пользовательского ввода."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .errors import DomainError

_INN10_WEIGHTS = (2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN11_WEIGHTS = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN12_WEIGHTS = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)


def _check_digit(digits: str, weights: tuple[int, ...]) -> int:
    return sum(int(d) * w for d, w in zip(digits, weights)) % 11 % 10


def is_valid_inn(inn: str) -> bool:
    """Проверяет ИНН по контрольным цифрам (10 цифр — юрлицо, 12 — физлицо/ИП)."""
    if not inn.isdigit():
        return False
    if len(inn) == 10:
        return _check_digit(inn, _INN10_WEIGHTS) == int(inn[9])
    if len(inn) == 12:
        return (
            _check_digit(inn, _INN11_WEIGHTS) == int(inn[10])
            and _check_digit(inn, _INN12_WEIGHTS) == int(inn[11])
        )
    return False


def clean_inn(raw: str, *, person_only: bool) -> str:
    inn = re.sub(r"\s", "", raw)
    if person_only and len(inn) != 12:
        raise DomainError("ИНН самозанятого состоит из 12 цифр.")
    if not is_valid_inn(inn):
        raise DomainError("Некорректный ИНН: проверьте цифры.")
    return inn


def normalize_phone(raw: str) -> str:
    """Приводит номер к виду +7XXXXXXXXXX. Принимает +7…, 7…, 8…"""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    else:
        raise DomainError("Номер телефона должен быть российским: +7XXXXXXXXXX.")
    return "+" + digits


def clean_name(raw: str, *, field: str = "Имя", max_len: int = 100) -> str:
    name = " ".join(raw.split())
    if len(name) < 2:
        raise DomainError(f"{field}: слишком коротко.")
    if len(name) > max_len:
        raise DomainError(f"{field}: не длиннее {max_len} символов.")
    return name


_BANK_RE = re.compile(r"^[0-9A-Za-zА-Яа-яЁё «»\"'().\-]+$")


def clean_bank_name(raw: str) -> str:
    """Название банка для СБП. Номер карты не храним — переводим по номеру телефона."""
    bank = clean_name(raw, field="Название банка", max_len=40)
    if not _BANK_RE.match(bank):
        raise DomainError("Название банка: только буквы, цифры, пробелы и дефис.")
    if sum(ch.isdigit() for ch in bank) >= 6:
        raise DomainError("Не присылайте номер карты или счёта — достаточно названия банка.")
    return bank


def parse_birth_date(raw: str, today: date, *, min_age: int = 18) -> date:
    try:
        born = datetime.strptime(raw.strip(), "%d.%m.%Y").date()
    except ValueError as exc:
        raise DomainError("Введите дату в формате ДД.ММ.ГГГГ, например 05.03.2001.") from exc
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if age > 100 or born > today:
        raise DomainError("Проверьте дату рождения.")
    if age < min_age:
        raise DomainError(f"Брать смены можно с {min_age} лет.")
    return born


_TIME_RANGE = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})\s*$")


def parse_shift_date(raw: str, today: date) -> date:
    """«сегодня», «завтра», ДД.ММ или ДД.ММ.ГГГГ. Без года — ближайшая такая дата."""
    text = raw.strip().lower()
    if text == "сегодня":
        return today
    if text == "завтра":
        return date.fromordinal(today.toordinal() + 1)
    match = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", text)
    if match:
        day_n, month_n = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else today.year
        try:
            parsed = date(year, month_n, day_n)
        except ValueError:
            parsed = None
        if parsed is not None and not match.group(3) and parsed < today:
            try:
                parsed = date(today.year + 1, month_n, day_n)
            except ValueError:  # 29.02 в невисокосный год
                parsed = None
        if parsed is not None:
            return parsed
    raise DomainError("Дата в формате ДД.ММ (например 15.07), или «сегодня» / «завтра».")


def parse_time_range(raw: str, day: date) -> tuple[datetime, datetime]:
    """«08:00-20:00». Если конец раньше начала — смена заканчивается на следующий день."""
    match = _TIME_RANGE.match(raw)
    if not match:
        raise DomainError("Время в формате ЧЧ:ММ-ЧЧ:ММ, например 08:00-20:00.")
    h1, m1, h2, m2 = (int(x) for x in match.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise DomainError("Проверьте время: часы 0–23, минуты 0–59.")
    start = datetime(day.year, day.month, day.day, h1, m1)
    end = datetime(day.year, day.month, day.day, h2, m2)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def parse_positive_int(raw: str, *, field: str, min_value: int, max_value: int) -> int:
    digits = re.sub(r"[\s₽рруб.]", "", raw.strip().lower())
    if not digits.isdigit():
        raise DomainError(f"{field}: введите число.")
    value = int(digits)
    if not min_value <= value <= max_value:
        raise DomainError(f"{field}: от {min_value} до {max_value}.")
    return value


# --- Реквизиты компании ----------------------------------------------------------------

_ACCOUNT_WEIGHTS = (7, 1, 3)


def _digits(raw: str) -> str:
    return re.sub(r"[\s-]", "", raw or "")


def _account_sum(value: str) -> int:
    return sum(int(d) * _ACCOUNT_WEIGHTS[i % 3] for i, d in enumerate(value))


def account_key_ok(bik: str, account: str, *, corr: bool = False) -> bool:
    """Контрольный ключ счёта (положение ЦБ № 579-П): 3 цифры из БИК + 20 цифр счёта, веса 7-1-3."""
    if len(bik) != 9 or len(account) != 20 or not (bik + account).isdigit():
        return False
    prefix = "0" + bik[4:6] if corr else bik[-3:]
    return _account_sum(prefix + account) % 10 == 0


def with_account_key(bik: str, account: str, *, corr: bool = False) -> str:
    """Проставляет верный ключ (9-я цифра) — для тестовых и демо-данных."""
    base = account[:8] + "0" + account[9:]
    prefix = "0" + bik[4:6] if corr else bik[-3:]
    key = (10 - _account_sum(prefix + base) % 10) % 10 * 7 % 10
    return base[:8] + str(key) + base[9:]


def clean_bik(raw: str) -> str:
    bik = _digits(raw)
    if len(bik) != 9 or not bik.isdigit():
        raise DomainError("БИК состоит из 9 цифр.")
    if not bik.startswith("04"):
        raise DomainError("БИК российского банка начинается с 04.")
    return bik


def clean_account(raw: str, bik: str) -> str:
    """Расчётный счёт юрлица или ИП: 20 цифр, 407/408/406/405, ключ сходится с БИК."""
    account = _digits(raw)
    if len(account) != 20 or not account.isdigit():
        raise DomainError("Расчётный счёт состоит из 20 цифр.")
    if not account.startswith(("405", "406", "407", "408")):
        raise DomainError("Расчётный счёт организации начинается с 405–408.")
    if not account_key_ok(bik, account):
        raise DomainError("Счёт не сходится с БИК: проверьте цифры счёта и БИК.")
    return account


def clean_corr_account(raw: str, bik: str) -> str:
    corr = _digits(raw)
    if len(corr) != 20 or not corr.isdigit() or not corr.startswith("30101"):
        raise DomainError("Корр. счёт: 20 цифр, начинается с 30101.")
    if corr[-3:] != bik[-3:] or not account_key_ok(bik, corr, corr=True):
        raise DomainError("Корр. счёт не сходится с БИК.")
    return corr


def is_valid_ogrn(ogrn: str) -> bool:
    """ОГРН (13 цифр) или ОГРНИП (15 цифр) по контрольной цифре."""
    if not ogrn.isdigit():
        return False
    if len(ogrn) == 13:
        return int(ogrn[:12]) % 11 % 10 == int(ogrn[12])
    if len(ogrn) == 15:
        return int(ogrn[:14]) % 13 % 10 == int(ogrn[14])
    return False


def clean_ogrn(raw: str, *, individual: bool) -> str:
    ogrn = _digits(raw)
    need, title = (15, "ОГРНИП") if individual else (13, "ОГРН")
    if len(ogrn) != need or not ogrn.isdigit():
        raise DomainError(f"{title} состоит из {need} цифр.")
    if not is_valid_ogrn(ogrn):
        raise DomainError(f"Некорректный {title}: проверьте цифры.")
    return ogrn


_KPP = re.compile(r"^\d{4}[\dA-Z]{2}\d{3}$")


def clean_kpp(raw: str) -> str:
    kpp = _digits(raw).upper()
    if not _KPP.match(kpp):
        raise DomainError("КПП состоит из 9 символов, например 910201001.")
    return kpp


def clean_text(raw: str, *, field: str, min_len: int = 2, max_len: int = 300) -> str:
    text = " ".join((raw or "").split())
    if len(text) < min_len:
        raise DomainError(f"{field}: слишком коротко.")
    if len(text) > max_len:
        raise DomainError(f"{field}: не длиннее {max_len} символов.")
    return text
