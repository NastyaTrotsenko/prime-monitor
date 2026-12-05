from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

CURRENCIES = ("USD", "CNY", "JPY")


@dataclass(frozen=True)
class Variant:
    number: int
    first_day: date
    last_day: date
    currency: str


def variant_from_number(number: int) -> Variant:
    if number < 1:
        raise ValueError("Номер варианта должен быть положительным")
    first = date(2025, 4, 7) + timedelta(days=number - 1)
    return Variant(number, first, first + timedelta(days=6), CURRENCIES[(number - 1) % 3])


def week_days(variant: Variant) -> list[date]:
    return [variant.first_day + timedelta(days=i) for i in range(7)]
