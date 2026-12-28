"""What a query works out from a row, such as fn.year("lent_at") or col("pages") + 1.

A new function is a row in FUNCTIONS and a few lines in fn.py."""

from __future__ import annotations

import operator
from collections.abc import Callable, Container, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, ClassVar, NoReturn, override

from .arithmetic import ADD, DIVIDE, MULTIPLY, SUBTRACT, Versions
from .hints import Explained
from .types import TYPES, CellValue, ColumnDef, Row, unknown_column


@dataclass(frozen=True)
class Function:
    """How a function is written in SQL, and a version of it for each set of
    types it takes. It runs on no NULL: the answer to NULL is NULL."""

    sql_format: str  # with {0} for the first thing it takes, and {1} for the next
    versions: Versions


# The first day of the year, quarter, month or week that a date is in.
FIRST_DAYS: dict[str, Callable[[date], date]] = {
    "year": lambda day: day.replace(month=1, day=1),
    "quarter": lambda day: day.replace(month=(day.month - 1) // 3 * 3 + 1, day=1),
    "month": lambda day: day.replace(day=1),
    "week": lambda day: day - timedelta(days=day.weekday()),
}

FUNCTIONS = {
    "year": Function(
        "CAST(EXTRACT(YEAR FROM {0}) AS INT)",
        {("date",): ("int", lambda day: day.year)},
    ),
    "month": Function(
        "CAST(EXTRACT(MONTH FROM {0}) AS INT)",
        {("date",): ("int", lambda day: day.month)},
    ),
    "date_trunc": Function(
        "CAST(DATE_TRUNC({1}, {0}) AS DATE)",
        {("date", "text"): ("date", lambda day, unit: FIRST_DAYS[unit](day))},
    ),
    "+": Function("{0} + {1}", ADD),
    "-": Function("{0} - {1}", SUBTRACT),
    "*": Function("{0} * {1}", MULTIPLY),
    # other databases drop the fraction when both are ints, and 1. keeps it
    "/": Function("{0} * 1. / {1}", DIVIDE),
}
ARITHMETIC = frozenset("+-*/")


class Signs(Explained):
    """What + - * and / make of a thing in a query."""

    not_yet = ""  # why it can't take them, for what isn't worked out from one row

    def __add__(self, other: Any) -> Call:
        return _arithmetic("+", self, other)

    def __radd__(self, other: Any) -> Call:
        return _arithmetic("+", other, self)

    def __sub__(self, other: Any) -> Call:
        return _arithmetic("-", self, other)

    def __rsub__(self, other: Any) -> Call:
        return _arithmetic("-", other, self)

    def __mul__(self, other: Any) -> Call:
        return _arithmetic("*", self, other)

    def __rmul__(self, other: Any) -> Call:
        return _arithmetic("*", other, self)

    def __truediv__(self, other: Any) -> Call:
        return _arithmetic("/", self, other)

    def __rtruediv__(self, other: Any) -> Call:
        return _arithmetic("/", other, self)

    def __lt__(self, other: Any) -> NoReturn:
        raise self._not_a_condition("<", other)

    def __le__(self, other: Any) -> NoReturn:
        raise self._not_a_condition("<=", other)

    def __gt__(self, other: Any) -> NoReturn:
        raise self._not_a_condition(">", other)

    def __ge__(self, other: Any) -> NoReturn:
        raise self._not_a_condition(">=", other)

    def _not_a_condition(self, sign: str, other: Any) -> TypeError:
        tested = self.name if isinstance(self, Col) else self
        named = ""
        if self.not_yet:
            named, tested = f".aggregate(total={self!r})", "total"
        return TypeError(
            f"A condition is a column, an operator and a value. "
            f"Write {named}.where({tested!r}, {sign!r}, {other!r})"
        )


class Computed(Signs):
    """A column, or something worked out from a row."""

    _kind: ClassVar[str] = "A column"

    def inside(self) -> Iterator[Computed]:
        """What it is worked out from, one level down."""
        return iter(())

    def changed(self, change: Callable[[Expression], Expression]) -> Computed:
        """The same, once change() is made to each thing it is worked out from."""
        raise NotImplementedError

    def sql(self, names: dict[str, str]) -> str:
        """It in SQL, with names giving what stands behind a name."""
        raise NotImplementedError

    def answer(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        """The type it answers with, and whether that can be NULL."""
        raise NotImplementedError

    def reader(self, columns: dict[str, ColumnDef]) -> Callable[[Row], Any]:
        """A function that works it out from a row of these columns."""
        raise NotImplementedError


@dataclass(frozen=True)
class Col(Computed):
    """A column by its name, where a plain string would be text."""

    name: str

    def __repr__(self) -> str:
        return f"col({self.name!r})"

    @override
    def changed(self, change: Callable[[Expression], Expression]) -> Computed:
        return self

    def sql(self, names: dict[str, str]) -> str:
        return names.get(self.name, self.name)

    def answer(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        if self.name not in columns:
            raise unknown_column(self.name, columns)
        return columns[self.name]

    @override
    def reader(self, columns: dict[str, ColumnDef]) -> Callable[[Row], Any]:
        return operator.itemgetter(self.name)


def col(name: str) -> Col:
    """A column to compare with, name or do arithmetic on, as in
    where("pages_read", "<", col("pages")) and col("pages") + 1."""
    if not isinstance(name, str):
        raise TypeError(f"col() takes a column's name, not {name!r}")
    return Col(name)


@dataclass(frozen=True)
class Call(Computed):
    """A function and what it takes: columns, more of these, and plain values."""

    name: str
    takes: tuple[Any, ...]

    def __repr__(self) -> str:
        if self.name in ARITHMETIC:
            one, other = map(_bracketed, self.takes, map(repr, self.takes))
            return f"{one} {self.name} {other}"
        first, *rest = self.takes
        shown = first.name if isinstance(first, Col) else first
        return f"fn.{self.name}({', '.join(map(repr, (shown, *rest)))})"

    def inside(self) -> Iterator[Computed]:
        return (each for each in self.takes if isinstance(each, Computed))

    @override
    def changed(self, change: Callable[[Expression], Expression]) -> Computed:
        takes = tuple(
            as_computed(change(each)) if isinstance(each, Computed) else each
            for each in self.takes
        )
        return replace(self, takes=takes)

    def sql(self, names: dict[str, str]) -> str:
        shown = [
            each.sql(names) if isinstance(each, Computed) else _value_sql(each)
            for each in self.takes
        ]
        if self.name in ARITHMETIC:
            shown = list(map(_bracketed, self.takes, shown))
        return FUNCTIONS[self.name].sql_format.format(*shown)

    def _version(
        self, columns: dict[str, ColumnDef]
    ) -> tuple[str, Callable[..., CellValue]]:
        """The version of the function for the types it is given here."""
        kinds = tuple(
            each.answer(columns).col_type.name
            if isinstance(each, Computed)
            else _type_name(each)
            for each in self.takes
        )
        versions = FUNCTIONS[self.name].versions
        if kinds not in versions:
            raise _wrong_types(self, kinds)
        return versions[kinds]

    def answer(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        gives, _ = self._version(columns)
        nullable = any(each.answer(columns).nullable for each in self.inside())
        return ColumnDef(TYPES[gives], nullable=nullable)

    def reader(self, columns: dict[str, ColumnDef]) -> Callable[[Row], Any]:
        _, run = self._version(columns)
        reads = [
            each.reader(columns) if isinstance(each, Computed) else _always(each)
            for each in self.takes
        ]

        def value(row: Row) -> CellValue | None:
            given = [read(row) for read in reads]
            if None in given:
                return None
            try:
                return run(*given)
            except ValueError as exc:
                raise ValueError(f"{self!r}: {exc}") from exc

        return value


# What can stand where a column does: its name, or something worked out.
Expression = str | Computed
# Each expression in a select or a group key, after its name in the rows.
Named = tuple[tuple[str, Expression], ...]


def _arithmetic(sign: str, one: Any, other: Any) -> Call:
    for each in (one, other):
        if isinstance(each, Computed):
            continue
        if type(each) in (int, float, Decimal, date):
            TYPES[_type_name(each)].validate(each)
            continue
        if isinstance(each, str):
            why = f"{each!r} is text; for the column, write col({each!r})"
        elif isinstance(each, Signs):
            why = f"{each!r} {each.not_yet}"
        else:
            why = f"not {each!r}"
        raise TypeError(f"{sign} takes numbers, dates and columns: {why}")
    return Call(sign, (one, other))


def _bracketed(given: Any, shown: str) -> str:
    """One side of an arithmetic sign, in brackets when it is arithmetic too."""
    return f"({shown})" if is_arithmetic(given) else shown


def is_arithmetic(given: object) -> bool:
    return isinstance(given, Call) and given.name in ARITHMETIC


def _always(value: Any) -> Callable[[Row], Any]:
    return lambda _row: value


def _type_name(value: object) -> str:
    """The type a plain value is."""
    return next(kind.name for kind in TYPES.values() if type(value) is kind.python_type)


def _value_sql(value: Any) -> str:
    match value:
        case str():
            return f"'{value}'"
        case date():
            return f"DATE '{value}'"
        case Decimal():
            shown = format(value, "f")
            # with no point in it, SQL would take it for an int
            return shown if "." in shown else f"CAST({shown} AS NUMERIC)"
    return repr(value)


def _wrong_types(call: Call, kinds: tuple[str, ...]) -> TypeError:
    # an instant is in one year here and in another there
    why = ", whose date depends on the time zone" if "instant" in kinds else ""
    if call.name in ARITHMETIC:
        one, other = kinds
        return TypeError(f"{call!r}: {call.name} can't take {one} and {other}{why}")
    [takes, *_] = [version[0] for version in FUNCTIONS[call.name].versions]
    first = call.takes[0]
    shown = first.name if isinstance(first, Col) else first
    return TypeError(
        f"fn.{call.name}() takes a {takes} column: {shown} is {kinds[0]}{why}"
    )


def as_computed(expression: Expression) -> Computed:
    return Col(expression) if isinstance(expression, str) else expression


def every_part(*expressions: Expression) -> Iterator[Computed]:
    """These expressions, and each one inside them."""
    for each in map(as_computed, expressions):
        yield each
        yield from every_part(*each.inside())


def columns_in(*expressions: Expression) -> Iterator[str]:
    """Every column that these read."""
    return (each.name for each in every_part(*expressions) if isinstance(each, Col))


def rewritten(
    expression: Expression, instead: Mapping[Any, Expression]
) -> Expression:
    """The expression, with what stands instead of each part of it in place."""
    if (part := as_computed(expression)) in instead:
        return instead[part]
    if isinstance(expression, str):
        return expression
    return expression.changed(lambda each: rewritten(each, instead))


def names_read(selected: Named) -> set[str]:
    """The names select() gives that something else in it reads."""
    given = {name for name, item in selected if name != item}
    return {c for name, item in selected for c in columns_in(item) if c != name} & given


def spelled_out(selected: Named, columns: Container[str]) -> Named:
    """What select() was given, with what a name there stands for in its place
    wherever something else reads it. A column of that name comes first."""
    given = dict(selected)
    names = {name for name in names_read(selected) if name not in columns}

    def whole(name: str, *around: str) -> Expression:
        if name in around:
            loop = " needs ".join((*around[around.index(name) :], name))
            raise ValueError(f"select() can't work these out: {loop}")
        others = names.intersection(columns_in(given[name])) - {name}
        instead = {Col(other): whole(other, *around, name) for other in others}
        return rewritten(given[name], instead)

    return tuple((name, whole(name) if names else item) for name, item in selected)


def expression_sql(expression: Expression, names: dict[str, str]) -> str:
    """The expression in SQL, with names giving what stands behind a name."""
    return as_computed(expression).sql(names)


def listed(named: Named, names: dict[str, str]) -> str:
    """Expressions as SQL lists them, with AS where the name is another one."""
    shown = ((expression_sql(item, names), name) for name, item in named)
    return ", ".join(with_name(*each) for each in shown)


def with_name(sql: str, name: str) -> str:
    """This SQL, with AS and a name unless it is a column that has the name."""
    column = sql.rpartition(".")[2] if sql.replace(".", "_").isidentifier() else ""
    return sql if name in ("", column) else f"{sql} AS {name}"


def expression_def(
    expression: Expression, columns: dict[str, ColumnDef]
) -> ColumnDef:
    """The type an expression answers with, and whether it can be NULL, once
    its columns are known to be there and of the type it takes."""
    return as_computed(expression).answer(columns)


def reader(
    expression: Expression, columns: dict[str, ColumnDef]
) -> Callable[[Row], Any]:
    """A function that works the expression out from a row of these columns."""
    return as_computed(expression).reader(columns)
