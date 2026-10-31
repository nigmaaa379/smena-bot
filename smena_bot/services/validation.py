"""Проверка и нормализация пользовательского ввода."""
from __future__ import annotations

import re
from datetime import date, datetime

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
