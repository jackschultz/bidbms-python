"""bidbms on CSV files, and the one file in the suite that imports bidbms.

A feature is built when the API for it is there, so no list is kept here."""

from __future__ import annotations

import importlib
import inspect
import operator
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import bidbms

from ..shapes import (
    SET_OPERATORS,
    WINDOW_FUNCTIONS,
    Aggregate,
    Call,
    Col,
    Count,
    Delete,
    Expression,
    Filter,
    Group,
    Insert,
    InsertMany,
    Literal,
    Math,
    Named,
    Number,
    Order,
    Outcome,
    Query,
    Read,
    Rows,
    Table,
    Tables,
    Update,
    Upsert,
    Value,
    Window,
    bare,
    columns_read,
    windows_in,
)
from . import Engine

STEP_METHODS = {
    "insert": "insert",
    "insert_many": "insert_many",
    "upsert": "upsert",
    "update": "update",
    "delete": "delete",
    "read": "all",
    "count": "count",
    "order_by": "order_by",
    "limit": "limit",
    "join": "join",
    "join.left": "left_join",
    "join.full": "full_join",
    "group_by": "group_by",
    "aggregate": "aggregate",
    "having": "where",
    "keep": "where",
}
OPERATOR_FEATURES = {
    "=": "where",
    "in": "where.in",
    "like": "where.like",
    "contains": "where.contains",
    "is distinct from": "where.distinct",
}


def _operators() -> set[str]:
    found: set[str] = set()
    for module in ("conditions", "executor"):  # the executor held them at first
        try:
            holder = importlib.import_module(f"bidbms.{module}")
        except ImportError:
            continue
        for name in ("OPERATORS", "SET_OPERATORS", "NULL_OPERATORS"):
            found.update(getattr(holder, name, ()))
        found.update(getattr(holder, "DISTINCT_OPERATORS", ()))
    return found


MATH = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
}


def _expression(item: Expression) -> Any:
    """A column's name, or what stands for a function, arithmetic or a window."""
    match item:
        case str():
            return item
        case Col(name):
            return bidbms.col(name)
        case Math(left, op, right):
            return MATH[op](_operand(left), _operand(right))
        case Window(func, of, arguments, per, order_by):
            read = () if of is None or of == "*" else (_expression(of),)
            if func == "percentile":
                arguments = tuple(map(Decimal, arguments))
            order = [(_expression(c), way, nulls) for c, way, nulls in order_by]
            rows = {"per": list(map(_expression, per))} if per else {}
            if not order:
                rows = rows or {"of_all": True}
                return getattr(bidbms.fn, func)(*read, *arguments, **rows)
            name = func if func in WINDOW_FUNCTIONS else f"running_{func}"
            call = getattr(bidbms.fn, name)
            return call(*read, *arguments, order_by=order, **rows)
    return getattr(bidbms.fn, item.func)(_expression(item.of), *item.arguments)


def _operand(item: Expression | Literal) -> Any:
    """What goes on one side of + - * or /."""
    if isinstance(item, Literal):
        return item.value
    return bidbms.col(item) if isinstance(item, str) else _expression(item)


def _named(item: Expression) -> Any:
    """What select() and group_by() take by name."""
    return bidbms.col(item) if isinstance(item, str) else _expression(item)


def _split(items: Sequence[str | Named]) -> tuple[list[str], dict[str, Any]]:
    """What select() and group_by() take: names, and functions by name."""
    names = [each for each in items if isinstance(each, str)]
    calls = (each for each in items if isinstance(each, Named))
    return names, {each.name: _named(each.call) for each in calls}


def _join(query: Any, kind: str) -> Any:
    methods = {"inner": "join", "left": "left_join", "full": "full_join"}
    return getattr(query, methods[kind])


def _totals(totals: Sequence[Aggregate]) -> dict[str, Any]:
    def total(of: Aggregate) -> Any:
        fraction = [Decimal(of.fraction)] if of.fraction else []
        return getattr(bidbms.fn, of.func)(_expression(of.column), *fraction)

    return {each.alias: total(each) for each in totals}


def _ordered(query: Any, order: Order) -> Any:
    item, way, nulls = order
    if nulls == "last":
        return query.order_by(_expression(item), way)
    return query.order_by(_expression(item), way, nulls=nulls)


def _taken(query: Any, method: str, given: Any) -> Any:
    """Some of the rows: a limit, an offset, or a limit for each value of columns."""
    if method == "limit_per":
        n, per = given
        return query.limit(n, per=tuple(map(_expression, per)))
    return getattr(query, method)(given)


def _read_later(step: Read) -> list[str]:
    """The columns that keep reads and select leaves out. bidbms refuses to filter by
    one once a window is worked out, so they have to be selected too."""
    if step.select == ("*",) or not any(windows_in(step.select)):
        return []
    given = {item if isinstance(item, str) else item.name for item in step.select}
    return [column for column in columns_read(step.keep) if column not in given]


class Bidbms(Engine):
    name = "bidbms"

    def __init__(self) -> None:
        self.folder: str | None = None
        self.db: Any = None

    def version(self) -> str:
        root = Path(bidbms.__file__).resolve().parent
        try:
            found = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            return "unknown"
        return found.stdout.strip()

    def features(self) -> frozenset[str]:
        query = getattr(bidbms, "Query", None)
        if query is None:
            return frozenset()
        have = {f for f, method in STEP_METHODS.items() if hasattr(query, method)}
        operators = _operators()
        have.update(f for op, f in OPERATOR_FEATURES.items() if op in operators)
        if hasattr(bidbms.engine, "Column") and "is" in operators:
            have.add("null")
        if "nulls" in inspect.signature(query.order_by).parameters:
            have.add("order_by.nulls")
        if "per" in inspect.signature(query.limit).parameters:
            have.add("limit.per")
        if hasattr(getattr(bidbms, "fn", None), "percentile"):
            have.add("aggregate.percentile")
        if hasattr(getattr(bidbms, "fn", None), "date_trunc"):
            have.add("function")
        if "foreign_keys" in inspect.signature(bidbms.BIDBMS.create_table).parameters:
            have.add("foreign_key")
        if hasattr(bidbms, "any_of"):
            have.add("where.any_of")
        if hasattr(bidbms.executor, "Subquery"):
            have.add("where.subquery")
        if hasattr(bidbms, "col"):
            have.add("where.col")
            if hasattr(bidbms.col("a"), "__add__"):
                have.update(("arithmetic", "update.from_row", "select.as"))
        if hasattr(getattr(bidbms, "fn", None), "previous"):
            have.add("window")
        if hasattr(query, "as_table"):
            have.add("read.from_query")
        if hasattr(query, "_steps"):
            have.add("query")
        have.update(f"type.{name}" for name in getattr(bidbms, "TYPES", ()))
        return frozenset(have)

    def start(self, tables: Sequence[Table]) -> None:
        self.close()
        self.folder = tempfile.mkdtemp(prefix="bidbms-conformance-")
        self.db = bidbms.BIDBMS(Path(self.folder) / "data")
        for table in tables:
            columns = {
                c.name: bidbms.engine.Column(c.type, nullable=True)
                if c.nullable
                else c.type
                for c in table.columns
            }
            more: dict[str, Any] = {}
            if table.foreign_keys:
                more["foreign_keys"] = {c: (t, k) for c, t, k in table.foreign_keys}
            self.db.create_table(
                table.name,
                columns,
                primary_key=table.primary_key,
                unique=list(table.unique) or None,
                **more,
            )

    def load(self, table: Table, rows: Sequence[Sequence[Value]]) -> None:
        if rows:
            names = table.names
            self.db.table(table.name).insert_many(
                [dict(zip(names, r, strict=True)) for r in rows]
            )

    def close(self) -> None:
        if self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None

    def refusal(self, exc: Exception) -> str | None:
        if isinstance(exc, bidbms.IntegrityError):
            text = str(exc)
            if text.startswith("Duplicate"):
                return "duplicate_key"
            if "foreign key" in text.lower():
                return "foreign_key"
            return "null_not_allowed" if "NULL" in text else "integrity"
        if isinstance(exc, TypeError):
            return "wrong_type"
        if any(why in str(exc) for why in ("division by zero", "range")):
            return "bad_value"
        if "'not in' a query" in str(exc):
            return "null_in_not_in"
        return "bad_request" if isinstance(exc, ValueError) else None

    def _arguments(self, item: Filter) -> tuple[Any, ...]:
        """What where() takes for this filter."""
        if isinstance(item, Group):
            members = (self._arguments(each) for each in item.filters)
            group = getattr(bidbms, item.kind)
            return (group(*(m[0] if len(m) == 1 else m for m in members)),)
        given, op, value = item
        column = _expression(given)
        if isinstance(value, Read):
            return (column, op, self._read(value))
        if isinstance(value, Col):
            return (column, op, bidbms.col(value.name))
        if isinstance(value, (Call, Math, Window)):
            return (column, op, _expression(value))
        return (column, op, list(value) if op in SET_OPERATORS else value)

    def _where(self, table: str, filters: Sequence[Filter]) -> Any:
        query = self.db.table(table)
        for item in filters:
            query = query.where(*self._arguments(item))
        return query

    def _read(self, step: Read) -> Any:
        named = {n: self._read(read).as_table(n) for n, read in step.named}
        query = self.db.table(named.get(step.table, step.table))
        for join in step.joins:
            table = named.get(join.table, join.table)
            query = _join(query, join.kind)(table, on=join.on)
        for item in step.where:
            query = query.where(*self._arguments(item))
        if step.group_names:
            names, calls = _split(step.group_by)
            query = query.group_by(*names, **calls)
        if step.aggregates:
            query = query.aggregate(**_totals(step.aggregates))
        for item in step.having:
            query = query.where(*self._arguments(item))
        names, calls = _split(step.select)
        more = _read_later(step)
        query = query.select(*names, *more, **calls)
        if step.keep:
            # each tests what the others leave out too, as in one WHERE
            query = query.where(*self._arguments(Group("all_of", step.keep)))
        for order in step.order_by:
            query = _ordered(query, order)
        if step.limit_per:
            query = _taken(query, "limit_per", step.limit_per)
        if step.limit is not None:
            query = query.limit(step.limit)
        if step.offset is not None:
            query = query.offset(step.offset)
        return query.select(*names, *calls) if more else query

    def _query(self, step: Query) -> Any:
        """The API's own steps, one for each."""
        named = {n: self._read(read).as_table(n) for n, read in step.named}
        query = self.db.table(named.get(step.table, step.table))
        for method, given in step.steps:
            match method:
                case "where":
                    query = query.where(*self._arguments(given))
                case "select" | "group_by":
                    names, calls = _split(given)
                    query = getattr(query, method)(*names, **calls)
                case "aggregate":
                    query = query.aggregate(**_totals(given))
                case "order_by":
                    query = _ordered(query, given)
                case "join":
                    table = named.get(given.table, given.table)
                    query = _join(query, given.kind)(table, on=given.on)
                case _:
                    query = _taken(query, method, given)
        return query

    def do_query(self, step: Query, tables: Tables) -> Outcome:
        query = self._query(step)
        if step.count:
            return Number(query.count())
        columns = step.columns(tables)
        rows = tuple(tuple(row[c] for c in columns) for row in query.all())
        return Rows(columns, step.column_types(tables), rows)

    def do_read(self, step: Read, tables: Tables) -> Outcome:
        columns = step.columns(tables)
        types = step.column_types(tables)
        rows = self._read(step).all()
        names = tuple(map(bare, columns))
        return Rows(columns, types, tuple(tuple(r[n] for n in names) for r in rows))

    def do_count(self, step: Count, tables: Tables) -> Outcome:
        return Number(self._where(step.table, step.where).count())

    def do_insert(self, step: Insert, tables: Tables) -> Outcome:
        self.db.table(step.table).insert(**step.values)
        return Number(1)

    def do_insert_many(self, step: InsertMany, tables: Tables) -> Outcome:
        rows = [dict(row) for row in step.rows]
        return Number(self.db.table(step.table).insert_many(rows))

    def do_upsert(self, step: Upsert, tables: Tables) -> Outcome:
        self.db.table(step.table).upsert(step.key, **step.values)
        return Number(1)

    def do_update(self, step: Update, tables: Tables) -> Outcome:
        values = {
            c: _expression(v) if isinstance(v, (Col, Call, Math)) else v
            for c, v in step.values.items()
        }
        if not step.where:
            return Number(self.db.table(step.table).update_all(**values))
        return Number(self._where(step.table, step.where).update(**values))

    def do_delete(self, step: Delete, tables: Tables) -> Outcome:
        if not step.where:
            return Number(self.db.table(step.table).delete_all())
        return Number(self._where(step.table, step.where).delete())

    def printed(self, step: Read | Count | Query) -> tuple[str, list[Value]]:
        """The SQL bidbms prints for a read or a count, with its values."""
        if isinstance(step, Count):
            return self._where(step.table, step.where).sql(count=True)
        if isinstance(step, Query):
            return self._query(step).sql(count=step.count)
        return self._read(step).sql()
