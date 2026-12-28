"""Aggregate functions, each a class made once per group, such as SUM.

All but COUNT(*) skip NULL, which is an unknown value and not a zero."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar, override

from .arithmetic import EXACT, divide_numeric
from .functions import Expression, Signs, expression_def, expression_sql
from .types import TYPES, CellValue, ColumnDef, ColumnType
from .windows import Window, rows_shown

Number = int | float | Decimal
# (function name, column name, the column's type) -> the answer's type
TypeRule = Callable[[str, str, ColumnType], ColumnType]


def _count_type(_func: str, _column: str, _input_type: ColumnType) -> ColumnType:
    """A count is an int whatever it counts."""
    return TYPES["int"]


def _sum_type(func: str, column: str, input_type: ColumnType) -> ColumnType:
    """SUM and AVG of a float column are float. Of an int or decimal column
    they are decimal, as PostgreSQL answers numeric for bigint and numeric:
    a sum of 64-bit ints can outgrow 64 bits, and an average is a fraction."""
    if input_type.name == "float":
        return input_type
    if input_type.name in ("int", "decimal"):
        return TYPES["decimal"]
    raise TypeError(
        f"{func}() requires a numeric column (int, float, or decimal): "
        f"{column} is {input_type.name}"
    )


def _ordered_type(func: str, column: str, input_type: ColumnType) -> ColumnType:
    """MIN and MAX answer with the column's own type. A bool column has no
    MIN or MAX in PostgreSQL, which has bool_and and bool_or instead."""
    if input_type.name == "bool":
        raise TypeError(f"{func}() does not support bool column: {column}")
    return input_type


def _add(total: Any, value: Any) -> Number:
    """total + value, with every digit kept when they are decimals."""
    answer: Number = (
        EXACT.add(total, value) if isinstance(value, Decimal) else total + value
    )
    return answer


def _check_range(func: str, total: Number) -> None:
    """Refuse a float total past the largest float, as PostgreSQL does. It
    became infinity on the way, which a float column does not hold either."""
    if isinstance(total, float) and not math.isfinite(total):
        raise ValueError(f"{func}() is out of range for a float")


class Accumulator:
    """The running state of one aggregate function for one group."""

    name: ClassVar[str]  # as it is in fn
    sql_format: ClassVar[str]  # the function in SQL, with {} for its column
    # raises TypeError for a type it can't read
    output_type: ClassVar[staticmethod[[str, str, ColumnType], ColumnType]]
    nullable: ClassVar[bool] = True  # NULL for a group with no non-NULL values

    def step(self, value: CellValue | None) -> None:
        raise NotImplementedError

    def finalize(self) -> CellValue | None:
        raise NotImplementedError


class CountRows(Accumulator):
    """COUNT(*): every row in the group, whatever its columns hold."""

    name = "count"
    sql_format = "COUNT({})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.count = 0

    @override
    def step(self, value: CellValue | None) -> None:
        self.count += 1

    def finalize(self) -> int:
        return self.count


class Count(Accumulator):
    """COUNT(column): the rows whose value is not NULL."""

    name = "count"
    sql_format = "COUNT({})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.count = 0

    def step(self, value: CellValue | None) -> None:
        if value is not None:
            self.count += 1

    def finalize(self) -> int:
        return self.count


class CountDistinct(Accumulator):
    """COUNT(DISTINCT column): how many different non-NULL values."""

    name = "count_distinct"
    sql_format = "COUNT(DISTINCT {})"
    output_type = staticmethod(_count_type)
    nullable = False

    def __init__(self) -> None:
        self.seen: set[CellValue] = set()

    def step(self, value: CellValue | None) -> None:
        if value is not None:
            self.seen.add(value)

    def finalize(self) -> int:
        return len(self.seen)


class Sum(Accumulator):
    """SUM(column): the total of the non-NULL values."""

    name = "sum"
    sql_format = "SUM({})"
    output_type = staticmethod(_sum_type)

    def __init__(self) -> None:
        self.total: Number | None = None

    def step(self, value: Any) -> None:
        if value is not None:
            self.total = value if self.total is None else _add(self.total, value)

    def finalize(self) -> Number | None:
        if self.total is None:
            return None
        _check_range("sum", self.total)
        return Decimal(self.total) if isinstance(self.total, int) else self.total


class Avg(Accumulator):
    """AVG(column): the total of the non-NULL values over how many there are.
    A decimal average is rounded the way PostgreSQL rounds numeric division."""

    name = "avg"
    sql_format = "AVG({})"
    output_type = staticmethod(_sum_type)

    def __init__(self) -> None:
        self.total: Number = 0
        self.count = 0

    def step(self, value: Any) -> None:
        if value is not None:
            self.total = _add(self.total, value)
            self.count += 1

    def finalize(self) -> Number | None:
        if self.count == 0:
            return None
        _check_range("avg", self.total)
        if isinstance(self.total, float):
            return self.total / self.count
        return divide_numeric(Decimal(self.total), Decimal(self.count))


class Min(Accumulator):
    """MIN(column): the smallest non-NULL value."""

    name = "min"
    sql_format = "MIN({})"
    output_type = staticmethod(_ordered_type)

    def __init__(self) -> None:
        self.smallest: Any = None

    def step(self, value: Any) -> None:
        if value is not None and (self.smallest is None or value < self.smallest):
            self.smallest = value

    def finalize(self) -> CellValue | None:
        smallest: CellValue | None = self.smallest
        return smallest


class Max(Accumulator):
    """MAX(column): the largest non-NULL value."""

    name = "max"
    sql_format = "MAX({})"
    output_type = staticmethod(_ordered_type)

    def __init__(self) -> None:
        self.largest: Any = None

    def step(self, value: Any) -> None:
        if value is not None and (self.largest is None or value > self.largest):
            self.largest = value

    def finalize(self) -> CellValue | None:
        largest: CellValue | None = self.largest
        return largest


class Percentile(Accumulator):
    """PERCENTILE_CONT: sort the values, and go this fraction of the way along.
    Between two values, it answers with the point that far between them."""

    name = "percentile"
    sql_format = "PERCENTILE_CONT({1}) WITHIN GROUP (ORDER BY {0})"
    output_type = staticmethod(_sum_type)

    def __init__(self, fraction: Decimal) -> None:
        self.fraction = fraction
        self.values: list[Any] = []

    def step(self, value: Any) -> None:
        if value is not None:
            self.values.append(value)

    def finalize(self) -> Number | None:
        if not self.values:
            return None
        self.values.sort()
        place = EXACT.multiply(self.fraction, Decimal(len(self.values) - 1))
        below = int(place)
        low = self.values[below]
        high = self.values[min(below + 1, len(self.values) - 1)]
        if isinstance(low, float):
            answer: float = low + float(place - below) * (high - low)
            _check_range(self.name, answer)
            return answer
        between = EXACT.multiply(place - below, EXACT.subtract(high, low))
        return EXACT.add(low, between)


@dataclass(frozen=True)
class Aggregate(Signs):
    """A total and what it reads of each row, as fn.sum("pages") gives.
    COUNT(*) reads "*"."""

    _kind = "A total"
    not_yet = (
        'needs its rows, as in per="..." or of_all=True inside the call, '
        "or a name in aggregate()"
    )
    shares_ties: ClassVar[bool] = False

    function: type[Accumulator]
    reads: Expression
    arguments: tuple[Any, ...] = ()

    def __repr__(self) -> str:
        return self._written(self.function.name)

    def called(self, per: bool, order_by: bool) -> str:
        name = f"running_{self.function.name}" if order_by else self.function.name
        return self._written(name, *(rows_shown(per, order_by) or ("of_all=True",)))

    def _written(self, name: str, *rows: str) -> str:
        given = [repr(self.reads), *map(str, self.arguments), *rows]
        return f"fn.{name}({', '.join(given)})"

    def in_window(self, cells: list[Any], firsts: list[int]) -> list[CellValue | None]:
        total, answers = self.start(), list[CellValue | None]()
        for place, cell in enumerate(cells, 1):
            total.step(cell)
            # tied rows all answer with the total after the last of them
            if place == len(cells) or firsts[place] == place:
                answers += [total.finalize()] * (place - len(answers))
        return answers

    def start(self) -> Accumulator:
        """The function's state for a new group."""
        return self.function(*self.arguments)

    def sql(self, names: dict[str, str]) -> str:
        """The aggregate in SQL, e.g. COUNT(DISTINCT books.id)."""
        inner = expression_sql(self.reads, names)
        return self.function.sql_format.format(inner, *self.arguments)

    def output_column(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        """The column it answers with, given the columns it reads from."""
        if self.reads == "*":  # COUNT(*) reads no column
            out_type = TYPES["int"]
        else:
            in_type = expression_def(self.reads, columns).col_type
            out_type = self.function.output_type(
                self.function.name, str(self.reads), in_type
            )
        return ColumnDef(out_type, nullable=self.function.nullable)


# Each aggregate in a query, after the name it was given.
NamedAggregates = tuple[tuple[str, Aggregate], ...]


# What fn.sum() gives: a total for aggregate(), or one beside each row
Total = Aggregate | Window
