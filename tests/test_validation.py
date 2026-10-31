from datetime import date

import pytest

from smena_bot.services.errors import DomainError
from smena_bot.services.validation import (
    clean_inn, clean_name, is_valid_inn, normalize_phone, parse_birth_date,
)

# Валидные ИНН с корректными контрольными суммами
PERSON_INN = "500100732259"
COMPANY_INN = "7707083893"


def test_valid_inns():
    assert is_valid_inn(PERSON_INN)
    assert is_valid_inn(COMPANY_INN)


@pytest.mark.parametrize("inn", ["500100732250", "7707083890", "123", "abcdefghijkl", ""])
def test_invalid_inns(inn):
    assert not is_valid_inn(inn)


def test_self_employed_needs_12_digits():
    with pytest.raises(DomainError):
        clean_inn(COMPANY_INN, person_only=True)
    assert clean_inn(" 5001 0073 2259 ", person_only=True) == PERSON_INN


@pytest.mark.parametrize("raw", ["+7 978 123-45-67", "89781234567", "79781234567", "9781234567"])
def test_phone_normalization(raw):
    assert normalize_phone(raw) == "+79781234567"


@pytest.mark.parametrize("raw", ["12345", "+380501234567", ""])
def test_bad_phone(raw):
    with pytest.raises(DomainError):
        normalize_phone(raw)


def test_name_cleanup():
    assert clean_name("  Иван   Петров ") == "Иван Петров"
    with pytest.raises(DomainError):
        clean_name("И")
    with pytest.raises(DomainError):
        clean_name("x" * 101)


def test_birth_date_age_limit():
    today = date(2027, 6, 1)
    assert parse_birth_date("01.06.2009", today) == date(2009, 6, 1)  # ровно 18
    with pytest.raises(DomainError):
        parse_birth_date("02.06.2009", today)  # 18 исполнится завтра
    with pytest.raises(DomainError):
        parse_birth_date("2001-03-05", today)
    with pytest.raises(DomainError):
        parse_birth_date("01.01.1900", today)
