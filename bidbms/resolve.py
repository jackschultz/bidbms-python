"""What a query's steps read and give, in the order they are written: the cells
behind each name, and what is done to the rows. planner.py makes nodes of that, and
printer.py makes SQL."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NamedTuple, override

from .aggregates import NamedAggregates
from .conditions import (
    Condition,
    QueryValue,
    check_conditions,
    comparable,
    condition_columns,
    operands,
    rewrite_conditions,
)
from .functions import (
    Call,
    Col,
    Expression,
    Named,
    columns_in,
    expression_def,
    is_arithmetic,
    rewritten,
    spelled_out,
)
from .keys import RowKeys, SourceKeys
from .steps import (
    AddTotals,
    GroupBy,
    JoinTable,
    OrderBy,
    Select,
    SkipRows,
    Step,
    TakeRows,
    Where,
    names_given,
)
from .types import ColumnDef, ColumnType, unknown_column
from .windows import NamedWindows, OrderTerm, Window, windows_in

ALL: Named = (("*", "*"),)
EVERY_COLUMN = 'select("*")'
# Each key is columns that no two rows share. An empty one means one row at most.
ColumnKeys = tuple[tuple[str, ...], ...]


class Source:
    """What a query reads from: a table's file, or the rows of another query."""

    name: str
    columns: dict[str, ColumnDef]
    keys: ColumnKeys

    @property
    def can_repeat(self) -> frozenset[str]:
        """The columns of a key that can be NULL in more than one row."""
        return frozenset()


@dataclass(frozen=True)
class TableSource(Source):
    name: str
    columns: dict[str, ColumnDef]
    keys: ColumnKeys
    path: Path

    @property
    @override
    def can_repeat(self) -> frozenset[str]:
        named = (col for key in self.keys for col in key)
        return frozenset(col for col in named if self.columns[col].nullable)


class QuerySource(Source):
    """A named query, whose columns are those it answers with."""

    def __init__(self, name: str, query: Resolved) -> None:
        self.name = name
        self.query = query
        self.columns = query.columns
        self.keys = query.keys


@dataclass(frozen=True)
class InnerQuery:
    """A query that a condition compares with, and what it is compared to."""

    query: Resolved
    column: str
    op: str


@dataclass(frozen=True)
class Op:
    """One thing done to every row, and the cells of the rows it is given."""

    columns: dict[str, ColumnDef]

    def reads(self) -> set[str]:
        raise NotImplementedError

    def needs(self, wanted: set[str]) -> set[str]:
        """The cells it has to be given, for these to be in the rows it gives."""
        return wanted | self.reads()

    def only(self, _wanted: set[str]) -> Op | None:
        """It without the work that gives cells nobody wants, or None if that is all."""
        return self


@dataclass(frozen=True)
class Joined(Op):
    kind: str  # inner, left or full
    source: Source
    outer: Expression  # what is compared with the source's column, inner
    inner: str
    on: tuple[Expression, Expression]  # the same two, in the order they were written

    def reads(self) -> set[str]:
        return {*columns_in(self.outer), self.inner}


@dataclass(frozen=True)
class Filtered(Op):
    conditions: tuple[Condition, ...]

    def reads(self) -> set[str]:
        return set(condition_columns(self.conditions))


@dataclass(frozen=True)
class Grouped(Op):
    keys: Named
    totals: NamedAggregates

    def reads(self) -> set[str]:
        totals = (total.reads for _, total in self.totals if total.reads != "*")
        return set(columns_in(*(key for _, key in self.keys), *totals))

    @override
    def needs(self, wanted: set[str]) -> set[str]:
        return self.reads()


@dataclass(frozen=True)
class Windowed(Op):
    windows: NamedWindows

    def reads(self) -> set[str]:
        return set(columns_in(*(window for _, window in self.windows)))

    @property
    def cells(self) -> set[str]:
        return {cell for cell, _ in self.windows}

    @override
    def needs(self, wanted: set[str]) -> set[str]:
        return (wanted - self.cells) | self.reads()

    @override
    def only(self, wanted: set[str]) -> Op | None:
        read = tuple((cell, window) for cell, window in self.windows if cell in wanted)
        return replace(self, windows=read) if read else None


@dataclass(frozen=True)
class FirstPer(Op):
    """The first n rows of each group of them, in this order."""

    n: int
    per: tuple[Expression, ...]
    order: tuple[OrderTerm, ...]

    def reads(self) -> set[str]:
        return set(columns_in(*self.per, *(item for item, _, _ in self.order)))


@dataclass(frozen=True)
class Page(Op):
    """Some of the rows in this order: skip offset of them, and take limit."""

    limit: int | None
    offset: int | None
    order: tuple[OrderTerm, ...]

    def reads(self) -> set[str]:
        return set(columns_in(*(item for item, _, _ in self.order)))


class Stage(NamedTuple):
    op: Op
    before: set[str]  # the cells it is given that it or a later one reads
    after: set[str]  # the cells it gives that a later one reads


@dataclass(frozen=True)
class Resolved:
    """A query as what is done to its rows, each thing in terms of their cells."""

    source: Source
    joined: bool  # whether a table's cells are named table.column
    ops: tuple[Op, ...]
    cells: dict[str, ColumnDef]  # of the rows the last op gives
    selected: Named
    order: tuple[OrderTerm, ...]
    keys: ColumnKeys  # of the rows it answers with
    chosen: bool  # whether a step said which columns to answer with
    as_they_are: bool  # whether they are every column of its tables

    @property
    def columns(self) -> dict[str, ColumnDef]:
        """The columns it answers with."""
        return {name: expression_def(item, self.cells) for name, item in self.selected}

    def counted(self) -> Resolved:
        """The same rows when only how many there are matters."""
        return replace(self, selected=(), order=())

    def stages(self) -> tuple[set[str], list[Stage]]:
        """The cells its source has to give, and its ops with those each one needs."""
        sorts = (item for item, _, _ in self.order)
        wanted = set(columns_in(*(item for _, item in self.selected), *sorts))
        found: list[Stage] = []
        for op in filter(None, (each.only(wanted) for each in reversed(self.ops))):
            before = op.needs(wanted)
            found.append(Stage(op, before, wanted))
            wanted = before
        return wanted, found[::-1]


def resolve(
    steps: Sequence[Step],
    source: Source,
    find: Callable[[Any], Source],
    inner: Callable[[Any], Resolved],
) -> Resolved:
    """The query these steps make. find() looks up a table or a named query, and
    inner() resolves a query inside a condition."""
    joined = any(isinstance(step, JoinTable) for step in steps)
    rows = _Rows(source, joined, inner)
    for place, step in enumerate(steps):
        rows.later = {
            name: later.method
            for later in reversed(steps[place + 1 :])
            for name in names_given(later)
        }
        rows.do(step, find)
    return rows.result()


class _Rows:
    """The rows as the steps so far leave them, and what the next step can read."""

    def __init__(
        self, source: Source, joined: bool, inner: Callable[[Any], Resolved]
    ) -> None:
        self._source = source
        self._joined = joined
        self._inner = inner
        self.later: dict[str, str] = {}  # each name a later step gives, and which
        self._ops: list[Op] = []
        self._tables = [source.name]
        # a table's column is table.column here, and a name the query gave is bare
        self._names: dict[str, Expression] = {}
        self._cells: dict[str, ColumnDef] = {}
        self._add_names(source, source.columns)
        self._keys = RowKeys(self._source_keys(source))
        self._unselected: dict[str, Expression] = {}
        self._grouped_away: set[str] = set()
        self._chosen = False  # whether a step has said which columns to answer with
        self._as_they_are = True  # whether these are still the tables' own columns
        self._grouping: Named | None = None  # group_by() with no totals yet
        self._order: tuple[OrderTerm, ...] = ()
        self._order_used = False  # by a limit, so order_by() starts a new one
        self._beside_page = False  # whether the last step was a limit or an offset
        self._windows: dict[Window, str] = {}  # the cells that hold for these rows
        self._window_selected = ""

    def do(self, step: Step, find: Callable[[Any], Source]) -> None:
        if not isinstance(step, (Where, AddTotals)):
            self._close_grouping()
        self._beside_page &= isinstance(step, (TakeRows, SkipRows))
        match step:
            case JoinTable(method, table, on):
                self._join(method, find(table), on)
            case Where(condition):
                self._where(condition)
            case GroupBy(keys):
                self._group_by(keys)
            case AddTotals(totals):
                self._aggregate(totals)
            case Select(items):
                self._select(items)
            case OrderBy(term):
                self._order_by(term)
            case TakeRows(n, None, method):
                self._limit(n, method)
            case TakeRows(n, per):
                self._limit_per(n, per or ())
            case SkipRows(n):
                self._offset(n)

    def result(self) -> Resolved:
        self._close_grouping()
        selected = tuple((_bare(name), item) for name, item in self._names.items())
        names = {item: name for name, item in selected}
        whole = (key for key in self._keys.whole if names.keys() >= set(key))
        return Resolved(
            self._source,
            self._joined,
            tuple(self._ops),
            self._cells,
            selected,
            self._order,
            tuple(tuple(names[item] for item in key) for key in whole),
            self._chosen,
            self._as_they_are,
        )

    # names

    def _add_names(self, source: Source, columns: dict[str, ColumnDef]) -> None:
        for col, col_def in columns.items():
            cell = self._cell(source, col)
            self._names[f"{source.name}.{col}"] = cell
            self._cells[cell] = col_def

    def _cell(self, source: Source, col: str) -> str:
        return f"{source.name}.{col}" if self._joined else col

    def _source_keys(self, source: Source) -> SourceKeys:
        def cells(columns: Iterable[str]) -> tuple[str, ...]:
            return tuple(self._cell(source, col) for col in columns)

        return SourceKeys.of(
            set(cells(source.columns)),
            tuple(cells(key) for key in source.keys),
            set(cells(source.can_repeat)),
        )

    def _readable(self, method: str) -> dict[str, Expression]:
        """What a step can read, by each name it can be written as."""
        found = dict(self._names)
        # sorting or filtering by a column needs no place for it in the answer
        if method not in ("select", "group_by", "aggregate") and not (
            method == "where" and self._window_selected
        ):
            found = self._unselected | found
        if self._grouping is not None:
            found |= {name: key for name, key in self._grouping if "." not in name}
        # in a join, only a select() makes sure that no two have one name
        clear = found if len(self._tables) == 1 else self._names if self._chosen else {}
        return {_bare(name): found[name] for name in clear} | found

    def _full_name(self, name: str) -> str:
        full = (each for each in self._names if _bare(each) == name)
        return name if name in self._names else next(full, name)

    def _read(self, item: Expression, method: str) -> Expression:
        """What a step wrote, in terms of the cells of the rows."""
        readable = self._readable(method)
        for name in columns_in(item):
            if name not in readable:
                raise self._cannot_read(name, method, readable)
        found = rewritten(item, {Col(name): each for name, each in readable.items()})
        expression_def(found, self._cells)
        return found

    def _read_named(self, items: Named, method: str) -> Named:
        """The same for each of these. A table's column goes by its table.column."""
        return tuple(
            (self._full_name(name) if name == item else name, self._read(item, method))
            for name, item in items
        )

    def _cannot_read(
        self, name: str, method: str, readable: Collection[str]
    ) -> ValueError:
        for given in (name, name.partition(".")[0]):
            if given in self.later:
                return ValueError(
                    f"{method}() can't read {name!r} yet: a later "
                    f"{self.later[given]}() gives it. Steps take effect in the order "
                    f"they are written, so write {method}() after it"
                )
        full = {name, *(f"{table}.{name}" for table in self._tables)}
        if full & self._unselected.keys():
            if method == "where":
                return ValueError(
                    f"where() can't read {name!r}: the select() before it left it out "
                    f"and has worked out {self._window_selected}. To filter the rows "
                    f"that reads, write where() before select(). To filter what it "
                    f"gave, add {name!r} to select()"
                )
            return ValueError(
                f"{method}() can't read {name!r}: the select() before it left it out"
            )
        if full & self._grouped_away:
            more = (
                ". To filter the rows before they are grouped, write where() before "
                "group_by() or aggregate()"
            )
            return ValueError(
                f"Column {name!r} must appear in group_by() or be used in aggregate()"
                f"{more if method == 'where' else ''}"
            )
        if len(self._tables) > 1 and "." not in name:
            return ValueError(
                f"Unknown column: {name}; in a join, name each column as table.column"
            )
        # a bare name and its table.column are one column, so list it once
        shown = [n for n in readable if self._joined or "." not in n]
        return unknown_column(name, shown)

    def _with_cells(self, items: Named) -> Named:
        """The same, with a cell in place of each window function: the one that its
        answer goes in, by the name it is given here when no other cell has it."""
        cells: dict[Window, str] = {}
        taken = {*self._cells, *dict(items)}
        for name, item in items:
            if isinstance(item, Window) and name and name not in self._cells:
                cells.setdefault(item, name)
        for window in windows_in(*(item for _, item in items)):
            if window not in self._windows and window not in cells:
                cells[window] = unused(_label(window), taken)
                taken.add(cells[window])
        added = {w: cell for w, cell in cells.items() if w not in self._windows}
        for window in added:
            window.require_no_ties(self._tables[0], self._keys.whole)
        if added:
            self._add_windows(tuple((cell, window) for window, cell in added.items()))
        self._windows |= added
        return tuple((name, rewritten(item, self._windows)) for name, item in items)

    def _add_windows(self, windows: NamedWindows) -> None:
        last = self._ops[-1] if self._ops else None
        reads = set(columns_in(*(window for _, window in windows)))
        if isinstance(last, Windowed) and not reads & last.cells:
            self._ops[-1] = replace(last, windows=(*last.windows, *windows))
        else:
            self._ops.append(Windowed(self._cells, windows))
        answers = {cell: window.answer(self._cells) for cell, window in windows}
        self._cells = self._cells | answers

    # steps

    def _where(self, condition: Condition) -> None:
        readable = self._readable("where")
        for name in condition_columns((condition,)):
            if name not in readable:
                raise self._cannot_read(name, "where", readable)
        columns = {n: expression_def(i, self._cells) for n, i in readable.items()}
        checked = check_conditions((condition,), columns, self._inner_query)
        cells = {Col(name): item for name, item in readable.items()}
        conditions = rewrite_conditions(checked, cells)
        self._with_cells(tuple(("", each) for each in operands(conditions)))
        conditions = rewrite_conditions(conditions, self._windows)
        last = self._ops[-1] if self._ops else None
        if isinstance(last, Filtered):
            both = (*last.conditions, *conditions)
            self._ops[-1] = replace(last, conditions=both)
        else:
            self._ops.append(Filtered(self._cells, conditions))
        self._cells = _without_nulls(self._cells, conditions)
        self._windows = {}
        self._keys.filter(conditions)

    def _inner_query(
        self, column: str, op: str, col_type: ColumnType, query: QueryValue
    ) -> InnerQuery:
        inner = self._inner(query)
        if not inner.chosen or len(inner.selected) != 1:
            raise ValueError(
                'A query inside a condition selects one column, as in .select("id")'
            )
        [(name, found)] = inner.columns.items()
        if not comparable(col_type.name, found.col_type.name):
            raise TypeError(
                f"{column} is {col_type.name} and the query's {name} is "
                f"{found.col_type.name}"
            )
        if op == "not in" and found.nullable:
            raise ValueError(
                f"{column} 'not in' a query whose {name} can be NULL: one NULL and no "
                f"row would match. Add .where({name!r}, 'is not', None) to that query"
            )
        return InnerQuery(inner, column, op)

    def _join(self, method: str, source: Source, on: tuple[str, str]) -> None:
        if source.name in self._tables:
            raise ValueError(f"Table is already in the query: {source.name}")
        kind = method.partition("_")[0] if "_" in method else "inner"
        mine = [name for name in on if name.partition(".")[0] == source.name]
        other = [name for name in on if name not in mine]
        owner = other[0].partition(".")[0] if other else ""
        if len(mine) != 1 or ("." in other[0] and owner not in self._tables):
            raise ValueError(
                f"on must compare a column of {source.name} with a column of a table "
                f"already in the query, each named table.column: {on[0]} = {on[1]}"
            )
        [inner], outer = mine, self._read(other[0], method)
        col = inner.partition(".")[2]
        if col not in source.columns:
            raise unknown_column(inner, (f"{source.name}.{c}" for c in source.columns))
        outer_type = expression_def(outer, self._cells).col_type.name
        inner_type = source.columns[col].col_type.name
        if not comparable(outer_type, inner_type):
            raise TypeError(
                f"Join columns differ in type: {other[0]} is {outer_type} "
                f"and {inner} is {inner_type}"
            )
        written = tuple(outer if name == other[0] else inner for name in on)
        self._ops.append(
            Joined(self._cells, kind, source, outer, inner, (written[0], written[1]))
        )
        self._cells = _nullable(self._cells) if kind == "full" else dict(self._cells)
        added = source.columns if kind == "inner" else _nullable(source.columns)
        self._tables.append(source.name)
        self._add_names(source, added)
        self._keys.join(kind, self._source_keys(source), (outer, inner))
        self._windows = {}
        self._chosen = False

    def _group_by(self, keys: Named) -> None:
        self._refuse_lost_order("group_by")
        self._grouping = self._read_named(keys, "group_by")

    def _aggregate(self, totals: NamedAggregates) -> None:
        self._refuse_lost_order("aggregate")
        self._group(
            self._grouping or (),
            tuple(
                (
                    name,
                    total
                    if total.reads == "*"
                    else replace(total, reads=self._read(total.reads, "aggregate")),
                )
                for name, total in totals
            ),
        )

    def _refuse_lost_order(self, method: str) -> None:
        if self._order and not self._order_used:
            raise ValueError(
                f"order_by() before {method}() would be lost, since groups come in no "
                f"order. Write it after aggregate()"
            )

    def _close_grouping(self) -> None:
        if self._grouping is not None:
            self._group(self._grouping, ())

    def _group(self, keys: Named, totals: NamedAggregates) -> None:
        self._require_one_of_each("group_by()", [name for name, _ in keys])
        named = tuple((_bare(name), key) for name, key in keys)
        for name, _ in totals:
            if name in dict(named):
                raise ValueError(
                    f"Aggregate name {name!r} collides with group_by() column"
                )
        cells = {name: expression_def(key, self._cells) for name, key in named}
        for name, total in totals:
            cells[name] = total.output_column(self._cells)
        self._ops.append(Grouped(self._cells, named, totals))
        self._keys = self._keys.grouped(named)
        self._cells = cells
        self._grouped_away |= {*self._names, *self._unselected}
        self._names = {name: _bare(name) for name, _ in keys}
        self._names |= {name: name for name, _ in totals}
        self._unselected, self._windows, self._window_selected = {}, {}, ""
        self._order, self._order_used = (), False
        self._grouping, self._chosen, self._as_they_are = None, True, False

    def _select(self, items: Named) -> None:
        if items == ALL:
            self._require_one_of_each(EVERY_COLUMN, self._names)
            self._chosen = True
            return
        # a column comes before a name that the same select() gives
        readable = self._readable("select")
        whole = spelled_out(items, readable)
        read = self._read_named(whole, "select")
        self._require_one_of_each("select()", [name for name, _ in read])
        for window in windows_in(*(item for _, item in whole)):
            self._window_selected = repr(window)
        self._unselected |= self._names
        self._names = dict(self._with_cells(read))
        self._chosen, self._as_they_are = True, False

    def _require_one_of_each(self, method: str, names: Collection[str]) -> None:
        """Refuse two columns with one name, since a row could hold only one."""
        seen: dict[str, str] = {}
        for name in names:
            bare = _bare(name)
            if bare not in seen:
                seen[bare] = name
                continue
            other = seen[bare]
            if other == name or len(self._tables) == 1:
                raise ValueError(f"Duplicate column in {method}: {bare}")
            full = name if "." in name else other
            fix = f"Give one another name, as in {_renamed(full)}"
            if method == EVERY_COLUMN:
                fix = f"Write select({', '.join(_told_apart(names))})"
            raise ValueError(
                f"{method} has two columns named {bare!r}, {other} and {name}. {fix}"
            )

    def _order_by(self, term: OrderTerm) -> None:
        item, direction, nulls = term
        [(_, item)] = self._with_cells((("", self._read(item, "order_by")),))
        before = () if self._order_used else self._order
        self._order = (*before, (item, direction, nulls))
        self._order_used = False

    def _require_order(self, method: str) -> None:
        """Refuse to take some of the rows when which ones would be chance."""
        if self._order or self._keys.one_row:
            return
        shown = (
            f'"{part}"' if isinstance(part, str) else repr(part)
            for part in (self._keys.any or ((),))[0]
        )
        order = "".join(f".order_by({part})" for part in shown) or ".order_by(...)"
        raise ValueError(
            f"{method}() on {self._tables[0]} with no order_by() before it: which rows "
            f"come back would be chance. Add {order}"
        )

    def _limit(self, n: int, method: str) -> None:
        if n:
            self._require_order(method)
        page = self._page(lambda open_page: open_page.limit is None)
        self._ops[-1] = replace(page, limit=n)
        self._keys.limit(n)

    def _offset(self, n: int) -> None:
        if n:
            self._require_order("offset")
        page = self._page(lambda open_page: open_page.offset is None)
        self._ops[-1] = replace(page, offset=n)

    def _page(self, has_room: Callable[[Page], bool]) -> Page:
        """The page to add a limit or an offset to. Two that are written side by side
        make one page, which skips its rows first whichever of them comes first."""
        page = self._ops[-1] if self._beside_page else None
        if not isinstance(page, Page) or not has_room(page):
            page = Page(self._cells, None, None, self._order)
            self._ops.append(page)
        self._order_used = self._beside_page = True
        self._windows = {}
        return page

    def _limit_per(self, n: int, per: tuple[Expression, ...]) -> None:
        self._require_order("limit")
        read = tuple(self._read(item, "limit") for item in per)
        self._ops.append(FirstPer(self._cells, n, read, self._order))
        self._keys.limit(n, read)
        self._order_used, self._beside_page = True, False
        self._windows = {}


def _bare(name: str) -> str:
    """A name without its table, as the rows of an answer have it."""
    return name.rpartition(".")[2]


def _renamed(name: str) -> str:
    """A column of a join with its table in its name, as select() takes it."""
    return f'{name.replace(".", "_")}=col("{name}")'


def _told_apart(names: Iterable[str]) -> list[str]:
    """What select() takes for all of these, with another name for each repeat."""
    seen: set[str] = set()
    plain, renamed = [], []
    for name in names:
        if _bare(name) in seen:
            renamed.append(_renamed(name))
        else:
            plain.append(f'"{name}"')
        seen.add(_bare(name))
    return plain + renamed


def unused(name: str, taken: Collection[str]) -> str:
    while name in taken:
        name += "_"
    return name


def _label(item: Expression) -> str:
    """A name for something a query gave none."""
    if isinstance(item, Window):
        name = item.function.sql({})
    elif is_arithmetic(item):
        name = "answer"
    else:
        name = item.name if isinstance(item, Call) else str(item)
    return name.partition("(")[0].replace(".", "_").lower()


def _nullable(columns: dict[str, ColumnDef]) -> dict[str, ColumnDef]:
    """The columns once an outer join can fill them with NULL."""
    return {name: replace(col, nullable=True) for name, col in columns.items()}


def _without_nulls(
    columns: dict[str, ColumnDef], conditions: tuple[Condition, ...]
) -> dict[str, ColumnDef]:
    """The columns once filtered: one that `is not` None can't hold a NULL, and
    neither can one whose function isn't."""
    alone = (each for each in conditions if isinstance(each, tuple))
    tested = (each for each, op, _ in alone if op == "is not")
    kept = set(columns_in(*tested))
    return {
        name: replace(col_def, nullable=False) if name in kept else col_def
        for name, col_def in columns.items()
    }
