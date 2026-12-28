"""Iterator-model query planner and execution plan nodes for bidbms."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

from .aggregates import Accumulator, NamedAggregates
from .conditions import (
    SET_OPERATORS,
    Comparison,
    Condition,
    each_condition,
    format_conditions,
    map_conditions,
    matcher,
)
from .functions import (
    Expression,
    Named,
    expression_sql,
    listed,
    reader,
)
from .types import (
    CellValue,
    ColumnDef,
    Row,
    open_csv_rows,
    parse_csv_cell,
)
from .windows import NamedWindows, OrderTerm, order_sql


class PlanNode:
    """Base iterator-model plan node exposing open() / next() / close()."""

    blocking: bool = False

    def children(self) -> tuple[PlanNode, ...]:
        return ()

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        if children:
            raise TypeError(f"{type(self).__name__} takes no children")

    def extra_stats(self) -> tuple[str, ...]:
        return ()

    def describe(self) -> str:
        return type(self).__name__

    def open(self) -> None:
        for child in self.children():
            child.open()

    def next(self) -> Row | None:
        raise NotImplementedError

    def close(self) -> None:
        for child in self.children():
            child.close()


class SourceNode(PlanNode):
    """A node that reads a source, and names the cells of its rows."""

    names: tuple[str, ...]
    reopened: bool = False  # as the inner side of a join is, once per outer row


class Scan(SourceNode):
    """Read rows one at a time from a CSV table file (storage boundary)."""

    def __init__(
        self,
        path: Path,
        table: str,
        columns: dict[str, ColumnDef],
        needed: tuple[str, ...],
        *,
        qualified: bool = False,
    ) -> None:
        self.path = path
        self.table = table
        self.columns = columns
        self.needed = needed
        # In a join, a row names each cell table.column.
        self.names = tuple(
            f"{table}.{col}" if qualified else col for col in needed
        )
        col_index = {col: idx for idx, col in enumerate(columns)}
        self._needed_specs = tuple(
            (col_index[col], name, columns[col])
            for col, name in zip(needed, self.names, strict=True)
        )
        self.bytes_read: int = 0
        self._file: IO[str] | None = None
        self._rows: Iterator[list[str | None]] | None = None

    def describe(self) -> str:
        cols = ", ".join(self.needed) if self.needed else "(none)"
        return f"Scan (table={self.table}, columns={cols})"

    def extra_stats(self) -> tuple[str, ...]:
        return (f"bytes={self.bytes_read:,}",)

    def open(self) -> None:
        # A join opens its inner Scan once per outer row, so bytes_read adds up.
        self.close()
        self._file = open(self.path, newline="", encoding="utf-8")  # noqa: SIM115
        try:
            self._rows = open_csv_rows(self._file, self.path.name, self.columns)
        except BaseException:
            self.close()
            raise

    def next(self) -> Row | None:
        if self._rows is None:
            return None
        raw = next(self._rows, None)
        if raw is None:
            return None
        return {
            col: parse_csv_cell(col, col_def, raw[idx])
            for idx, col, col_def in self._needed_specs
        }

    def close(self) -> None:
        if self._file is not None:
            try:
                raw_stream = getattr(self._file, "buffer", None)
                if raw_stream is not None and hasattr(raw_stream, "raw"):
                    self.bytes_read += raw_stream.raw.tell()
            except OSError:
                pass
            self._file.close()
            self._file = None
            self._rows = None


class QueryRows(SourceNode):
    """The rows of a query used as a table. When it is reopened, the query runs
    on the first open only, and each later one gives the same rows again."""

    def __init__(self, child: PlanNode, name: str, cells: dict[str, str]) -> None:
        self.child = child
        self.name = name
        self.cells = cells  # each cell's name here, and in the query's own row
        self.names = tuple(cells)
        self._kept: list[Row] | None = None
        self._rows: Iterator[Row] = iter(())

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return () if self._kept is None else (f"buffered={len(self._kept):,}",)

    def describe(self) -> str:
        columns = ", ".join(name.rpartition(".")[2] for name in self.names)
        return f"Query {self.name} (columns={columns or '(none)'})"

    def open(self) -> None:
        if not self.reopened:
            self.child.open()
            self._rows = iter(self.child.next, None)
            return
        if self._kept is None:
            self._kept = execute_plan(self.child)
        self._rows = iter(self._kept)

    def next(self) -> Row | None:
        row = next(self._rows, None)
        if row is None:
            return None
        return {name: row[selected] for name, selected in self.cells.items()}


class NestedLoopJoin(PlanNode):
    """Join two inputs by reading the whole inner one for every outer row.

    A full join reads the inner one again at the end, for rows that never matched."""

    def __init__(
        self,
        outer: PlanNode,
        inner: PlanNode,
        outer_col: Expression,
        inner_col: str,
        kind: str,
        columns: dict[str, ColumnDef],
        outer_names: tuple[str, ...],
        inner_names: tuple[str, ...],
    ) -> None:
        self.outer = outer
        self.inner = inner
        self.outer_col = outer_col
        self.inner_col = inner_col
        self.kind = kind
        self._read_outer = reader(outer_col, columns)
        self._no_outer_match: Row = dict.fromkeys(outer_names)
        self._no_inner_match: Row = dict.fromkeys(inner_names)
        self._outer_row: Row | None = None
        self._matched: bool = False
        self._matched_inner: set[int] = set()
        self._inner_idx: int = 0
        self._emitting_unmatched_inner: bool = False

    def children(self) -> tuple[PlanNode, ...]:
        return (self.outer, self.inner)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        self.outer, self.inner = children

    def describe(self) -> str:
        names = {
            "inner": "Nested Loop Join",
            "left": "Nested Loop Left Join",
            "full": "Nested Loop Full Join",
        }
        outer = expression_sql(self.outer_col, {})
        return f"{names[self.kind]} ({outer} = {self.inner_col})"

    def open(self) -> None:
        # The inner input is opened in next(), once for each outer row.
        self._outer_row = None
        self._matched = False
        self._matched_inner = set()
        self._inner_idx = 0
        self._emitting_unmatched_inner = False
        self.outer.open()

    def next(self) -> Row | None:
        while True:
            if self._emitting_unmatched_inner:
                while (inner_row := self.inner.next()) is not None:
                    idx = self._inner_idx
                    self._inner_idx += 1
                    if idx not in self._matched_inner:
                        return {**self._no_outer_match, **inner_row}
                return None

            if self._outer_row is None:
                self._outer_row = self.outer.next()
                if self._outer_row is None:
                    if self.kind != "full":
                        return None
                    self._emitting_unmatched_inner = True
                    self._inner_idx = 0
                    self.inner.open()
                    continue
                self._matched = False
                self._inner_idx = 0
                self.inner.open()

            key = self._read_outer(self._outer_row)
            while (inner_row := self.inner.next()) is not None:
                idx = self._inner_idx
                self._inner_idx += 1
                if key is not None and inner_row[self.inner_col] == key:
                    self._matched = True
                    if self.kind == "full":
                        self._matched_inner.add(idx)
                    return {**self._outer_row, **inner_row}

            outer_row, self._outer_row = self._outer_row, None
            if self.kind in ("left", "full") and not self._matched:
                return {**outer_row, **self._no_inner_match}


class Subquery(PlanNode):
    """A query inside a condition. It runs once, before the rows are read."""

    def __init__(self, child: Project, number: int, column: str, op: str) -> None:
        self.child: PlanNode = child
        self.number = number
        self.column = column
        self.op = op
        [(self.selected, _)] = child.selected
        self.values: list[CellValue | None] = []

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Subquery {self.number}"

    def open(self) -> None:
        self.values = []
        self.child.open()

    def next(self) -> Row | None:
        row = self.child.next()
        if row is not None:
            self.values.append(row[self.selected])
        return row

    def answer(self) -> CellValue | tuple[CellValue | None, ...] | None:
        """What it found: a list for in and not in, and one value for the rest."""
        if self.op in SET_OPERATORS:
            return tuple(self.values)
        if len(self.values) > 1:
            instead = {
                "=": ", or 'in' to match any of them",
                "!=": ", or 'not in' to match none of them",
            }.get(self.op, "")
            raise ValueError(
                f"{self.column} {self.op} takes one value, and the query gave "
                f"{len(self.values)} rows; use an aggregate or .limit(1) in the "
                f"query{instead}"
            )
        return self.values[0] if self.values else None


def subqueries_in(filters: tuple[Condition, ...]) -> tuple[Subquery, ...]:
    """Every subquery the filters compare with."""
    values = (value for _, _, value in each_condition(filters))
    return tuple(value for value in values if isinstance(value, Subquery))


def row_test(
    filters: tuple[Condition, ...],
    columns: dict[str, ColumnDef],
    subqueries: tuple[PlanNode, ...],
) -> Callable[[Row], bool]:
    """Run the filters' subqueries, and return the test of one row."""
    for subquery in subqueries:
        execute_plan(subquery)

    def answered(tested: Expression, op: str, value: object) -> Comparison:
        return (tested, op, value.answer() if isinstance(value, Subquery) else value)

    return matcher(map_conditions(filters, answered), columns)


class Filter(PlanNode):
    """Pull rows from child and return only those that match every filter."""

    def __init__(
        self,
        child: PlanNode,
        columns: dict[str, ColumnDef],
        filters: tuple[Condition, ...],
    ) -> None:
        self.child = child
        self.columns = columns
        self.filters = filters
        self.subqueries: tuple[PlanNode, ...] = subqueries_in(filters)
        self._matches: Callable[[Row], bool] | None = None
        self.removed: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child, *self.subqueries)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        self.child, *subqueries = children
        self.subqueries = tuple(subqueries)

    def extra_stats(self) -> tuple[str, ...]:
        return (f"removed={self.removed:,}",)

    def describe(self) -> str:
        def show(value: CellValue | Subquery | None) -> str:
            if isinstance(value, Subquery):
                return f"(subquery {value.number})"
            return "NULL" if value is None else repr(value)

        return f"Filter ({format_conditions(self.filters, show)})"

    def open(self) -> None:
        self.removed = 0
        self._matches = row_test(self.filters, self.columns, self.subqueries)
        self.child.open()

    def next(self) -> Row | None:
        assert self._matches is not None
        while (row := self.child.next()) is not None:
            if self._matches(row):
                return row
            self.removed += 1
        return None


class Sort(PlanNode):
    """Blocking node: pull all matching rows, sort in memory, yield one by one."""

    blocking: bool = True

    def __init__(
        self,
        child: PlanNode,
        order_by: tuple[OrderTerm, ...],
        keep: tuple[str, ...],
        columns: dict[str, ColumnDef],
    ) -> None:
        self.child = child
        self.order_by = order_by
        self.keep = keep  # the columns that a node above this one reads
        self._terms = [
            (reader(item, columns), direction, nulls)
            for item, direction, nulls in order_by
        ]
        self.rows: list[Row] | None = None
        self.index: int = 0
        self.buffered: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"buffered={self.buffered:,}",)

    def describe(self) -> str:
        return f"Sort (by={_order_shown(self.order_by)})"

    def open(self) -> None:
        self.rows = None
        self.index = 0
        self.buffered = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.rows is None:
            rows: list[Row] = []
            while (row := self.child.next()) is not None:
                rows.append({col: row[col] for col in self.keep})
            self.buffered = len(rows)
            for read, direction, nulls in reversed(self._terms):
                keys = [read(row) for row in rows]
                missing = [place for place, key in enumerate(keys) if key is None]
                present = [place for place, key in enumerate(keys) if key is not None]
                present.sort(key=keys.__getitem__, reverse=(direction == "desc"))
                places = (
                    missing + present
                    if nulls == "first"
                    else present + missing
                )
                rows = [rows[place] for place in places]
            self.rows = rows
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def close(self) -> None:
        self.rows = None
        self.index = 0
        self.child.close()


class Offset(PlanNode):
    """Pull and discard the first n rows from child before passing rows on."""

    def __init__(self, child: PlanNode, n: int) -> None:
        self.child = child
        self.n = n
        self.skipped: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"skipped={self.skipped:,}",)

    def describe(self) -> str:
        return f"Offset (skip={self.n})"

    def open(self) -> None:
        self.skipped = 0
        self.child.open()

    def next(self) -> Row | None:
        while self.skipped < self.n:
            if self.child.next() is None:
                return None
            self.skipped += 1
        return self.child.next()


class Limit(PlanNode):
    """Return at most n rows from child, then stop calling child.next()."""

    def __init__(self, child: PlanNode, n: int) -> None:
        self.child = child
        self.n = n
        self.returned: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Limit (count={self.n})"

    def open(self) -> None:
        self.returned = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.returned >= self.n:
            return None
        row = self.child.next()
        if row is None:
            return None
        self.returned += 1
        return row


class LimitPer(PlanNode):
    """Return at most n rows for each value of some columns, the first to come."""

    def __init__(
        self,
        child: PlanNode,
        n: int,
        per: tuple[Expression, ...],
        columns: dict[str, ColumnDef],
    ) -> None:
        self.child = child
        self.n = n
        self.per = per
        self._read = [reader(item, columns) for item in per]
        self.returned: Counter[tuple[CellValue | None, ...]] = Counter()

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Limit (count={self.n}, per={_shown(self.per)})"

    def open(self) -> None:
        self.returned.clear()
        self.child.open()

    def next(self) -> Row | None:
        while (row := self.child.next()) is not None:
            key = tuple(read(row) for read in self._read)
            if self.returned[key] < self.n:
                self.returned[key] += 1
                return row
        return None


class Project(PlanNode):
    """Keep only the selected columns and functions, in SELECT order."""

    def __init__(
        self,
        child: PlanNode,
        selected: Named,
        columns: dict[str, ColumnDef],
    ) -> None:
        self.child = child
        self.selected = selected
        self._read = [(name, reader(item, columns)) for name, item in selected]

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def describe(self) -> str:
        return f"Project (columns={listed(self.selected, {})})"

    def next(self) -> Row | None:
        row = self.child.next()
        if row is None:
            return None
        return {name: read(row) for name, read in self._read}


def _shown(expressions: tuple[Expression, ...]) -> str:
    return ", ".join(expression_sql(each, {}) for each in expressions)


def _order_shown(terms: tuple[OrderTerm, ...]) -> str:
    return order_sql(terms, lambda item: expression_sql(item, {}))


def _cell_reader(
    reads: Expression, columns: dict[str, ColumnDef]
) -> Callable[[Row], CellValue | None]:
    """What a total or a window function takes from a row. COUNT(*) takes nothing."""
    return (lambda _row: None) if reads == "*" else reader(reads, columns)


class HashAggregate(PlanNode):
    """Blocking node: keep one accumulator per aggregate for each group, then
    return a row per group. With no group key, no rows still make one group."""

    blocking: bool = True

    def __init__(
        self,
        child: PlanNode,
        group_by: Named,
        aggregates: NamedAggregates,
        columns: dict[str, ColumnDef],
    ) -> None:
        self.child = child
        self.group_by = group_by
        self.aggregates = aggregates
        self._read_key = [reader(item, columns) for _, item in group_by]
        self._read_values = [_cell_reader(a.reads, columns) for _, a in aggregates]
        self.rows: list[Row] | None = None
        self.index: int = 0
        self.groups: int = 0

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"groups={self.groups:,}",) if self.group_by else ()

    def describe(self) -> str:
        aggs = ", ".join(f"{agg.sql({})} AS {name}" for name, agg in self.aggregates)
        if not self.group_by:
            return f"Aggregate ({aggs})"
        keys = f"by={listed(self.group_by, {})}"
        return f"HashAggregate ({keys}; {aggs})" if aggs else f"HashAggregate ({keys})"

    def open(self) -> None:
        self.rows = None
        self.index = 0
        self.groups = 0
        self.child.open()

    def next(self) -> Row | None:
        if self.rows is None:
            self.rows = self._group_rows()
            self.groups = len(self.rows)
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def _group_rows(self) -> list[Row]:
        groups: dict[tuple[CellValue | None, ...], list[Accumulator]] = {}
        while (row := self.child.next()) is not None:
            key = tuple(read(row) for read in self._read_key)
            if key not in groups:
                groups[key] = [agg.start() for _, agg in self.aggregates]
            for read, acc in zip(self._read_values, groups[key], strict=True):
                acc.step(read(row))
        if not self.group_by and not groups:
            groups[()] = [agg.start() for _, agg in self.aggregates]
        names = [name for name, _ in self.group_by]
        return [
            dict(zip(names, key, strict=True))
            | {
                name: acc.finalize()
                for (name, _), acc in zip(self.aggregates, accs, strict=True)
            }
            for key, accs in groups.items()
        ]

    def close(self) -> None:
        self.rows = None
        self.index = 0
        self.child.close()


class WindowAgg(PlanNode):
    """Add a cell to each row for every window function that has this per and this
    order. The rows come sorted by both, and one group of them is read at a time."""

    def __init__(
        self,
        child: PlanNode,
        windows: NamedWindows,
        columns: dict[str, ColumnDef],
    ) -> None:
        self.child = child
        self.windows = windows
        window = windows[0][1]
        self.per = window.groups
        self.order_by = window.order
        self._read_group = [reader(item, columns) for item in self.per]
        self._read_order = [reader(item, columns) for item, _, _ in self.order_by]
        functions = [(name, window.function) for name, window in windows]
        self._cells = [
            (name, function.in_window, _cell_reader(function.reads, columns))
            for name, function in functions
        ]
        self._started: bool = False
        self._first_of_next: Row | None = None
        self._rows: Iterator[Row] = iter(())
        self.groups: int = 0
        self.buffered: int = 0  # the most rows it had at once

    def children(self) -> tuple[PlanNode, ...]:
        return (self.child,)

    def set_children(self, children: tuple[PlanNode, ...]) -> None:
        (self.child,) = children

    def extra_stats(self) -> tuple[str, ...]:
        return (f"groups={self.groups:,}", f"buffered={self.buffered:,}")

    def describe(self) -> str:
        parts = [f"per={_shown(self.per)}"] if self.per else []
        parts += [f"by={_order_shown(self.order_by)}"] if self.order_by else []
        parts.append(
            ", ".join(f"{w.function.sql({})} AS {name}" for name, w in self.windows)
        )
        return f"WindowAgg ({'; '.join(parts)})"

    def open(self) -> None:
        self._started = False
        self._first_of_next = None
        self._rows = iter(())
        self.groups = 0
        self.buffered = 0
        self.child.open()

    def next(self) -> Row | None:
        row = next(self._rows, None)
        if row is None:
            self._rows = iter(self._next_group())
            row = next(self._rows, None)
        return row

    def _next_group(self) -> list[Row]:
        """The next rows with the same per, each with its new cells."""
        if not self._started:
            self._started = True
            self._first_of_next = self.child.next()
        first, self._first_of_next = self._first_of_next, None
        if first is None:
            return []
        rows, key = [first], [read(first) for read in self._read_group]
        while (row := self.child.next()) is not None:
            if [read(row) for read in self._read_group] != key:
                self._first_of_next = row
                break
            rows.append(row)
        self.groups += 1
        self.buffered = max(self.buffered, len(rows))
        firsts = self._first_ties(rows)
        added = [
            (name, answer([read(row) for row in rows], firsts))
            for name, answer, read in self._cells
        ]
        return [
            row | {name: answers[place] for name, answers in added}
            for place, row in enumerate(rows)
        ]

    def _first_ties(self, rows: list[Row]) -> list[int]:
        """Where the first row tied with each one is. With no order, all of them tie."""
        firsts: list[int] = []
        before: list[CellValue | None] | None = None
        for place, row in enumerate(rows):
            here = [read(row) for read in self._read_order]
            firsts.append(firsts[-1] if here == before else place)
            before = here
        return firsts

    def close(self) -> None:
        self._rows = iter(())
        self._first_of_next = None
        self.child.close()


class Analyze(PlanNode):
    """Instrumentation wrapper recording actual rows and timing per node."""

    def __init__(self, inner: PlanNode) -> None:
        self.inner = inner
        self.blocking = inner.blocking
        self.loops: int = 0
        self.rows_out: int = 0
        self.elapsed_s: float = 0.0

    def children(self) -> tuple[PlanNode, ...]:
        return self.inner.children()

    def describe(self) -> str:
        return self.inner.describe()

    def open(self) -> None:
        # A join opens its inner side once per outer row, so rows and time add up.
        self.loops += 1
        t0 = time.perf_counter()
        self.inner.open()
        self.elapsed_s += time.perf_counter() - t0

    def next(self) -> Row | None:
        t0 = time.perf_counter()
        row = self.inner.next()
        self.elapsed_s += time.perf_counter() - t0
        if row is not None:
            self.rows_out += 1
        return row

    def close(self) -> None:
        t0 = time.perf_counter()
        self.inner.close()
        self.elapsed_s += time.perf_counter() - t0

    def stats(self) -> str:
        parts = [f"rows={self.rows_out:,}"]
        if self.loops > 1:
            parts.append(f"loops={self.loops:,}")
        parts += self.inner.extra_stats()
        parts.append(f"time={self.elapsed_s * 1000:.2f} ms")
        return "[" + ", ".join(parts) + "]"


def wrap_analyze(node: PlanNode) -> Analyze:
    """Wrap every node in a plan tree in place so each records actual stats."""
    if isinstance(node, Analyze):
        return node
    wrapped_children = tuple(wrap_analyze(c) for c in node.children())
    if wrapped_children:
        node.set_children(wrapped_children)
    return Analyze(node)


def execute_plan(plan: PlanNode) -> list[Row]:
    """Run any query plan by pulling rows from the root node until None."""
    results: list[Row] = []
    plan.open()
    try:
        while (row := plan.next()) is not None:
            results.append(row)
    finally:
        plan.close()
    return results


def format_plan(plan: PlanNode, *, _depth: int = 0) -> str:
    """Format a query plan top-down (root first, Scan at bottom)."""
    prefix = "" if _depth == 0 else "  " * (_depth - 1) + "-> "
    line = f"{prefix}{plan.describe()}"
    if isinstance(plan, Analyze):
        line += f"  {plan.stats()}"
    lines = [line]
    lines += (format_plan(child, _depth=_depth + 1) for child in plan.children())
    return "\n".join(lines)
