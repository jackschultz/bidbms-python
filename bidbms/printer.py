"""A resolved query as SQL, for reading. SQL runs the clauses of a SELECT in one
order, so a step written later than its place there reads a subquery."""

from __future__ import annotations

from typing import Any

from .conditions import Condition, format_conditions
from .functions import (
    Expression,
    columns_in,
    expression_sql,
    is_arithmetic,
    with_name,
)
from .resolve import (
    Filtered,
    FirstPer,
    Grouped,
    InnerQuery,
    Joined,
    Page,
    QuerySource,
    Resolved,
    Source,
    Windowed,
    unused,
)
from .windows import OrderTerm, order_sql

JOIN_WORDS = {"inner": "JOIN", "left": "LEFT JOIN", "full": "FULL OUTER JOIN"}

# Some SQL, and a value for each ? in it.
Sql = tuple[str, list[Any]]
# Each thing in a SELECT's list, and the name to give it, if any.
Listed = list[tuple[str, str]]


def rows_sql(query: Resolved) -> Sql:
    """The SELECT that gives a query's rows."""
    select = _written(query)
    items = [item for _, item in query.selected]
    if select.paged and select.order != query.order:
        select.nest(set(columns_in(*items, *(item for item, _, _ in query.order))))
    select.order = query.order
    if query.as_they_are and not select.nested:
        return select.sql([("*", "")])
    return select.sql([(select.shown(item), name) for name, item in query.selected])


def count_sql(query: Resolved) -> Sql:
    """The SELECT that gives how many rows a query has."""
    select = _written(query.counted())
    if select.grouped is not None or select.paged:
        select.nest(set())
    return select.sql([("COUNT(*)", "")])


def _written(query: Resolved) -> _Select:
    """The query as one SELECT that is still open, around any it had to finish."""
    select = _Select(query)
    _, stages = query.stages()
    for place, (op, before, after) in enumerate(stages):
        select.joins_ahead = any(isinstance(s.op, Joined) for s in stages[place:])
        if not select.has_room(op):
            select.nest(before)
        match op:
            case Joined():
                select.join(op)
            case Filtered(_, conditions):
                select.filter(conditions)
            case Grouped():
                select.group(op)
            case Windowed(_, windows):
                select.windows |= op.cells
                select.names |= {c: select.shown(window) for c, window in windows}
            case FirstPer():
                select.number(op, after)
            case Page():
                select.page(op)
    return select


class _Select:
    """One SELECT, filled in a clause at a time."""

    def __init__(self, query: Resolved) -> None:
        source, selected = query.source, query.selected
        self._answers = {name for name, _ in selected}  # what the whole query gives
        # so a subquery lists its columns in the order the query around it does
        self._first = list(dict.fromkeys(columns_in(*(item for _, item in selected))))
        self.nested = False  # whether it reads a subquery made here
        self.joins_ahead = False
        self.names: dict[str, str] = {}  # what each cell of the rows is in SQL here
        self._alias = source.name  # what a name can be qualified with
        self._values: dict[str, list[Any]] = {"from": [], "where": [], "having": []}
        self._from = [self._source(source)]
        self._name_cells(source, f"{source.name}." if query.joined else "")
        self._clear()

    def _clear(self) -> None:
        self._where: list[str] = []
        self._having: list[str] = []
        self.grouped: list[str] | None = None
        self.windows: set[str] = set()  # the cells that window functions answer
        self.paged = False
        self.order: tuple[OrderTerm, ...] = ()
        self._limit: int | None = None
        self._offset: int | None = None

    def has_room(self, op: object) -> bool:
        """Whether this SELECT can still take the op, or has gone past its clause."""
        if self.paged:
            return False
        match op:
            case Joined(_, kind):
                # a full join gives back the rows that a WHERE would then drop
                filtered = kind == "full" and self._where
                return not (filtered or self.windows or self.grouped is not None)
            case Filtered():
                return not self.windows
            case Grouped():
                return not self.windows and self.grouped is None
            case Windowed() | FirstPer():
                # nothing but a window in the list would hide that this is one row
                return self.grouped != [] and not self.windows & op.reads()
        return True

    def shown(self, item: Expression) -> str:
        return expression_sql(item, self.names)

    def join(self, op: Joined) -> None:
        self._name_cells(op.source, f"{op.source.name}.")
        source = self._source(op.source)
        one, other = map(self.shown, op.on)
        self._from.append(f"{JOIN_WORDS[op.kind]} {source} ON {one} = {other}")

    def filter(self, conditions: tuple[Condition, ...]) -> None:
        clause = "where" if self.grouped is None else "having"

        def mark(value: Any) -> str:
            if isinstance(value, InnerQuery):
                text, inside = rows_sql(value.query)
                self._values[clause] += inside
                return f"({text})"
            self._values[clause].append(value)
            return "?"

        text = format_conditions(conditions, mark, self.names)
        (self._where if self.grouped is None else self._having).append(text)

    def group(self, op: Grouped) -> None:
        self.grouped = [self.shown(key) for _, key in op.keys]
        names = {
            name: f"({text})" if is_arithmetic(key) else text
            for (name, key), text in zip(op.keys, self.grouped, strict=True)
        }
        self.names = names | {name: total.sql(self.names) for name, total in op.totals}

    def page(self, op: Page) -> None:
        self.paged = True
        self._limit, self._offset, self.order = op.limit, op.offset, op.order

    def number(self, op: FirstPer, after: set[str]) -> None:
        """Number the rows of each group in a subquery, and keep the first of them."""
        window = "PARTITION BY " + ", ".join(map(self.shown, op.per))
        if op.order:
            window += " ORDER BY " + order_sql(op.order, self.shown)
        number = self.nest(after, f"ROW_NUMBER() OVER ({window})")
        self._where.append(f"{number} <= {op.n}")

    def nest(self, cells: set[str], number: str = "") -> str:
        """Make this a subquery, and start a SELECT that reads these cells of it, and
        the number too when there is one, whose name is returned."""
        ordered = dict.fromkeys((*self._first, *self.names))
        wanted = [cell for cell in ordered if cell in cells and cell in self.names]
        tables = {cell.rpartition(".")[0] for cell in wanted} - {""}
        # the rows of one table keep its name, so that loans.id is still loans.id
        made = "numbered" if number else "answered"
        [self._alias] = tables if len(tables) == 1 else [made]
        labels: dict[str, str] = {}
        for cell in wanted:
            name = cell.rpartition(".")[2] if len(tables) == 1 else cell
            labels[cell] = unused(name.replace(".", "_"), labels.values())
        listed = [(self.names[cell], label) for cell, label in labels.items()]
        numbered = unused("n", {*labels.values(), *self._answers})
        if number:
            listed.append((number, numbered))
        # an aggregate is one row, which SQL has to be told when no total is read
        nothing = "COUNT(*)" if self.grouped == [] else "1"
        text, values = self.sql(listed or [(nothing, "")])
        self._from = [f"({text}) AS {self._alias}"]
        self._values = {"from": values, "where": [], "having": []}
        self._clear()
        prefix = f"{self._alias}." if tables and len(tables) == 1 else ""
        prefix = prefix or (f"{self._alias}." if self.joins_ahead else "")
        self.names = {cell: prefix + label for cell, label in labels.items()}
        self.nested = True
        return prefix + numbered

    def sql(self, listed: Listed) -> Sql:
        shown = ", ".join(with_name(*each) for each in listed)
        parts = [f"SELECT {shown} FROM {' '.join(self._from)}"]
        if self._where:
            parts.append("WHERE " + " AND ".join(self._where))
        if self.grouped:
            parts.append("GROUP BY " + ", ".join(self.grouped))
        if self._having:
            parts.append("HAVING " + " AND ".join(self._having))
        if self.order:
            sort = order_sql(self.order, lambda item: self._sort(item, listed))
            parts.append("ORDER BY " + sort)
        if self._limit is not None:
            parts.append(f"LIMIT {self._limit}")
        if self._offset is not None:
            parts.append(f"OFFSET {self._offset}")
        return " ".join(parts), [v for each in self._values.values() for v in each]

    def _sort(self, item: Expression, listed: Listed) -> str:
        """What ORDER BY calls this. It reads the names in the list before columns."""
        text, names = self.shown(item), [name for _, name in listed]
        for shown, name in listed:
            if shown == text and names.count(name) == 1:
                return text if with_name(shown, name) == text else name
        return f"{self._alias}.{text}" if text in names else text

    def _source(self, source: Source) -> str:
        if not isinstance(source, QuerySource):
            return source.name
        text, values = rows_sql(source.query)
        self._values["from"] += values
        return f"({text}) AS {source.name}"

    def _name_cells(self, source: Source, prefix: str) -> None:
        self.names |= {prefix + col: prefix + col for col in source.columns}

