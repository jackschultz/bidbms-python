"""Window functions: what a row's answer is, from its place among other rows.

A new function that isn't a total is a row in PLACES and a few lines in fn.py."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any, ClassVar, Protocol, override

from .functions import (
    Computed,
    Expression,
    as_computed,
    every_part,
    expression_def,
    expression_sql,
)
from .types import TYPES, CellValue, ColumnDef, Row

# What to sort by, "asc" or "desc", and whether NULLs go "first" or "last".
OrderTerm = tuple[Expression, str, str]
DIRECTIONS = ("asc", "desc")
NULLS_ORDERS = ("first", "last")


def order_term(column: Expression, direction: Any, nulls: Any) -> OrderTerm:
    """One term of an order, once its direction and NULLs make sense."""
    given = {"direction": (direction, DIRECTIONS), "nulls": (nulls, NULLS_ORDERS)}
    for name, (word, words) in given.items():
        if not isinstance(word, str):
            raise TypeError(f"order_by() {name} must be str, not {word!r}")
        if word.lower() not in words:
            both = f". To sort by both, write .order_by({column!r}).order_by({word!r})"
            raise ValueError(
                f"Unsupported order_by() {name}: {word!r} "
                f"(expected {words[0]!r} or {words[1]!r})"
                f"{both if name == 'direction' else ''}"
            )
    return column, direction.lower(), nulls.lower()


def order_sql(terms: Sequence[OrderTerm], show: Callable[[Expression], str]) -> str:
    return ", ".join(
        f"{show(item)} {direction.upper()} NULLS {nulls.upper()}"
        for item, direction, nulls in terms
    )


# (each row's cell, where its first tied row is, how far away) -> each row's answer
Places = Callable[[list[Any], list[int], int], Sequence[CellValue | None]]
PLACES: dict[str, tuple[str, Places]] = {  # and each one's name in SQL
    "rank": ("RANK", lambda _cells, firsts, _: [first + 1 for first in firsts]),
    "previous": ("LAG", lambda cells, _, rows: [None] * rows + cells),
    "next": ("LEAD", lambda cells, _, rows: cells[rows:] + [None] * rows),
}


class OverRows(Protocol):
    """What a window works out: one of PLACES, or a total."""

    __dataclass_fields__: ClassVar[dict[str, Any]]

    @property
    def reads(self) -> Expression: ...

    @property
    def shares_ties(self) -> bool:
        """Whether tied rows answer alike, so that their order changes nothing."""
        ...

    def called(self, per: bool, order_by: bool) -> str:
        """The call that gives it, over rows chosen by these."""
        ...

    def sql(self, names: dict[str, str]) -> str: ...

    def output_column(self, columns: dict[str, ColumnDef]) -> ColumnDef: ...

    def in_window(self, cells: list[Any], firsts: list[int]) -> Sequence[Any]:
        """Every row's answer in one group of rows, given the cell each one reads
        and where the first row tied with it is."""
        ...


@dataclass(frozen=True)
class Place:
    """One of PLACES, and the column it reads, if any."""

    name: str
    reads: Expression = "*"  # "*" for one that reads no column
    rows: int = 0  # how far away previous and next look

    def called(self, per: bool, order_by: bool) -> str:
        far = () if self.rows <= 1 else (repr(self.rows),)
        given = () if self.reads == "*" else (repr(self.reads), *far)
        return f"fn.{self.name}({', '.join((*given, *rows_shown(per, order_by)))})"

    @property
    def shares_ties(self) -> bool:
        return self.name == "rank"

    def sql(self, names: dict[str, str]) -> str:
        far = () if self.rows <= 1 else (str(self.rows),)
        given = () if self.reads == "*" else (expression_sql(self.reads, names), *far)
        return f"{PLACES[self.name][0]}({', '.join(given)})"

    def output_column(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        if self.reads == "*":
            return ColumnDef(TYPES["int"])
        return replace(expression_def(self.reads, columns), nullable=True)

    def in_window(
        self, cells: list[Any], firsts: list[int]
    ) -> Sequence[CellValue | None]:
        return PLACES[self.name][1](cells, firsts, self.rows)


@dataclass(frozen=True)
class Window(Computed):
    """A function over the rows of each group, in an order, as
    fn.rank(per="author_id", order_by="pages") gives."""

    _kind = "A window function"

    function: OverRows
    groups: tuple[Expression, ...] = ()
    order: tuple[OrderTerm, ...] = ()

    def __repr__(self) -> str:
        return self.function.called(bool(self.groups), bool(self.order))

    def inside(self) -> Iterator[Computed]:
        read = () if self.function.reads == "*" else (self.function.reads,)
        ordered = (item for item, _, _ in self.order)
        return map(as_computed, (*read, *self.groups, *ordered))

    @override
    def changed(self, change: Callable[[Expression], Expression]) -> Computed:
        function = self.function
        if function.reads != "*":
            function = replace(function, reads=change(function.reads))
        order = tuple((change(item), way, nulls) for item, way, nulls in self.order)
        found = Window(function, tuple(map(change, self.groups)), order)
        found.require_no_other()
        return found

    def sql(self, names: dict[str, str]) -> str:
        def show(item: Expression) -> str:
            return expression_sql(item, names)

        parts = []
        if self.groups:
            parts.append("PARTITION BY " + ", ".join(map(show, self.groups)))
        if self.order:
            parts.append("ORDER BY " + order_sql(self.order, show))
        return f"{self.function.sql(names)} OVER ({' '.join(parts)})"

    def answer(self, columns: dict[str, ColumnDef]) -> ColumnDef:
        for item in self.inside():
            item.answer(columns)
        return self.function.output_column(columns)

    @override
    def reader(self, columns: dict[str, ColumnDef]) -> Callable[[Row], Any]:
        raise TypeError(f"{self!r} is worked out by WindowAgg, not from one row")

    def require_no_other(self) -> None:
        for each in windows_in(*self.inside()):
            raise ValueError(
                f"{self!r} can't read {each!r}, since both are window functions. Give "
                f"that one a name in select(), and read the name in a second select()"
            )

    def require_no_ties(self, rows: str, keys: Sequence[Sequence[Expression]]) -> None:
        """Refuse an order that can tie, when which row comes first would then
        change the answer. An order can't tie once it holds a whole key."""
        ordered = [item for item, _, _ in self.order]
        settled = {*self.groups, *ordered}
        if not ordered or self.function.shares_ties or any(
            settled.issuperset(key) for key in keys
        ):
            return
        why = f"{self!r} on {rows}: rows can tie in this order, and which comes first "
        if not keys:
            raise ValueError(
                f"{why}would be chance. No columns here are known to differ in every "
                f"row, so select a key of the table in the query this one reads"
            )
        more = [col for col in keys[0] if col not in settled]
        shown = ", ".join([*map(_term_shown, self.order), *map(repr, more)])
        raise ValueError(
            f"{why}would be chance. End it with the key: order_by=[{shown}]"
        )


def _term_shown(term: OrderTerm) -> str:
    """One term as order_by takes it, with what it can leave out left out."""
    column, direction, nulls = term
    if nulls != "last":
        return repr((column, direction, nulls))
    return repr((column, direction) if direction != "asc" else column)


# Each window in a query, after the name of the cell its answer goes in.
NamedWindows = tuple[tuple[str, Window], ...]


def windows_in(*expressions: Expression) -> Iterator[Window]:
    """Every window function in these."""
    return (each for each in every_part(*expressions) if isinstance(each, Window))


def refuse_windows(
    method: str,
    *expressions: Expression,
    fix: str = "Give it a name in select(), and use the name after that",
) -> None:
    """Refuse a window function where only one row can be read."""
    for each in windows_in(*expressions):
        raise ValueError(f"{method} can't take {each!r}. {fix}")


def rows_shown(per: bool, order_by: bool) -> tuple[str, ...]:
    """How a call says which rows it reads, with their columns left out."""
    return (*(("per=...",) if per else ()), *(("order_by=...",) if order_by else ()))


def window(
    function: OverRows, per: Any = None, order: tuple[OrderTerm, ...] = ()
) -> Window:
    """The function over these rows, once its columns make sense."""
    groups = columns_of(per)
    for item in (*groups, *(item for item, _, _ in order)):
        if not isinstance(item, (str, Computed)):
            raise TypeError(
                f"per and order_by take columns and functions of one, not {item!r}"
            )
    found = Window(function, groups, order)
    found.require_no_other()
    return found


def in_order(function: OverRows, order_by: Any, per: Any = None) -> Window:
    """The function over rows in an order, starting again for each value of per."""
    if not order_by:
        raise ValueError("order_by needs a column, or which row is next is chance")
    return window(function, per, tuple(_terms(order_by)))


def columns_of(per: Any) -> tuple[Any, ...]:
    """The columns that per names: none, one, or a list of them."""
    if per is None:
        return ()
    columns = tuple(per) if isinstance(per, (list, tuple)) else (per,)
    if not columns:
        raise ValueError("per needs at least one column, or can be left out")
    return columns


def _terms(order_by: Any) -> Iterator[OrderTerm]:
    for each in order_by if isinstance(order_by, list) else [order_by]:
        column, *way = each if isinstance(each, tuple) else (each,)
        if len(way) > 2 or (way and way[0] not in DIRECTIONS):
            raise ValueError(
                f'order_by takes a column, a (column, "desc") pair, or a list of '
                f"these, not {each!r}"
            )
        yield order_term(column, *way, *("asc", "last")[len(way) :])
