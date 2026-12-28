"""What + - * and / do with each pair of types, as PostgreSQL does it but for one:
an int divided by an int keeps its fraction."""

from __future__ import annotations

import math
import operator
from collections.abc import Callable
from datetime import date, timedelta
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

from .types import TYPES, CellValue

# The type an answer has and what works it out, by the types it is given.
Versions = dict[tuple[str, ...], tuple[str, Callable[..., CellValue]]]

# Python's default of 28 digits rounds large sums.
EXACT = Context(
    prec=100,
    rounding=ROUND_HALF_UP,
    traps=[DivisionByZero, InvalidOperation, Overflow],
)

# How PostgreSQL picks a division's scale: select_div_scale in numeric.c.
MIN_SIGNIFICANT_DIGITS = 16
DIGITS_PER_BASE_10000_DIGIT = 4
MAX_DISPLAY_SCALE = 1000


def _base_10000_weight_and_first_digit(value: Decimal) -> tuple[int, int]:
    """Which base-10000 place a value's first digit is in, and that digit."""
    if value == 0:
        return 0, 0
    magnitude = abs(value)
    weight = magnitude.adjusted() // DIGITS_PER_BASE_10000_DIGIT
    first = int(magnitude.scaleb(-DIGITS_PER_BASE_10000_DIGIT * weight))
    return weight, first


def _scale(value: Decimal) -> int:
    """How many digits it has after the decimal point."""
    exponent = value.as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def divide_numeric(dividend: Decimal, divisor: Decimal) -> Decimal:
    """dividend / divisor, rounded half away from zero to the scale
    PostgreSQL gives a numeric division: 5.00 / 3 is 1.6666666666666667."""
    with localcontext(EXACT) as ctx:
        weight1, first1 = _base_10000_weight_and_first_digit(dividend)
        weight2, first2 = _base_10000_weight_and_first_digit(divisor)
        quotient_weight = weight1 - weight2 - (1 if first1 <= first2 else 0)
        scale = max(
            MIN_SIGNIFICANT_DIGITS - quotient_weight * DIGITS_PER_BASE_10000_DIGIT,
            _scale(dividend),
            _scale(divisor),
            0,
        )
        scale = min(scale, MAX_DISPLAY_SCALE)
        # One digit more than the answer keeps, cut off, so it is rounded only once.
        ctx.prec = max(dividend.adjusted() - divisor.adjusted(), 0) + scale + 3
        ctx.rounding = ROUND_DOWN
        quotient = dividend / divisor
        return quotient.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)


def _divided(one: Any, other: Any) -> Decimal:
    if other == 0:
        raise ValueError("division by zero")
    return divide_numeric(Decimal(one), Decimal(other))


def _divided_floats(one: float, other: float) -> float:
    if other == 0:
        raise ValueError("division by zero")
    return _finite(one / other)


def _finite(answer: float) -> float:
    if not math.isfinite(answer):
        raise ValueError("float out of range")
    return answer


def _days_after(day: date, days: int) -> date:
    try:
        return day + timedelta(days=days)
    except OverflowError:
        raise ValueError("date out of range (year 1 to 9999)") from None


def _numbers(run: Callable[[Any, Any], Any], exact: Callable[..., Decimal]) -> Versions:
    """An operator on numbers. An int and a decimal mix, and a float goes only
    with a float."""

    def ints(one: int, other: int) -> CellValue:
        return TYPES["int"].validate(run(one, other))

    def floats(one: float, other: float) -> float:
        return _finite(run(one, other))

    return {
        ("int", "int"): ("int", ints),
        ("int", "decimal"): ("decimal", exact),
        ("decimal", "int"): ("decimal", exact),
        ("decimal", "decimal"): ("decimal", exact),
        ("float", "float"): ("float", floats),
    }


ADD: Versions = _numbers(operator.add, EXACT.add) | {
    ("date", "int"): ("date", _days_after),
    ("int", "date"): ("date", lambda days, day: _days_after(day, days)),
}
SUBTRACT: Versions = _numbers(operator.sub, EXACT.subtract) | {
    ("date", "int"): ("date", lambda day, days: _days_after(day, -days)),
    ("date", "date"): ("int", lambda one, other: (one - other).days),
}
MULTIPLY: Versions = _numbers(operator.mul, EXACT.multiply)
DIVIDE: Versions = {
    ("int", "int"): ("decimal", _divided),
    ("int", "decimal"): ("decimal", _divided),
    ("decimal", "int"): ("decimal", _divided),
    ("decimal", "decimal"): ("decimal", _divided),
    ("float", "float"): ("float", _divided_floats),
}
