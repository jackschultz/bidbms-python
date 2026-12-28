"""A CSV-backed database engine with strict types, keys, sequences, and a planner."""

from __future__ import annotations

import itertools
import keyword
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, overload

from .aggregates import Aggregate, Total
from .conditions import (
    AllOf,
    AnyOf,
    QueryValue,
    check_readable,
    one_condition,
    operands,
)
from .executor import (
    execute_plan,
    format_plan,
    row_test,
    subqueries_in,
    wrap_analyze,
)
from .functions import (
    Call,
    Col,
    Computed,
    Expression,
    Named,
    expression_def,
    reader,
)
from .hints import COLUMN_TYPES, CREATE_TABLE, Explained, written
from .planner import plan_count, plan_rows, with_subqueries
from .printer import count_sql, rows_sql
from .resolve import (
    Filtered,
    QuerySource,
    Resolved,
    Source,
    TableSource,
    resolve,
)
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
)
from .types import (
    TYPES,
    CellValue,
    ColumnDef,
    ColumnType,
    IntegrityError,
    Row,
    append_csv_rows,
    encode_csv_cell,
    open_csv_rows,
    parse_csv_cell,
    read_csv_import,
    resolve_type,
    unknown_column,
    validate_value,
    write_csv_row,
)
from .windows import columns_of, order_term, refuse_windows

# Lowercase letters, digits and underscores, starting with a letter.
NAME = re.compile(r"[a-z][a-z0-9_]*")
STRUCTURE = "_structure"
STRUCTURE_COLUMNS: dict[str, ColumnDef] = {
    "table": ColumnDef(TYPES["text"]),
    "column": ColumnDef(TYPES["text"]),
    "type": ColumnDef(TYPES["text"]),
    "nullable": ColumnDef(TYPES["bool"]),
    "default": ColumnDef(TYPES["text"], nullable=True),
}
# A default is null, nextval(<sequence>), 'quoted text', or the type's CSV value.
NEXTVAL = re.compile(r"nextval\(([a-z][a-z0-9_]*)\)")
# One row per column of each key: primary, then unique, then foreign.
KEYS = "_keys"
KEYS_COLUMNS: dict[str, ColumnDef] = {
    "table": ColumnDef(TYPES["text"]),
    "constraint": ColumnDef(TYPES["int"]),
    "kind": ColumnDef(TYPES["text"]),
    "position": ColumnDef(TYPES["int"]),
    "column": ColumnDef(TYPES["text"]),
    "ref_table": ColumnDef(TYPES["text"], nullable=True),
    "ref_column": ColumnDef(TYPES["text"], nullable=True),
}
SEQUENCES = "_sequences"
SEQUENCE_COLUMNS: dict[str, ColumnDef] = {
    "name": ColumnDef(TYPES["text"]),
    "last_value": ColumnDef(TYPES["int"]),
    "is_called": ColumnDef(TYPES["bool"]),
}


class _NoDefault:
    def __repr__(self) -> str:
        return "<NO_DEFAULT>"


_NO_DEFAULT = _NoDefault()
ALL: Named = (("*", "*"),)  # select("*")


@dataclass(frozen=True)
class Column:
    """Public column declaration for BIDBMS.create_table()."""

    type: str
    nullable: bool = False
    default: Any = _NO_DEFAULT


Column.__init__ = written(  # type: ignore[method-assign]
    'Column("text", nullable=True, default=None) for one that an insert can leave out, '
    'or Column("int", default=db.create_sequence("loan_ids")) to have it number itself'
)(Column.__init__)


@dataclass(frozen=True)
class _ForeignKey:
    """A column whose value, unless NULL, is the primary key of a row in
    ref_table."""

    column: str
    ref_table: str
    ref_column: str


@dataclass(frozen=True)
class _TableSchema:
    columns: dict[str, ColumnDef]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()
    foreign_keys: tuple[_ForeignKey, ...] = ()

    def fresh_keys(self) -> list[_SeenKeys]:
        """Every key a row must not repeat, with no rows seen yet."""
        return [
            _SeenKeys("primary key", self.primary_key),
            *(_SeenKeys("unique key", cols) for cols in self.unique),
        ]


SYSTEM_TABLES: dict[str, _TableSchema] = {
    STRUCTURE: _TableSchema(
        columns=STRUCTURE_COLUMNS,
        primary_key=("table", "column"),
    ),
    KEYS: _TableSchema(
        columns=KEYS_COLUMNS,
        primary_key=("table", "constraint", "position"),
        unique=(("table", "constraint", "column"),),
    ),
    SEQUENCES: _TableSchema(
        columns=SEQUENCE_COLUMNS,
        primary_key=("name",),
    ),
}


def _validate_name(kind: str, name: str) -> None:
    if not isinstance(name, str) or not NAME.fullmatch(name) or keyword.iskeyword(name):
        raise ValueError(f"Bad {kind} name: {name}")


def _normalize_key(
    kind: str, cols: str | tuple[str, ...], columns: dict[str, ColumnDef]
) -> tuple[str, ...]:
    key: tuple[str, ...]
    if isinstance(cols, str):
        key = (cols,)
    elif isinstance(cols, tuple):
        if not cols:
            raise ValueError(f"{kind} requires at least one column")
        for col in cols:
            if not isinstance(col, str):
                raise TypeError(f"{kind} column names must be str")
        key = cols
    else:
        raise TypeError(f"{kind} must be a column name or tuple of column names")
    seen: set[str] = set()
    for col in key:
        if col not in columns:
            raise ValueError(f"Unknown column in {kind}: {col}")
        if col in seen:
            raise ValueError(f"Duplicate column in {kind}: {col}")
        if kind == "primary_key" and columns[col].nullable:
            raise ValueError(f"Primary key column cannot be nullable: {col}")
        seen.add(col)
    return key


def _normalize_unique(
    unique: list[str | tuple[str, ...]] | None,
    columns: dict[str, ColumnDef],
) -> tuple[tuple[str, ...], ...]:
    if unique is None:
        return ()
    if not isinstance(unique, list):
        raise TypeError(
            "unique must be a list of column names or composite tuples, "
            "e.g. unique=['email'] or unique=[('title', 'author', 'copy')]"
        )
    return tuple(_normalize_key("unique", item, columns) for item in unique)


def _resolve_foreign_keys(
    foreign_keys: dict[str, tuple[str, str]] | None,
    columns: dict[str, ColumnDef],
    schemas: dict[str, _TableSchema],
) -> tuple[_ForeignKey, ...]:
    """Check that each one points at the primary key of a table that exists,
    and that the two columns share a type."""
    if foreign_keys is None:
        return ()
    if not isinstance(foreign_keys, dict):
        raise TypeError(
            "foreign_keys must map a column to the (table, column) it "
            "points at, e.g. foreign_keys={'book_id': ('books', 'id')}"
        )
    resolved: list[_ForeignKey] = []
    for col, target in foreign_keys.items():
        if col not in columns:
            raise ValueError(f"Unknown column in foreign_keys: {col}")
        if not (
            isinstance(target, tuple)
            and len(target) == 2
            and all(isinstance(part, str) for part in target)
        ):
            raise TypeError(
                f"foreign_keys[{col!r}] must be a (table, column) tuple, "
                "e.g. ('books', 'id')"
            )
        ref_table, ref_column = target
        if ref_table not in schemas or ref_table in SYSTEM_TABLES:
            raise ValueError(f"Unknown table in foreign_keys: {ref_table}")
        referenced = schemas[ref_table]
        if referenced.primary_key != (ref_column,):
            raise ValueError(
                f"A foreign key must point at a primary key: "
                f"{ref_column} is not the primary key of {ref_table}"
            )
        mine = columns[col].col_type.name
        theirs = referenced.columns[ref_column].col_type.name
        if mine != theirs:
            raise ValueError(
                f"Foreign key types differ: {col} is {mine} and "
                f"{ref_table}.{ref_column} is {theirs}"
            )
        resolved.append(_ForeignKey(col, ref_table, ref_column))
    return tuple(resolved)


def _resolve_columns(
    columns: dict[str, str | Column],
) -> dict[str, ColumnDef]:
    resolved: dict[str, ColumnDef] = {}
    for col, spec in columns.items():
        _validate_name("column", col)
        if isinstance(spec, Column):
            if type(spec.nullable) is not bool:
                raise TypeError(
                    f"nullable for {col} must be bool (True or False)"
                )
            col_type = resolve_type(spec.type, col=col)
            nullable = spec.nullable
            default = spec.default
        else:
            col_type = resolve_type(spec, col=col)
            nullable = False
            default = _NO_DEFAULT

        if default is _NO_DEFAULT:
            resolved[col] = ColumnDef(col_type=col_type, nullable=nullable)
        elif isinstance(default, Sequence):
            if col_type.name != "int":
                raise TypeError(
                    f"A sequence default needs an int column: {col}"
                )
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                sequence_default=default._name,
            )
        elif default is None:
            if not nullable:
                raise ValueError(
                    f"Non-nullable column cannot default to NULL: {col}"
                )
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=True,
                has_static_default=True,
                static_default=None,
            )
        else:
            resolved[col] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                has_static_default=True,
                static_default=validate_value(col, col_type, default),
            )
    return resolved


def _format_default(col_def: ColumnDef) -> str | None:
    if col_def.sequence_default is not None:
        return f"nextval({col_def.sequence_default})"
    if col_def.has_static_default:
        val = col_def.static_default
        if val is None:
            return "null"
        if col_def.col_type.name == "text":
            assert isinstance(val, str)
            return "'" + val.replace("'", "''") + "'"
        return col_def.col_type.to_csv(val)
    return None


def _parse_default(
    raw: str | None, col_type: ColumnType, nullable: bool
) -> tuple[str | None, bool, CellValue | None]:
    if raw is None:
        return None, False, None
    if raw == "null":
        if not nullable:
            raise ValueError(f"Unsupported default: {raw}")
        return None, True, None
    match = NEXTVAL.fullmatch(raw)
    if match is not None:
        if col_type.name != "int":
            raise ValueError(f"Unsupported default: {raw}")
        return match.group(1), False, None
    if col_type.name == "text":
        if len(raw) >= 2 and raw.startswith("'") and raw.endswith("'"):
            inner = raw[1:-1]
            if "'" not in inner.replace("''", ""):
                return None, True, inner.replace("''", "'")
        raise ValueError(f"Unsupported default: {raw}")
    try:
        return None, True, col_type.from_csv(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unsupported default: {raw}") from exc


def _encode_row(columns: dict[str, ColumnDef], row: Row) -> list[str | None]:
    return [
        encode_csv_cell(col_def, row[col])
        for col, col_def in columns.items()
    ]


class _SeenKeys:
    """One primary key or unique rule, and its values in the rows seen so far."""

    def __init__(self, label: str, columns: tuple[str, ...]) -> None:
        self.label = label
        self.columns = columns
        self.values: set[tuple[CellValue | None, ...]] = set()

    def check(self, row: Row) -> tuple[CellValue | None, ...] | None:
        """The row's key, refused if already seen. A key with a NULL equals no
        other, so it answers None."""
        key = tuple(row[col] for col in self.columns)
        if None in key:
            return None
        if key in self.values:
            shown = ", ".join(
                f"{col}={val!r}" for col, val in zip(self.columns, key, strict=True)
            )
            raise IntegrityError(f"Duplicate {self.label}: {shown}")
        return key

    def add(self, row: Row) -> None:
        key = self.check(row)
        if key is not None:
            self.values.add(key)


@dataclass(frozen=True)
class _Changes:
    """An update: the columns it sets, and what gives a row's new cells."""

    columns: tuple[str, ...]
    of: Callable[[Row], Row]


class _SequenceFill:
    """Fills one column with its sequence's next free numbers.

    next_free is shared by every column that draws from the same sequence.
    """

    def __init__(self, col: str, sequence: str, next_free: dict[str, int]) -> None:
        self.col = col
        self.sequence = sequence
        self.next_free = next_free
        self.first = next_free[sequence]
        self.taken: set[int] = set()

    def skip(self, row: Row) -> None:
        """Never hand out the number this row already holds."""
        value = row.get(self.col)
        if isinstance(value, int) and value >= self.first:
            self.taken.add(value)

    def fill(self, row: Row) -> None:
        if self.col in row:
            return
        value = self.next_free[self.sequence]
        while value in self.taken:
            value += 1
        row[self.col] = TYPES["int"].validate(value)
        self.taken.add(value)
        self.next_free[self.sequence] = value + 1


@dataclass(frozen=True)
class Sequence:
    """A named counter in _sequences.csv. No table owns it, and it is
    never a key. A column uses one only as its default."""

    _db: BIDBMS = field(repr=False)
    _name: str

    def next(self) -> int:
        """Advance the counter and return its next value.

        It looks at no table, so after a set() back it can repeat a value."""
        last_value, is_called = self._db._read_sequence(self._name)
        value = last_value + 1 if is_called else last_value
        TYPES["int"].validate(value)
        self._db._write_sequence(self._name, value, True)
        return value

    def current(self) -> int:
        """Return the last value handed out by this sequence."""
        last_value, is_called = self._db._read_sequence(self._name)
        if not is_called:
            raise ValueError(
                f"Sequence has not been called yet: {self._name}"
            )
        return last_value

    def set(self, value: int) -> None:
        """Set the sequence's last_value (next() will return value + 1)."""
        TYPES["int"].validate(value)
        self._db._read_sequence(self._name)
        self._db._write_sequence(self._name, value, True)


@dataclass(frozen=True)
class QueryTable(Explained):
    """A query with a name, which can stand where a table goes."""

    _kind = "A named query"

    query: Query
    name: str


def _require_table(table: object) -> None:
    if isinstance(table, Query):
        raise TypeError('To use a query as a table, name it: query.as_table("name")')
    if not isinstance(table, (str, QueryTable)):
        raise TypeError(f"A table is a name or query.as_table(...), not {table!r}")


def _named_functions(method: str, functions: dict[str, Any]) -> Named:
    """What a method was given by name, as in year=fn.year("lent_at")."""
    for name, item in functions.items():
        _validate_name(method, name)
        if isinstance(item, str):
            raise TypeError(
                f"{method}({name}=...) takes col({item!r}) for that column, or a "
                f"function of one, such as fn.year({item!r})"
            )
        if not isinstance(item, Col):
            check_readable(f"{method}({name}=...)", item)
    return tuple(
        (name, item.name if isinstance(item, Col) else item)
        for name, item in functions.items()
    )


def _plain_columns(method: str, columns: tuple[Any, ...]) -> Named:
    for col in columns:
        if isinstance(col, Computed) and not isinstance(col, Col):
            name = col.name if isinstance(col, Call) and col.name.isalpha() else "name"
            raise TypeError(
                f"{method}() takes a function by name, as in {name}={col!r}"
            )
        check_readable(f"{method}()", col)
    return tuple((col, col) for col in columns)


def _require_different(method: str, named: Named) -> None:
    seen: set[str] = set()
    for name, _ in named:
        if name in seen:
            raise ValueError(f"Duplicate column in {method}(): {name}")
        seen.add(name)


def _validate_bound(method: str, value: Any) -> None:
    if type(value) is not int:
        raise TypeError(f"{method}() requires a non-negative int")
    if value < 0:
        raise ValueError(f"{method}() requires a non-negative int")


JOINED = '"books", on=("loans.book_id", "books.id")'


def _join_step(method: str, table: Any, on: Any) -> JoinTable:
    _require_table(table)
    pair = isinstance(on, tuple) and len(on) == 2
    if not pair or not all(isinstance(col, str) for col in on):
        raise TypeError(
            "on must be a pair of table.column names, "
            "e.g. on=('loans.book_id', 'books.id')"
        )
    return JoinTable(method, table, on)


@dataclass(frozen=True)
class Query(QueryValue, Explained):
    """A table and the steps taken with its rows, in the order they are written.
    It never changes: each step gives a new query."""

    _kind = "Query"

    _db: BIDBMS = field(repr=False)
    _table: str | QueryTable
    _steps: tuple[Step, ...] = ()

    def _then(self, step: Step) -> Query:
        return replace(self, _steps=(*self._steps, step))

    @written('as_table("long_books"), and read it with db.table(...) or join it')
    def as_table(self, name: str) -> QueryTable:
        """Name this query, to stand where a table goes: in db.table() or a join."""
        _validate_name("table", name)
        return QueryTable(self, name)

    @property
    def _table_name(self) -> str:
        return self._table if isinstance(self._table, str) else self._table.name

    def _table_path(self) -> Path:
        return self._db.data_dir / f"{self._table_name}.csv"

    @written(f'join({JOINED})')
    def join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with an inner join: a row for each pair of rows whose
        two columns are equal, e.g. .join("books", on=("loans.book_id",
        "books.id")). From here a step names each column as table.column."""
        return self._then(_join_step("join", table, on))

    @written(f'left_join({JOINED})')
    def left_join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with a left join: an inner join that also keeps each
        row so far that matched nothing, with NULL in the new table's
        columns."""
        return self._then(_join_step("left_join", table, on))

    @written(f'full_join({JOINED})')
    def full_join(self, table: str | QueryTable, *, on: tuple[str, str]) -> Query:
        """Add a table with a full outer join: keeps matched pairs, unmatched
        rows from the left (with NULL on the right), and unmatched rows from
        the right (with NULL on the left)."""
        return self._then(_join_step("full_join", table, on))

    def select(self, /, *columns: str, **named: Computed) -> Query:
        """Choose the columns to return, or "*" for all of them, and by name what
        is worked out from them, as in select("title", age=2026 - col("year")).
        One name can read another, in any order, unless a column has that name."""
        chosen = _plain_columns("select", columns)
        items = (*chosen, *_named_functions("select", named))
        if not items:
            raise ValueError("select() requires at least one column (or '*')")
        if "*" in dict(items) and len(items) > 1:
            raise ValueError("select('*') cannot be combined with other columns")
        return self._then(Select(items))

    @overload
    def where(self, column: Expression, op: str, value: Any, /) -> Query: ...
    @overload
    def where(self, group: AnyOf | AllOf, /) -> Query: ...
    def where(self, *condition: Any) -> Query:
        """Keep the rows, at this place in the query, that match a column, an
        operator and a value, or one any_of() or all_of(). After aggregate() it
        filters the groups, and after select() it can read the names given there."""
        return self._then(Where(one_condition(condition)))

    def group_by(self, /, *columns: str, **named: Computed) -> Query:
        """Return one row for each different value of these columns, and of
        functions by name, as in group_by(year=fn.year("finished_at"))."""
        steps = (step for step in reversed(self._steps) if not isinstance(step, Where))
        if isinstance(next(steps, None), GroupBy):
            raise ValueError(
                'group_by() takes all its columns at once, as in group_by("a", "b")'
            )
        if not columns and not named:
            raise ValueError("group_by() requires at least one column")
        plain = _plain_columns("group_by", columns)
        keys = (*plain, *_named_functions("group_by", named))
        refuse_windows("group_by()", *(key for _, key in keys))
        _require_different("group_by", keys)
        return self._then(GroupBy(keys))

    def aggregate(self, /, **aggs: Total) -> Query:
        """Add up the rows by name, as in aggregate(total=fn.sum("pages")): those of
        each group after group_by(), and all of them in one group otherwise."""
        if not aggs:
            raise ValueError("aggregate() requires at least one aggregate")
        totals: dict[str, Aggregate] = {}
        for name, agg in aggs.items():
            _validate_name("aggregate", name)
            if not isinstance(agg, Aggregate):
                raise TypeError(
                    f"aggregate({name}=...) takes a function, "
                    f'such as fn.sum("pages"), not {agg!r}'
                )
            totals[name] = agg
        return self._then(AddTotals(tuple(totals.items())))

    @written('order_by("lent_at", "desc").order_by("id")')
    def order_by(
        self, column: Expression, direction: str = "asc", *, nulls: str = "last"
    ) -> Query:
        """Sort by a column, a function of one, or a name that select() gave.
        Each further order_by() breaks the ties of those before it, and one after
        a limit() sorts the rows that are left."""
        check_readable("order_by()", column)
        return self._then(OrderBy(order_term(column, direction, nulls)))

    def limit(
        self,
        n: int,
        *,
        per: Expression | list[Expression] | tuple[Expression, ...] | None = None,
    ) -> Query:
        """Return the first n rows, or the first n for each value of per, as in
        order_by("lent_at", "desc").limit(1, per="user_id")."""
        _validate_bound("limit", n)
        if per is None:
            return self._then(TakeRows(n))
        columns = columns_of(per)
        for col in columns:
            check_readable("limit(per=...)", col)
        refuse_windows("limit(per=...)", *columns)
        return self._then(TakeRows(n, columns))

    def offset(self, n: int) -> Query:
        """Skip the first n rows. Beside a limit(), it skips before that counts."""
        _validate_bound("offset", n)
        return self._then(SkipRows(n))

    def sql(self, *, count: bool = False) -> tuple[str, list[Any]]:
        """Format this query as SQL and its parameters, for reading.

        Names are not quoted, so one that is an SQL keyword will not run."""
        return count_sql(self._resolve()) if count else rows_sql(self._answers("sql"))

    def _resolve(self, schemas: dict[str, _TableSchema] | None = None) -> Resolved:
        """What each step does, once every table and column is known to be there."""
        schemas = self._db._load_schemas() if schemas is None else schemas

        def find(table: str | QueryTable) -> Source:
            if isinstance(table, QueryTable):
                self._require_same_database(table.query)
                query = table.query._answers("as_table", schemas)
                return QuerySource(table.name, query)
            if table not in schemas:
                raise ValueError(f"Unknown table: {table}")
            schema = schemas[table]
            keys = (schema.primary_key, *schema.unique)
            path = self._db.data_dir / f"{table}.csv"
            return TableSource(table, schema.columns, keys, path)

        def inner(query: Query) -> Resolved:
            self._require_same_database(query)
            return query._resolve(schemas)

        return resolve(self._steps, find(self._table), find, inner)

    def _answers(
        self, method: str, schemas: dict[str, _TableSchema] | None = None
    ) -> Resolved:
        """This query resolved, once it says which columns to answer with."""
        found = self._resolve(schemas)
        if not found.chosen:
            selects = any(isinstance(step, Select) for step in self._steps)
            where = " after the join" if selects else ""
            raise ValueError(
                f"{method}() requires .select(...){where}; "
                f"pass .select('*') to return all columns"
            )
        return found

    def _require_same_database(self, inner: Query) -> None:
        if inner._db.data_dir != self._db.data_dir:
            raise ValueError("A query inside another must read the same database")

    def _resolve_catalog(self) -> tuple[dict[str, _TableSchema], _TableSchema]:
        """Every table's schema, and the one written to. A write needs the
        others to check its foreign keys."""
        schemas = self._db._load_schemas()
        if self._table_name not in schemas:
            raise ValueError(f"Unknown table: {self._table_name}")
        return schemas, schemas[self._table_name]

    def _require_writable(self, method: str, *, where: str | None = None) -> None:
        """Refuse a table that can't be written to, and a step this write has no use
        for. where is what to say of a where(), or None for a write that takes it."""
        if isinstance(self._table, QueryTable):
            raise ValueError(f"{self._table.name} is a query; a write needs a table")
        if self._table in SYSTEM_TABLES:
            raise ValueError(f"Cannot modify {self._table} directly")
        for step in self._steps:
            if not isinstance(step, Where) or where is not None:
                more = where if isinstance(step, Where) else ""
                raise ValueError(
                    f"{method}() cannot be used with .{step.method}(...){more}"
                )

    def _matches(
        self, method: str, schemas: dict[str, _TableSchema], instead: str
    ) -> Callable[[Row], bool]:
        """The test of the rows that this write changes."""
        steps = [step for step in self._steps if isinstance(step, Where)]
        if not steps:
            raise ValueError(f"{method}() requires at least one .where(...); {instead}")
        refuse_windows(
            f"where() of {method}()",
            *operands(tuple(step.condition for step in steps)),
            fix="Select the keys of those rows in a query, and match them with 'in'",
        )
        [op] = self._resolve(schemas).ops
        assert isinstance(op, Filtered)
        conditions = with_subqueries(op.conditions, itertools.count(1))
        return row_test(conditions, op.columns, subqueries_in(conditions))

    def _validate_update_values(
        self, schema: _TableSchema, values: dict[str, Any]
    ) -> tuple[_Changes, list[_SeenKeys]]:
        """The new cells of a row, and the keys that they could make repeat."""
        keys = [
            key
            for key in schema.fresh_keys()
            if any(col in values for col in key.columns)
        ]
        return self._changes(schema.columns, values), keys

    def _changes(
        self, columns: dict[str, ColumnDef], values: dict[str, Any]
    ) -> _Changes:
        """The new cells of a row: values, and what is worked out from the row as it
        was, so that two columns can swap."""
        validate = self._db._validate
        given = {c: v for c, v in values.items() if not isinstance(v, Computed)}
        cells = validate(columns, given)
        reads: dict[str, Callable[[Row], Any]] = {}
        for name, item in values.items():
            if not isinstance(item, Computed):
                continue
            refuse_windows("update()", item)
            if name not in columns:
                raise unknown_column(name, columns)
            column, answer = columns[name], expression_def(item, columns)
            if answer.col_type != column.col_type:
                raise TypeError(
                    f"{name} is {column.col_type.name} and {item!r} is "
                    f"{answer.col_type.name}"
                )
            reads[name] = reader(item, columns)
        if not reads:
            return _Changes(tuple(values), lambda _row: cells)
        return _Changes(
            tuple(values),
            lambda row: cells
            | validate(columns, {name: read(row) for name, read in reads.items()}),
        )

    @written('insert(id=5, title="Emma"). For rows in dicts, insert_many([{...}])')
    def insert(self, /, **values: Any) -> Row:
        self._require_writable("insert", where="")
        schemas, schema = self._resolve_catalog()
        row = self._db._prepare_row(schema, values)
        [row] = self._db._check_and_fill(schemas, self._table_name, [row])
        append_csv_rows(self._table_path(), [_encode_row(schema.columns, row)])
        return row

    def upsert(self, key: str | tuple[str, ...], /, **values: Any) -> Row:
        """Update the row that has this key, or insert it when there is none,
        as in authors.upsert("name", name="Han Kang"). Returns the row."""
        self._require_writable("upsert", where="")
        _, schema = self._resolve_catalog()
        columns = self._declared_key(schema, key)
        # checked whole, so it can't work only on the days the row is there
        row = self._db._prepare_row(schema, values)
        same = self
        for col in columns:
            if values.get(col) is None:
                raise ValueError(f"upsert() finds a row by {col}, so it needs a value")
            same = same.where(col, "=", row[col])
        found: Row | None = same.select("*").first()
        if found is None:
            return self.insert(**values)
        changes = {col: value for col, value in values.items() if col not in columns}
        if changes:
            same.update(**changes)
        return found | {col: row[col] for col in changes}

    def _declared_key(
        self, schema: _TableSchema, key: str | tuple[str, ...]
    ) -> tuple[str, ...]:
        """The key as a tuple, when the table says no two rows share it."""
        columns = (key,) if isinstance(key, str) else key
        declared = (schema.primary_key, *schema.unique)
        if isinstance(columns, tuple) and sorted(columns) in map(sorted, declared):
            return columns
        shown = ", ".join(repr(k[0] if len(k) == 1 else k) for k in declared)
        raise ValueError(
            f"upsert() needs a key of {self._table_name}, not {key!r} (keys: {shown})"
        )

    def insert_many(self, rows: Iterable[dict[str, Any]]) -> int:
        self._require_writable("insert_many", where="")
        if isinstance(rows, (str, bytes, dict)):
            raise TypeError("rows must be an iterable of row dicts")
        schemas, schema = self._resolve_catalog()
        prepared: list[Row] = []
        for raw in rows:
            if not isinstance(raw, dict):
                raise TypeError("Each row must be a dict")
            prepared.append(self._db._prepare_row(schema, raw))
        if not prepared:
            return 0
        prepared = self._db._check_and_fill(schemas, self._table_name, prepared)
        append_csv_rows(
            self._table_path(),
            (_encode_row(schema.columns, row) for row in prepared),
        )
        return len(prepared)

    def copy_from_csv(self, path: str | Path) -> int:
        """Bulk-load rows from a CSV file using PostgreSQL COPY ... CSV rules."""
        self._require_writable("copy_from_csv", where="")
        if not isinstance(path, (str, Path)):
            raise TypeError("path must be str or Path")
        csv_path = Path(path)
        _, schema = self._resolve_catalog()
        with open(csv_path, newline="", encoding="utf-8") as f:
            parsed = read_csv_import(f, csv_path.name, schema.columns)
        return self.insert_many(parsed)

    def all(self) -> list[Row]:
        return execute_plan(plan_rows(self._answers("all")))

    def first(self) -> Row | None:
        """Return the first row, or None when there is none."""
        first = self._then(TakeRows(1, method="first"))
        rows = execute_plan(plan_rows(first._answers("first")))
        return rows[0] if rows else None

    def count(self) -> int:
        """How many rows this query has, which needs no select()."""
        [row] = execute_plan(plan_count(self._resolve()))
        count = row["count"]
        assert isinstance(count, int)
        return count

    def explain(
        self, *, analyze: bool = False, count: bool = False
    ) -> str:
        """Format the query plan, after running and timing it if analyze=True.

        Without analyze, no table's own file is opened."""
        plan = (
            plan_count(self._resolve())
            if count
            else plan_rows(self._answers("explain"))
        )
        if analyze:
            plan = wrap_analyze(plan)
            execute_plan(plan)
        return format_plan(plan)

    @written('update(title="Emma")')
    def update(self, /, **values: Any) -> int:
        self._require_writable("update")
        if not values:
            raise ValueError("update() requires at least one column value")
        schemas, schema = self._resolve_catalog()
        instead = "use .update_all(...) to update every row"
        matches = self._matches("update", schemas, instead)
        changes, keys = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas, self._table_name, matches, changes, keys
        )

    def update_all(self, /, **values: Any) -> int:
        self._require_writable("update_all", where="; use .update(...) instead")
        if not values:
            raise ValueError("update_all() requires at least one column value")
        schemas, schema = self._resolve_catalog()
        changes, keys = self._validate_update_values(schema, values)
        return self._db._update_or_delete(
            schemas, self._table_name, lambda _row: True, changes, keys
        )

    def delete(self) -> int:
        self._require_writable("delete")
        schemas, _ = self._resolve_catalog()
        instead = "use .delete_all() to delete every row"
        matches = self._matches("delete", schemas, instead)
        return self._db._update_or_delete(schemas, self._table_name, matches)

    def delete_all(self) -> int:
        self._require_writable("delete_all", where="; use .delete() instead")
        schemas, _ = self._resolve_catalog()
        return self._db._update_or_delete(
            schemas, self._table_name, lambda _row: True
        )


class BIDBMS(Explained):
    _kind = "BIDBMS"

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def _load_schemas(self) -> dict[str, _TableSchema]:
        columns: dict[str, dict[str, ColumnDef]] = {}
        for row in self._scan(
            self.data_dir / f"{STRUCTURE}.csv", STRUCTURE_COLUMNS
        ):
            table_name = row["table"]
            col_name = row["column"]
            type_name = row["type"]
            nullable = row["nullable"]
            default_raw = row["default"]
            assert isinstance(table_name, str)
            assert isinstance(col_name, str)
            assert isinstance(type_name, str)
            assert isinstance(nullable, bool)
            assert default_raw is None or isinstance(default_raw, str)
            col_type = resolve_type(type_name)
            seq_name, has_static, static_val = _parse_default(
                default_raw, col_type, nullable
            )
            table_columns = columns.setdefault(table_name, {})
            table_columns[col_name] = ColumnDef(
                col_type=col_type,
                nullable=nullable,
                sequence_default=seq_name,
                has_static_default=has_static,
                static_default=static_val,
            )
        constraints: dict[str, dict[int, list[Row]]] = {}
        for row in self._scan(self.data_dir / f"{KEYS}.csv", KEYS_COLUMNS):
            table_name = row["table"]
            constraint_num = row["constraint"]
            assert isinstance(table_name, str)
            assert isinstance(constraint_num, int)
            table_constraints = constraints.setdefault(table_name, {})
            table_constraints.setdefault(constraint_num, []).append(row)
        schemas = dict(SYSTEM_TABLES)
        for table, cols in columns.items():
            primary_key: tuple[str, ...] = ()
            unique: list[tuple[str, ...]] = []
            foreign_keys: list[_ForeignKey] = []
            for _, key_rows in sorted(constraints[table].items()):
                key_rows.sort(key=lambda r: int(r["position"]))  # type: ignore[arg-type]
                key = tuple(str(r["column"]) for r in key_rows)
                first = key_rows[0]
                if first["kind"] == "primary":
                    primary_key = key
                elif first["kind"] == "unique":
                    unique.append(key)
                else:
                    foreign_keys.append(
                        _ForeignKey(
                            key[0],
                            str(first["ref_table"]),
                            str(first["ref_column"]),
                        )
                    )
            schemas[table] = _TableSchema(
                columns=cols,
                primary_key=primary_key,
                unique=tuple(unique),
                foreign_keys=tuple(foreign_keys),
            )
        return schemas

    def _validate(
        self, columns: dict[str, ColumnDef], values: dict[str, Any]
    ) -> dict[str, CellValue | None]:
        normalized: dict[str, CellValue | None] = {}
        for col, val in values.items():
            if col not in columns:
                raise unknown_column(col, columns)
            col_def = columns[col]
            if val is None:
                if not col_def.nullable:
                    raise IntegrityError(f"NOT NULL constraint failed: {col}")
                normalized[col] = None
            else:
                normalized[col] = validate_value(col, col_def.col_type, val)
        return normalized

    def _prepare_row(
        self,
        schema: _TableSchema,
        values: dict[str, Any],
    ) -> Row:
        normalized = self._validate(schema.columns, values)
        missing = [
            c
            for c, col_def in schema.columns.items()
            if c not in normalized
            and col_def.sequence_default is None
            and not col_def.has_static_default
        ]
        if missing:
            raise ValueError(f"Missing columns: {missing}. {COLUMN_TYPES}")
        row: Row = {}
        for col, col_def in schema.columns.items():
            if col in normalized:
                row[col] = normalized[col]
            elif col_def.has_static_default:
                row[col] = col_def.static_default
        return row

    def _check_and_fill(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        rows: list[Row],
    ) -> list[Row]:
        """Check the new rows' keys and fill the columns left to a sequence.

        The counter is saved before the rows, so a crash leaves a gap, not a repeat."""
        schema = schemas[table]
        keys = schema.fresh_keys()
        for row in rows:
            for key in keys:
                # A key left to a sequence is made unique by how it is filled.
                if all(col in row for col in key.columns):
                    key.add(row)
        fills = self._sequence_fills(schema, rows)
        for row in rows:
            for fill in fills:
                fill.skip(row)
        keys = [key for key in keys if key.values]
        if keys or fills:
            for existing in self._scan(self.data_dir / f"{table}.csv", schema.columns):
                for key in keys:
                    key.check(existing)
                for fill in fills:
                    fill.skip(existing)
        filled: list[Row] = []
        for row in rows:
            for fill in fills:
                fill.fill(row)
            filled.append({col: row[col] for col in schema.columns})
        self._check_referenced(schemas, table, filled)
        for fill in fills:
            if fill.next_free[fill.sequence] != fill.first:
                last_value = fill.next_free[fill.sequence] - 1
                self._write_sequence(fill.sequence, last_value, True)
        return filled

    def _sequence_fills(
        self, schema: _TableSchema, rows: list[Row]
    ) -> list[_SequenceFill]:
        """One for each column that some row leaves to its sequence."""
        next_free: dict[str, int] = {}
        fills: list[_SequenceFill] = []
        for col, col_def in schema.columns.items():
            sequence = col_def.sequence_default
            if sequence is None or all(col in row for row in rows):
                continue
            if sequence not in next_free:
                last_value, is_called = self._read_sequence(sequence)
                next_free[sequence] = last_value + 1 if is_called else last_value
            fills.append(_SequenceFill(col, sequence, next_free))
        return fills

    def _check_referenced(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        rows: list[Row],
    ) -> None:
        """Refuse a foreign key value that is no row's primary key in the
        referenced table. A NULL points at no row, so it is not checked."""
        for fk in schemas[table].foreign_keys:
            wanted = {
                row[fk.column] for row in rows if row.get(fk.column) is not None
            }
            if not wanted:
                continue
            ref_schema = schemas[fk.ref_table]
            for existing in self._scan(
                self.data_dir / f"{fk.ref_table}.csv", ref_schema.columns
            ):
                wanted.discard(existing[fk.ref_column])
                if not wanted:
                    break
            for row in rows:
                if row.get(fk.column) in wanted:
                    raise IntegrityError(
                        f"Foreign key constraint failed: {table}.{fk.column}="
                        f"{row[fk.column]!r} has no row in {fk.ref_table}"
                    )

    def _check_referencing(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        released: set[CellValue | None],
    ) -> None:
        """Refuse to take away the released primary keys while a foreign key in
        another table still holds one."""
        if not released:
            return
        for ref_table, schema in schemas.items():
            for fk in schema.foreign_keys:
                if fk.ref_table != table:
                    continue
                for row in self._scan(
                    self.data_dir / f"{ref_table}.csv", schema.columns
                ):
                    if row[fk.column] in released:
                        raise IntegrityError(
                            f"Foreign key constraint failed: {ref_table}."
                            f"{fk.column}={row[fk.column]!r} still points at "
                            f"a row in {table}"
                        )

    def _update_or_delete(
        self,
        schemas: dict[str, _TableSchema],
        table: str,
        matches: Callable[[Row], bool],
        changes: _Changes | None = None,
        keys: Iterable[_SeenKeys] = (),
    ) -> int:
        """Rewrite a table with its matching rows changed, or deleted when
        changes is None. A refused write leaves the table as it was."""
        schema = schemas[table]
        referenced = any(
            fk.ref_table == table
            for other in schemas.values()
            for fk in other.foreign_keys
        )
        released: set[CellValue | None] = set()
        changed = changes.columns if changes else ()
        # dicts for sets, so the first value refused is the first one read
        pointed: dict[str, dict[CellValue | None, None]] = {
            fk.column: {} for fk in schema.foreign_keys if fk.column in changed
        }

        def on_change(old: Row, new: Row | None) -> None:
            if referenced:
                # a foreign key only ever points at a single-column primary key
                [key] = schema.primary_key
                if new is None or new[key] != old[key]:
                    released.add(old[key])
            if new is not None:
                for col, values in pointed.items():
                    values[new[col]] = None

        def before_replace(_count: int) -> None:
            rows: list[Row] = [{c: v} for c, values in pointed.items() for v in values]
            self._check_referenced(schemas, table, rows)
            self._check_referencing(schemas, table, released)

        return self._rewrite(
            table,
            self.data_dir / f"{table}.csv",
            schema.columns,
            matches,
            changes.of if changes else None,
            keys,
            on_change if referenced or pointed else None,
            before_replace,
        )

    def _read_sequence(self, name: str) -> tuple[int, bool]:
        for row in self._scan(
            self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
        ):
            if row["name"] == name:
                last_value = row["last_value"]
                is_called = row["is_called"]
                assert isinstance(last_value, int)
                assert isinstance(is_called, bool)
                return last_value, is_called
        raise ValueError(f"Unknown sequence: {name}")

    def _write_sequence(
        self, name: str, last_value: int, is_called: bool
    ) -> None:
        self._rewrite(
            SEQUENCES,
            self.data_dir / f"{SEQUENCES}.csv",
            SEQUENCE_COLUMNS,
            lambda row: row["name"] == name,
            lambda _row: {"last_value": last_value, "is_called": is_called},
        )

    def _scan(
        self, path: Path, columns: dict[str, ColumnDef]
    ) -> Iterator[Row]:
        specs = tuple(enumerate(columns.items()))
        with open(path, newline="", encoding="utf-8") as f:
            for raw in open_csv_rows(f, path.name, columns):
                yield {
                    col: parse_csv_cell(col, col_def, raw[idx])
                    for idx, (col, col_def) in specs
                }

    def _rewrite(
        self,
        table: str,
        path: Path,
        columns: dict[str, ColumnDef],
        matches: Callable[[Row], bool],
        changes: Callable[[Row], Row] | None = None,
        keys: Iterable[_SeenKeys] = (),
        on_change: Callable[[Row, Row | None], None] | None = None,
        before_replace: Callable[[int], None] | None = None,
    ) -> int:
        """Write the table to a new file and put it in the table's place.

        before_replace runs once the new file is whole, and stops it by raising."""
        tmp_path: Path | None = None
        count = 0
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                newline="",
                encoding="utf-8",
                dir=self.data_dir,
                prefix=f".{table}.",
                suffix=".tmp",
                delete=False,
            ) as out:
                tmp_path = Path(out.name)
                write_csv_row(out, columns)
                for old in self._scan(path, columns):
                    row = old
                    if matches(old):
                        count += 1
                        changed = None if changes is None else {**old, **changes(old)}
                        if on_change is not None:
                            on_change(old, changed)
                        if changed is None:
                            continue
                        row = changed
                    for key in keys:
                        key.add(row)
                    write_csv_row(out, _encode_row(columns, row))
                out.flush()
            if before_replace is not None:
                before_replace(count)
            shutil.copymode(path, tmp_path)
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        return count

    def _ensure_catalog(self) -> None:
        structure = self.data_dir / f"{STRUCTURE}.csv"
        if structure.exists():
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # _structure.csv last: its existence marks a finished catalog.
        for name, columns in (
            (KEYS, KEYS_COLUMNS),
            (SEQUENCES, SEQUENCE_COLUMNS),
            (STRUCTURE, STRUCTURE_COLUMNS),
        ):
            with open(
                self.data_dir / f"{name}.csv",
                "w",
                newline="",
                encoding="utf-8",
            ) as f:
                write_csv_row(f, columns)

    def create_sequence(self, name: str, *, start: int = 1) -> Sequence:
        _validate_name("sequence", name)
        TYPES["int"].validate(start)
        self._ensure_catalog()
        path = self.data_dir / f"{SEQUENCES}.csv"
        if any(row["name"] == name for row in self._scan(path, SEQUENCE_COLUMNS)):
            raise ValueError(f"Sequence already exists: {name}")
        append_csv_rows(
            path,
            [[name, TYPES["int"].to_csv(start), TYPES["bool"].to_csv(False)]],
        )
        return Sequence(self, name)

    def sequence(self, name: str) -> Sequence:
        return Sequence(self, name)

    @written(CREATE_TABLE)
    def create_table(
        self,
        table: str,
        columns: dict[str, str | Column],
        *,
        primary_key: str | tuple[str, ...],
        unique: list[str | tuple[str, ...]] | None = None,
        foreign_keys: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        _validate_name("table", table)
        if not isinstance(columns, dict):
            raise TypeError(f"Columns are a dict, by name. Write {CREATE_TABLE}")
        if not columns:
            raise ValueError("A table needs at least one column")
        resolved = _resolve_columns(columns)
        pk_cols = _normalize_key("primary_key", primary_key, resolved)
        unique_cols = _normalize_unique(unique, resolved)
        # A sequence always makes a new key, so on its own it lets a row repeat.
        filled_pk = (
            len(pk_cols) == 1
            and resolved[pk_cols[0]].sequence_default is not None
        )
        data_unique = [cols for cols in unique_cols if pk_cols[0] not in cols]
        if filled_pk and not data_unique:
            raise ValueError(
                "A primary key filled from a sequence does not keep the data "
                f"unique; declare unique=[...] on columns other than "
                f"{pk_cols[0]} that make a row distinct"
            )

        self._ensure_catalog()
        schemas = self._load_schemas()
        if table in schemas:
            raise ValueError(f"Table already exists: {table}")
        fks = _resolve_foreign_keys(foreign_keys, resolved, schemas)
        known = {
            row["name"]
            for row in self._scan(
                self.data_dir / f"{SEQUENCES}.csv", SEQUENCE_COLUMNS
            )
        }
        for col_def in resolved.values():
            if (
                col_def.sequence_default is not None
                and col_def.sequence_default not in known
            ):
                raise ValueError(
                    f"Unknown sequence: {col_def.sequence_default}"
                )
        path = self.data_dir / f"{table}.csv"
        with open(path, "x", newline="", encoding="utf-8") as f:
            write_csv_row(f, resolved)
        append_csv_rows(
            self.data_dir / f"{STRUCTURE}.csv",
            (
                [
                    table,
                    col,
                    col_def.col_type.name,
                    TYPES["bool"].to_csv(col_def.nullable),
                    _format_default(col_def),
                ]
                for col, col_def in resolved.items()
            ),
        )
        table_keys: list[tuple[str, tuple[str, ...], _ForeignKey | None]] = [
            ("primary", pk_cols, None),
            *(("unique", cols, None) for cols in unique_cols),
            *(("foreign", (fk.column,), fk) for fk in fks),
        ]
        append_csv_rows(
            self.data_dir / f"{KEYS}.csv",
            (
                [
                    table,
                    str(number),
                    kind,
                    str(position),
                    col,
                    fk.ref_table if fk else None,
                    fk.ref_column if fk else None,
                ]
                for number, (kind, key, fk) in enumerate(table_keys, start=1)
                for position, col in enumerate(key, start=1)
            ),
        )

    def table(self, table: str | QueryTable) -> Query:
        _require_table(table)
        return Query(self, table)
