"""The functions a query can use, each of a column or of another function, as in
fn.sum("pages") and fn.count_distinct(fn.year("finished_at"))."""

from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from .aggregates import (
    Accumulator,
    Aggregate,
    Avg,
    Count,
    CountDistinct,
    CountRows,
    Max,
    Min,
    Percentile,
    Sum,
    Total,
)
from .functions import FIRST_DAYS, Call, Col, Computed, Expression, as_computed
from .hints import LOAN_ORDER, instead_of, written
from .windows import Place, Window, in_order, refuse_windows, window

__all__ = [
    "avg",
    "count",
    "count_distinct",
    "date_trunc",
    "max",
    "median",
    "min",
    "month",
    "next",
    "percentile",
    "previous",
    "rank",
    "running_avg",
    "running_count",
    "running_count_distinct",
    "running_max",
    "running_median",
    "running_min",
    "running_percentile",
    "running_sum",
    "sum",
    "year",
]

if not TYPE_CHECKING:  # or a type checker would accept any name

    def __getattr__(name: str) -> Any:
        raise AttributeError(instead_of("fn", name), name=name, obj=None)


def _a_total[**P](function: Callable[P, Total]) -> Callable[P, Total]:
    """Say how to total some of the rows, or each group, which SQL writes inside."""
    name = function.__name__
    return written(
        f'fn.{name}("pages"). To leave rows out, write a .where(...) before the '
        f"aggregate(), and for a total beside each row, "
        f'fn.{name}("pages", per="author_id")'
    )(function)


def _a_running_total[**P](function: Callable[P, Window]) -> Callable[P, Window]:
    call = f'fn.{function.__name__}("pages", order_by="id")'
    return written(f'{call}, or with per="author_id" for each author')(function)


@_a_total
def count(
    column: Expression = "*", *, per: Any = None, of_all: bool = False
) -> Total:
    """How many rows, or how many values of a column that aren't NULL."""
    return _beside(_count(column), per, of_all)


@_a_total
def count_distinct(
    column: Expression, *, per: Any = None, of_all: bool = False
) -> Total:
    """How many different values a column has, leaving out NULL."""
    return _beside(_total(CountDistinct, column), per, of_all)


@_a_total
def sum(column: Expression, *, per: Any = None, of_all: bool = False) -> Total:
    return _beside(_total(Sum, column), per, of_all)


@_a_total
def avg(column: Expression, *, per: Any = None, of_all: bool = False) -> Total:
    return _beside(_total(Avg, column), per, of_all)


@_a_total
def min(column: Expression, *, per: Any = None, of_all: bool = False) -> Total:
    return _beside(_total(Min, column), per, of_all)


@_a_total
def max(column: Expression, *, per: Any = None, of_all: bool = False) -> Total:
    return _beside(_total(Max, column), per, of_all)


@_a_total
def median(column: Expression, *, per: Any = None, of_all: bool = False) -> Total:
    """The middle value, or the point halfway between the middle two."""
    return percentile(column, 0.5, per=per, of_all=of_all)


@written('fn.percentile("pages", 0.9)')
def percentile(
    column: Expression,
    fraction: float | Decimal,
    *,
    per: Any = None,
    of_all: bool = False,
) -> Total:
    """The value that this fraction of the others are below, from 0 to 1."""
    return _beside(_percentile(column, fraction), per, of_all)


@_a_running_total
def running_count(
    column: Expression = "*", *, order_by: Any, per: Any = None
) -> Window:
    """How many rows up to and including each one, in this order."""
    return in_order(_count(column), order_by, per)


@_a_running_total
def running_count_distinct(
    column: Expression, *, order_by: Any, per: Any = None
) -> Window:
    """How many different values up to each row, so a new one adds 1."""
    return in_order(_total(CountDistinct, column), order_by, per)


@_a_running_total
def running_sum(column: Expression, *, order_by: Any, per: Any = None) -> Window:
    """The sum up to and including each row, in this order."""
    return in_order(_total(Sum, column), order_by, per)


@_a_running_total
def running_avg(column: Expression, *, order_by: Any, per: Any = None) -> Window:
    return in_order(_total(Avg, column), order_by, per)


@_a_running_total
def running_min(column: Expression, *, order_by: Any, per: Any = None) -> Window:
    return in_order(_total(Min, column), order_by, per)


@_a_running_total
def running_max(column: Expression, *, order_by: Any, per: Any = None) -> Window:
    return in_order(_total(Max, column), order_by, per)


@_a_running_total
def running_median(column: Expression, *, order_by: Any, per: Any = None) -> Window:
    return running_percentile(column, 0.5, order_by=order_by, per=per)


@written('fn.running_percentile("pages", 0.9, order_by="id")')
def running_percentile(
    column: Expression, fraction: float | Decimal, *, order_by: Any, per: Any = None
) -> Window:
    return in_order(_percentile(column, fraction), order_by, per)


def year(column: Expression) -> Call:
    """A date's year, such as 2025."""
    return _call("year", column)


def month(column: Expression) -> Call:
    """A date's month as a number, so every August is 8. To keep the months of
    different years apart, use date_trunc(column, "month")."""
    return _call("month", column)


def date_trunc(column: Expression, unit: str) -> Call:
    """The first day of the "year", "quarter", "month" or "week" a date is in."""
    if unit not in FIRST_DAYS:
        units = ", ".join(map(repr, FIRST_DAYS))
        raise ValueError(f"fn.date_trunc() takes a unit, one of {units}, not {unit!r}")
    return _call("date_trunc", column, unit)


@written('fn.rank(order_by=["pages", "id"]), or with per="author_id" for each author')
def rank(*, order_by: Any, per: Any = None) -> Window:
    """A row's place in an order, as in a race: after two rows tied in 4th, the
    next is 6th. With per, it starts again for each value of a column."""
    return in_order(Place("rank"), order_by, per)


@written(f'fn.previous("lent_at", {LOAN_ORDER}), or with per="person" for each person')
def previous(
    column: Expression, rows: int = 1, *, order_by: Any, per: Any = None
) -> Window:
    """A column in the row before, or this many rows before. NULL if there is none."""
    looks = Place("previous", _readable("previous", column), _far("previous", rows))
    return in_order(looks, order_by, per)


@written(f'fn.next("lent_at", {LOAN_ORDER}), or with per="person" for each person')
def next(
    column: Expression, rows: int = 1, *, order_by: Any, per: Any = None
) -> Window:
    """A column in the row after, or this many rows after. NULL if there is none."""
    looks = Place("next", _readable("next", column), _far("next", rows))
    return in_order(looks, order_by, per)


def _far(name: str, rows: int) -> int:
    if type(rows) is not int or rows < 1:
        raise ValueError(f"fn.{name}() looks 1 or more rows away, not {rows!r}")
    return rows


def _call(name: str, column: Expression, *arguments: object) -> Call:
    return Call(name, (as_computed(_readable(name, column)), *arguments))


def _beside(total: Aggregate, per: Any, of_all: bool) -> Total:
    """The total for aggregate(), or the one beside each row that these ask for."""
    if not isinstance(of_all, bool):
        raise TypeError(f"of_all is True or left out. Did you mean per={of_all!r}?")
    if of_all and per is not None:
        raise ValueError(f"{total!r} takes per or of_all=True, not both")
    return window(total, per) if of_all or per is not None else total


def _count(column: Expression) -> Aggregate:
    return Aggregate(CountRows, "*") if column == "*" else _total(Count, column)


def _percentile(column: Expression, fraction: float | Decimal) -> Aggregate:
    # through str, since 0.9 as a float is not quite nine tenths
    along = Decimal(str(fraction)) if type(fraction) in (int, float) else fraction
    if not isinstance(along, Decimal) or along.is_nan() or not 0 <= along <= 1:
        raise ValueError(f"fn.percentile() takes a fraction 0 to 1, not {fraction!r}")
    return _total(Percentile, column, along)


def _total(
    function: type[Accumulator], column: Expression, *arguments: object
) -> Aggregate:
    refuse_windows(f"fn.{function.name}()", _readable(function.name, column))
    return Aggregate(function, column, arguments)


def _readable(name: str, column: Expression) -> Expression:
    if isinstance(column, Col):
        raise TypeError(f"fn.{name}() takes the column's name alone: {column.name!r}")
    if not isinstance(column, (str, Computed)):
        raise TypeError(
            f"fn.{name}() takes a column's name or a function of one, not {column!r}"
        )
    if column == "*":
        raise ValueError(f"fn.{name}() needs a column's name, not '*'")
    return column
