"""The nodes that run a resolved query, each reading only the cells it needs."""

from __future__ import annotations

import itertools
from collections.abc import Iterator

from . import executor
from .aggregates import Aggregate, CountRows
from .conditions import Comparison, Condition, map_conditions
from .executor import (
    Filter,
    HashAggregate,
    Limit,
    LimitPer,
    NestedLoopJoin,
    Offset,
    PlanNode,
    Project,
    QueryRows,
    Sort,
    SourceNode,
    Subquery,
    WindowAgg,
)
from .functions import Expression, columns_in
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
    Stage,
    TableSource,
    Windowed,
)
from .types import ColumnDef
from .windows import NamedWindows, OrderTerm, Window

COUNT_ROWS = (("count", Aggregate(CountRows, "*")),)


def plan_rows(query: Resolved) -> Project:
    """The plan that answers with a query's rows."""
    built = _Plan(query)
    kept = set(columns_in(*(item for _, item in query.selected)))
    built.sort(query.order, kept, query.cells)
    return Project(built.top, query.selected, query.cells)


def plan_count(query: Resolved) -> PlanNode:
    """The plan that answers with one row, {"count": n}."""
    return HashAggregate(_Plan(query.counted()).top, (), COUNT_ROWS, {})


def with_subqueries(
    conditions: tuple[Condition, ...], numbers: Iterator[int]
) -> tuple[Condition, ...]:
    """The conditions, with the node that runs it in place of each query in them."""

    def planned(tested: Expression, op: str, value: object) -> Comparison:
        if isinstance(value, InnerQuery):
            plan = plan_rows(value.query)
            value = Subquery(plan, next(numbers), value.column, value.op)
        return tested, op, value

    return map_conditions(conditions, planned)


class _Plan:
    """The nodes so far, with the last one on top."""

    def __init__(self, query: Resolved) -> None:
        needed, stages = query.stages()
        self.top: PlanNode = _read(query.source, needed, query.joined)
        self._in_order: tuple[OrderTerm, ...] = ()  # what the rows are sorted by now
        self._numbers = itertools.count(1)
        for stage in stages:
            self._add(stage)

    def _add(self, stage: Stage) -> None:
        op, before, after = stage
        match op:
            case Joined():
                self._join(op, before)
            case Filtered(columns, conditions):
                planned = with_subqueries(conditions, self._numbers)
                self.top = Filter(self.top, columns, planned)
            case Grouped(columns, keys, totals):
                self.top = HashAggregate(self.top, keys, totals, columns)
                self._in_order = ()
            case Windowed(columns, windows):
                self._work_out(windows, before | after, columns)
            case FirstPer(columns, n, per, order):
                self.sort(order, before, columns)
                self.top = LimitPer(self.top, n, per, columns)
            case Page(columns, limit, offset, order):
                self.sort(order, after, columns)
                if offset:
                    self.top = Offset(self.top, offset)
                if limit is not None:
                    self.top = Limit(self.top, limit)

    def _join(self, op: Joined, needed: set[str]) -> None:
        inner = _read(op.source, needed, True)
        inner.reopened = True
        outer_names = tuple(cell for cell in op.columns if cell in needed)
        self.top = NestedLoopJoin(
            self.top,
            inner,
            op.outer,
            op.inner,
            op.kind,
            op.columns,
            outer_names,
            inner.names,
        )
        self._in_order = ()

    def _work_out(
        self, windows: NamedWindows, kept: set[str], columns: dict[str, ColumnDef]
    ) -> None:
        for terms, together in _by_order(windows):
            self.sort(terms, kept, columns)
            self.top = WindowAgg(self.top, together, columns)
            columns = columns | {cell: w.answer(columns) for cell, w in together}

    def sort(
        self,
        wanted: tuple[OrderTerm, ...],
        kept: set[str],
        columns: dict[str, ColumnDef],
    ) -> None:
        """Put the rows in this order, with the cells that later nodes read. They
        need no Sort when they already come that way."""
        if self._in_order[: len(wanted)] == wanted:
            return
        kept = kept | set(columns_in(*(item for item, _, _ in wanted)))
        keep = tuple(cell for cell in columns if cell in kept)
        self.top = Sort(self.top, wanted, keep, columns)
        self._in_order = wanted


def _read(source: Source, needed: set[str], qualified: bool) -> SourceNode:
    """The node that reads these cells of a source, named table.column if qualified."""
    prefix = f"{source.name}." if qualified else ""
    columns = tuple(col for col in source.columns if prefix + col in needed)
    match source:
        case TableSource():
            return executor.Scan(
                source.path, source.name, source.columns, columns, qualified=qualified
            )
        case QuerySource():
            cells = {prefix + col: col for col in columns}
            return QueryRows(plan_rows(source.query), source.name, cells)
    raise TypeError(f"Can't read {source!r}")


def _by_order(
    windows: NamedWindows,
) -> Iterator[tuple[tuple[OrderTerm, ...], NamedWindows]]:
    """The windows that one WindowAgg can answer together, after the order it needs
    its rows in: by per, so that each group is in one piece, and then their own."""
    alike: dict[tuple[object, ...], list[tuple[str, Window]]] = {}
    for name, window in windows:
        alike.setdefault((window.groups, window.order), []).append((name, window))
    for together in alike.values():
        window = together[0][1]
        groups = tuple((item, "asc", "last") for item in window.groups)
        yield (*groups, *window.order), tuple(together)
