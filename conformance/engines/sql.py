"""SQLite and PostgreSQL. The suite writes its own SQL for both, and leaves
nothing to a default that could differ between them."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar

from ..shapes import (
    PYTHON_TYPES,
    SET_OPERATORS,
    Aggregate,
    Call,
    Col,
    Count,
    Crashed,
    Delete,
    Expression,
    Filter,
    Group,
    Insert,
    InsertMany,
    Literal,
    Math,
    Named,
    Names,
    Number,
    Order,
    Outcome,
    Query,
    Read,
    Refused,
    Rows,
    Table,
    Tables,
    Update,
    Upsert,
    Value,
    Window,
    conditions_in,
    kind_in,
    rewritten,
    type_of,
    typed,
)
from . import Engine, Unavailable

STEPS = (
    "insert",
    "insert_many",
    "upsert",
    "update",
    "delete",
    "read",
    "count",
    "query",
)
QUERY = (
    "where",
    "where.in",
    "where.distinct",
    "where.any_of",
    "where.subquery",
    "where.col",
    "read.from_query",
    "order_by",
    "order_by.nulls",
)
SQL_FEATURES = frozenset(
    (
        *STEPS,
        *QUERY,
        "limit",
        "limit.per",
        "join",
        "join.left",
        "join.full",
        "group_by",
        "aggregate",
        "having",
        "keep",
        "select.as",
        "window",
        "null",
        "foreign_key",
    )
)
# each function in PostgreSQL, whose own types for these differ from bidbms's
FUNCTION_SQL = {
    "year": "CAST(EXTRACT(YEAR FROM {0}) AS bigint)",
    "month": "CAST(EXTRACT(MONTH FROM {0}) AS bigint)",
    "date_trunc": "CAST(date_trunc('{1}', {0}) AS date)",
}
PLACE_SQL = {"rank": "RANK", "previous": "LAG", "next": "LEAD"}
JOIN_WORDS = {"inner": "JOIN", "left": "LEFT JOIN", "full": "FULL OUTER JOIN"}


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _written(item: Any, ref_of: Callable[[str], str]) -> str:
    """A column or a function, with ref_of writing each column's name."""
    match item:
        case str():
            return ref_of(item)
        case Col(name):
            return ref_of(name)
        case Literal(value):
            return f"DATE '{value}'" if item.type == "date" else f"({value})"
        case Math(left, op, right):
            one, two = _written(left, ref_of), _written(right, ref_of)
            # PostgreSQL drops the fraction of an int divided by an int
            return f"(1. * {one} / {two})" if op == "/" else f"({one} {op} {two})"
        case Window():
            return _window_sql(item, ref_of)
    of = _written(item.of, ref_of)
    return FUNCTION_SQL[item.func].format(of, *item.arguments)


def _window_sql(item: Window, ref_of: Callable[[str], str]) -> str:
    of = "*" if item.of == "*" else _written(item.of, ref_of) if item.of else ""
    if item.func in PLACE_SQL:
        call = f"{PLACE_SQL[item.func]}({', '.join([of, *map(str, item.arguments)])})"
    else:
        call = _total_sql(item.func, of, *item.arguments)
    parts = []
    if item.per:
        parts.append(f"PARTITION BY {', '.join(_written(c, ref_of) for c in item.per)}")
    if item.order_by:
        columns = [_written(c, ref_of) for c, _, _ in item.order_by]
        parts.append(f"ORDER BY {_sorted_by(item.order_by, columns)}")
    return f"{call} OVER ({' '.join(parts)})"


def _tested(filters: Sequence[Filter]) -> list[Expression]:
    """Everything these filters read from a row, on either side."""
    found: dict[Expression, None] = {}
    for tested, _, value in conditions_in(filters):
        found[tested] = None
        if isinstance(value, (Col, Call, Math, Window)):
            found[value.name if isinstance(value, Col) else value] = None
    return list(found)


def _renamed(
    filters: Sequence[Filter], names: Mapping[Expression, str]
) -> tuple[Filter, ...]:
    """The filters, reading each thing they test by the name it has here."""

    def value(given: Any) -> Any:
        if isinstance(given, (Call, Math, Window)):
            return Col(names[given])
        return Col(names[given.name]) if isinstance(given, Col) else given

    return tuple(
        replace(each, filters=_renamed(each.filters, names))
        if isinstance(each, Group)
        else (names[each[0]], each[1], value(each[2]))
        for each in filters
    )


class _Selects:
    """A SELECT for each step, in one WITH, where each reads the one before. As
    subqueries they would nest deeper than an older SQLite can parse."""

    def __init__(self) -> None:
        self._selects: list[str] = []
        self._params: list[Any] = []

    @property
    def rows(self) -> str:
        """What the last one's rows are called."""
        return f"s{len(self._selects)}"

    def add(self, sql: str, params: Sequence[Any] = ()) -> None:
        self._selects.append(sql)
        self._params += params

    def add_cells(self, made: Sequence[tuple[str, Expression]]) -> None:
        """The same rows, with these cells beside those they have."""
        if made:
            cells = ", ".join(f"{_written(of, q)} AS {q(cell)}" for cell, of in made)
            self.add(f"SELECT *, {cells} FROM {self.rows}")

    def sql(self, listed: str, order: str = "") -> tuple[str, list[Any]]:
        steps = (f"s{i} AS ({text})" for i, text in enumerate(self._selects, 1))
        last = f"SELECT {listed} FROM {self.rows}{order}"
        return f"WITH {', '.join(steps)} {last}", self._params


def _grouped(
    rows: str,
    keys: Sequence[tuple[str, Expression]],
    totals: Sequence[tuple[str, Aggregate]],
) -> str:
    def total(of: Aggregate) -> str:
        ref = "*" if of.column == "*" else _written(of.column, q)
        return _total_sql(of.func, ref, of.fraction)

    cells = [f"{_written(key, q)} AS {q(cell)}" for cell, key in keys]
    cells += [f"{total(of)} AS {q(cell)}" for cell, of in totals]
    by = ", ".join(_written(key, q) for _, key in keys)
    grouped = f" GROUP BY {by}" if keys else ""
    return f"SELECT {', '.join(cells)} FROM {rows}{grouped}"


def _ordered(names: Names) -> str:
    if not names.order:
        return ""
    cells = (q(cell) for cell, _, _ in names.order)
    return f" ORDER BY {_sorted_by(names.order, cells)}"


def _total_sql(func: str, ref: str, fraction: Any = None) -> str:
    if func == "percentile":
        return f"percentile_cont({fraction}) WITHIN GROUP (ORDER BY {ref})"
    return f"COUNT(DISTINCT {ref})" if func == "count_distinct" else f"{func}({ref})"


def _type_name(value: Value) -> str:
    """The type a bare Python value has, for SQL an engine printed itself."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, datetime):
        return "instant"
    for name, python_type in PYTHON_TYPES.items():
        if isinstance(value, python_type):
            return name
    raise TypeError(f"Not a value: {value!r}")


def _sorted_by(order: Sequence[Order], columns: Iterable[str]) -> str:
    """These columns, each with its own direction and place for NULLs."""
    terms = zip(columns, order, strict=True)
    return ", ".join(f"{c} {way.upper()} NULLS {n.upper()}" for c, (_, way, n) in terms)


class SqlEngine(Engine):
    mark: ClassVar[str] = "?"
    type_names: ClassVar[dict[str, str]]
    table_suffix: ClassVar[str] = ""

    # What each system does its own way.

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        """Run one statement: its rows, and how many rows it changed."""
        raise NotImplementedError

    def together(self) -> Any:
        """A block whose statements all happen, or none does."""
        raise NotImplementedError

    def reset(self) -> None:
        raise NotImplementedError

    def to_db(self, value: Value, type_name: str) -> Any:
        return value

    def from_db(self, value: Any, type_name: str) -> Value:
        return value

    def like(self, ref: str, op: str) -> str:
        raise NotImplementedError

    def contains(self, ref: str, op: str) -> str:
        raise NotImplementedError

    def paging(self, limit: int | None, offset: int | None) -> str:
        out = "" if limit is None else f" LIMIT {limit}"
        return out if offset is None else f"{out} OFFSET {offset}"

    # The SQL, the same for both.

    def start(self, tables: Sequence[Table]) -> None:
        self.reset()
        for table in tables:
            parts = [
                f"{q(c.name)} {self.type_names[c.type]}"
                + ("" if c.nullable else " NOT NULL")
                for c in table.columns
            ]
            parts.append(f"PRIMARY KEY ({', '.join(map(q, table.primary_key))})")
            parts += [f"UNIQUE ({', '.join(map(q, u))})" for u in table.unique]
            parts += [
                f"FOREIGN KEY ({q(column)}) REFERENCES {q(parent)} ({q(key)}) "
                "ON DELETE RESTRICT ON UPDATE RESTRICT"
                for column, parent, key in table.foreign_keys
            ]
            body = ", ".join(parts)
            self.execute(f"CREATE TABLE {q(table.name)} ({body}){self.table_suffix}")

    def load(self, table: Table, rows: Sequence[Sequence[Value]]) -> None:
        sql = self._insert_sql(table.name, table.names)
        with self.together():
            for row in rows:
                params = [
                    self.to_db(v, c.type)
                    for v, c in zip(row, table.columns, strict=True)
                ]
                self.execute(sql, params)

    def _insert_sql(self, table: str, columns: Sequence[str]) -> str:
        marks = ", ".join(self.mark for _ in columns)
        return f"INSERT INTO {q(table)} ({', '.join(map(q, columns))}) VALUES ({marks})"

    def _ref(self, table: str, column: str, joined: bool) -> str:
        if not joined:
            return q(column)
        if "." in column:
            table, column = column.split(".", 1)
        return f"{q(table)}.{q(column)}"

    def _conditions(
        self,
        tables: Tables,
        keyword: str,
        filters: Sequence[Filter],
        ref_of: Callable[[str], str],
        kind_of: Callable[[Expression], str],
    ) -> tuple[str, list[Any]]:
        """A WHERE or HAVING clause and its parameters, or "" for no filters."""
        params: list[Any] = []

        def write(item: Filter) -> str:
            if isinstance(item, Group):
                word = " OR " if item.kind == "any_of" else " AND "
                return "(" + word.join(write(each) for each in item.filters) + ")"
            column, op, value = item
            ref = _written(column, ref_of)
            kind = kind_of(column)
            if isinstance(value, Read):
                inner, inner_params = self._read_sql(value, tables)
                params.extend(inner_params)
                return f"{ref} {op.upper()} ({inner})"
            if isinstance(value, Col):
                return f"{ref} {op.upper()} {ref_of(value.name)}"
            if isinstance(value, (Call, Math, Window)):
                return f"{ref} {op.upper()} {_written(value, ref_of)}"
            if op in SET_OPERATORS:
                if not value:
                    return "1 = 0" if op == "in" else "1 = 1"
                params.extend(self.to_db(v, kind) for v in value)
                return f"{ref} {op.upper()} ({', '.join(self.mark for _ in value)})"
            if op in ("is", "is not"):
                return f"{ref} {op.upper()} NULL"
            if op in ("like", "ilike"):
                params.append(value)
                return self.like(ref, op)
            if op in ("contains", "icontains"):
                params.append(value)
                return self.contains(ref, op)
            params.append(self.to_db(value, kind))
            return f"{ref} {op.upper()} {self.mark}"

        if not filters:
            return "", params
        return f" {keyword} " + " AND ".join(write(item) for item in filters), params

    def _where(
        self,
        tables: Tables,
        table: str,
        filters: Sequence[Filter],
        joined: bool = False,
    ) -> tuple[str, list[Any]]:
        return self._conditions(
            tables,
            "WHERE",
            filters,
            lambda column: self._ref(table, column, joined),
            kind_in(tables, table),
        )

    def _written_where(
        self, tables: Tables, step: Update | Delete
    ) -> tuple[str, list[Any]]:
        """The WHERE that picks the rows a write changes."""
        return self._where(tables, step.table, step.where)

    def _values(self, tables: Tables, table: str, values: dict) -> list[Any]:
        return [self.to_db(v, type_of(tables, table, c)) for c, v in values.items()]

    def do_insert(self, step: Insert, tables: Tables) -> Outcome:
        sql = self._insert_sql(step.table, list(step.values))
        self.execute(sql, self._values(tables, step.table, dict(step.values)))
        return Number(1)

    def do_insert_many(self, step: InsertMany, tables: Tables) -> Outcome:
        with self.together():
            for row in step.rows:
                sql = self._insert_sql(step.table, list(row))
                self.execute(sql, self._values(tables, step.table, dict(row)))
        return Number(len(step.rows))

    def do_upsert(self, step: Upsert, tables: Tables) -> Outcome:
        sets = ", ".join(
            f"{q(c)} = excluded.{q(c)}" for c in step.values if c not in step.key
        )
        sql = self._insert_sql(step.table, list(step.values))
        sql += f" ON CONFLICT ({', '.join(map(q, step.key))}) DO "
        sql += f"UPDATE SET {sets}" if sets else "NOTHING"
        self.execute(sql, self._values(tables, step.table, dict(step.values)))
        return Number(1)

    def do_update(self, step: Update, tables: Tables) -> Outcome:
        worked_out = {
            c: _written(v, q)
            for c, v in step.values.items()
            if isinstance(v, (Col, Call, Math))
        }
        sets = ", ".join(
            f"{q(c)} = {worked_out.get(c, self.mark)}" for c in step.values
        )
        where, params = self._written_where(tables, step)
        given = {c: v for c, v in step.values.items() if c not in worked_out}
        values = self._values(tables, step.table, given)
        sql = f"UPDATE {q(step.table)} SET {sets}{where}"
        return Number(self.execute(sql, [*values, *params])[1])

    def do_delete(self, step: Delete, tables: Tables) -> Outcome:
        where, params = self._written_where(tables, step)
        return Number(self.execute(f"DELETE FROM {q(step.table)}{where}", params)[1])

    def do_count(self, step: Count, tables: Tables) -> Outcome:
        where, params = self._where(tables, step.table, step.where)
        rows, _ = self.execute(f"SELECT COUNT(*) FROM {q(step.table)}{where}", params)
        return Number(rows[0][0])

    def do_query(self, step: Query, tables: Tables) -> Outcome:
        """Every step in a SELECT of its own, so that none can run out of turn. Its
        rows keep every cell there has been, each under its id."""
        scope = step.scope(tables)
        names, made = Names(scope, step.table), _Selects()
        made.add(*self._table_sql(step, step.table, scope, tables))
        for method, given in step.walk(names):
            rows = made.rows
            match method:
                case "where":
                    self._add_where(given, names, made, tables)
                case "select" | "order_by":
                    made.add_cells(given)
                case "group":
                    made.add(_grouped(rows, *given))
                case "page":
                    page = self.paging(given.get("limit"), given.get("offset"))
                    made.add(f"SELECT * FROM {rows}{_ordered(names)}{page}")
                case "limit_per":
                    n, per = given
                    split = f"PARTITION BY {', '.join(_written(c, q) for c in per)}"
                    number = f"ROW_NUMBER() OVER ({split}{_ordered(names)})"
                    cell = q(f"#{rows}")
                    made.add(f"SELECT *, {number} AS {cell} FROM {rows}")
                    made.add(f"SELECT * FROM {made.rows} WHERE {cell} <= {n}")
                case "join":
                    join, left, right = given
                    made.add(*self._table_sql(step, join.table, scope, tables))
                    joined = f"{rows} {JOIN_WORDS[join.kind]} {made.rows}"
                    made.add(f"SELECT * FROM {joined} ON {q(left)} = {q(right)}")
        if step.count:
            found, _ = self.execute(*made.sql("COUNT(*)"))
            return Number(found[0][0])
        cells = ", ".join(map(q, names.names.values()))
        found, _ = self.execute(*made.sql(cells, _ordered(names)))
        return self._rows(step.columns(tables), step.column_types(tables), found)

    def _table_sql(
        self, step: Query, table: str, scope: Tables, tables: Tables
    ) -> tuple[str, list[Any]]:
        """Every row of a table or of a named read, with its columns as cells."""
        params: list[Any] = []
        source, named = q(table), dict(step.named)
        if table in named:
            inner, params = self._read_sql(named[table], tables, as_table=True)
            source = f"({inner}) AS r"
        cells = (f"{q(c)} AS {q(f'{table}.{c}')}" for c in scope[table].names)
        return f"SELECT {', '.join(cells)} FROM {source}", params

    def _add_where(
        self, given: Filter, names: Names, made: _Selects, tables: Tables
    ) -> None:
        """The rows that match, once everything the filter tests is a cell."""
        kind_of = typed(names.types.__getitem__)
        tested = {item: f"#{made.rows}_{i}" for i, item in enumerate(_tested([given]))}
        kinds = {cell: kind_of(item) for item, cell in tested.items()}
        made.add_cells([(cell, item) for item, cell in tested.items()])
        filters = _renamed([given], tested)
        where, params = self._conditions(
            tables, "WHERE", filters, q, kinds.__getitem__
        )
        made.add(f"SELECT * FROM {made.rows}{where}", params)

    def _agg_sql(self, table: str, agg: Aggregate, joined: bool) -> str:
        if agg.column == "*":
            return "COUNT(*)"
        ref = _written(agg.column, lambda column: self._ref(table, column, joined))
        return _total_sql(agg.func, ref, agg.fraction)

    def do_read(self, step: Read, tables: Tables) -> Outcome:
        rows, _ = self.execute(*self._read_sql(step, tables))
        return self._rows(step.columns(tables), step.column_types(tables), rows)

    def _read_sql(
        self, step: Read, tables: Tables, *, as_table: bool = False
    ) -> tuple[str, list[Any]]:
        """A SELECT and its parameters. As a table, its columns drop their own
        table's name, so that the read around it can add this one's."""
        params: list[Any] = []
        named = dict(step.named)

        def source(name: str) -> str:
            if name not in named:
                return q(name)
            inner, inner_params = self._read_sql(named[name], outside, as_table=True)
            params.extend(inner_params)
            return f"({inner}) AS {q(name)}"

        def alias(column: str) -> str:
            return column.rpartition(".")[2] if as_table else column

        outside, tables = tables, step.scope(tables)
        joined = bool(step.joins)
        columns = step.columns(tables)
        made = self._named_exprs(step, joined)

        def expression(item: Expression) -> str:
            return _written(
                item, lambda name: made.get(name) or self._ref(step.table, name, joined)
            )

        given = step.spelled_out(outside)

        def answer(item: Expression) -> str:
            """A name the select gives comes before a column with that name."""
            return expression(rewritten(item, lambda name: given.get(name, name)))

        select = [f"{answer(c)} AS {q(alias(c))}" for c in columns]
        # keep and limit_per read the answers of a query, so what they need is in it
        nested = bool(step.limit_per or step.keep)
        if nested:
            select += self._numbered_by(step, answer)
        tested = {c: q(f"#keep{i}") for i, c in enumerate(_tested(step.keep))}
        for item, name in tested.items():
            select.append(f"{answer(item)} AS {name}")
        sql = f"SELECT {', '.join(select)} FROM {source(step.table)}"
        for join in step.joins:
            left, right = (self._ref(step.table, c, True) for c in join.on)
            word = JOIN_WORDS[join.kind]
            sql += f" {word} {source(join.table)} ON {left} = {right}"
        where, where_params = self._where(tables, step.table, step.where, joined)
        sql += where
        params += where_params
        if step.group_names:
            sql += f" GROUP BY {', '.join(map(expression, step.group_names))}"
        if step.having:
            having, having_params = self._conditions(
                tables,
                "HAVING",
                step.having,
                expression,
                typed(step.post_types(tables).__getitem__),
            )
            sql += having
            params += having_params
        answers = ", ".join(q(alias(c)) for c in columns)
        if step.keep:
            keep, keep_params = self._kept(step, tables, tested)
            chosen = "*" if step.limit_per else answers
            sql = f"SELECT {chosen} FROM ({sql}) AS worked_out{keep}"
            params += keep_params
        if step.limit_per:
            sql = f"SELECT *, {self._number(step)} AS {q('#')} FROM ({sql}) AS answered"
            sql = f"SELECT {answers} FROM ({sql}) AS numbered"
            sql += f" WHERE {q('#')} <= {step.limit_per[0]}"
        if step.order_by:
            sorts = [c for c, _, _ in step.order_by]
            names = [q(c) if c in columns else answer(c) for c in sorts]
            if nested:
                names = [q(f"#{i}") for i in range(len(names))]
            sql += " ORDER BY " + _sorted_by(step.order_by, names)
        return sql + self.paging(step.limit, step.offset), params

    def _named_exprs(self, step: Read, joined: bool) -> dict[str, str]:
        """What each name the read makes up stands for."""
        keys = {
            key.name: _written(key.call, lambda c: self._ref(step.table, c, joined))
            for key in step.group_by
            if isinstance(key, Named)
        }
        aggs = {a.alias: self._agg_sql(step.table, a, joined) for a in step.aggregates}
        return keys | aggs

    def _kept(
        self, step: Read, tables: Tables, tested: Mapping[Expression, str]
    ) -> tuple[str, list[Any]]:
        """The WHERE that keep is, on the names the query inside it answers with."""
        kind = step.kind_of(tables)
        kinds = {name: kind(item) for item, name in tested.items()}
        return self._conditions(
            tables, "WHERE", _renamed(step.keep, tested), str, kinds.__getitem__
        )

    @staticmethod
    def _numbered_by(step: Read, expression: Callable[[Expression], str]) -> list[str]:
        """What limit_per groups by and the read sorts by, each under its own name."""
        sorts = [expression(c) for c, _, _ in step.order_by]
        per = map(expression, step.limit_per[1] if step.limit_per else ())
        named = [f"{sort} AS {q(f'#{i}')}" for i, sort in enumerate(sorts)]
        return named + [f"{each} AS {q(f'#per{i}')}" for i, each in enumerate(per)]

    @staticmethod
    def _number(step: Read) -> str:
        """Each row's number, for limit_per to keep the first of."""
        assert step.limit_per is not None
        per = ", ".join(q(f"#per{i}") for i in range(len(step.limit_per[1])))
        sorts = [q(f"#{i}") for i in range(len(step.order_by))]
        order = _sorted_by(step.order_by, sorts)
        return f"ROW_NUMBER() OVER (PARTITION BY {per} ORDER BY {order})"

    def _rows(self, columns: tuple, types: tuple, rows: list) -> Rows:
        answer = tuple(
            tuple(self.from_db(v, t) for v, t in zip(row, types, strict=True))
            for row in rows
        )
        return Rows(tuple(columns), tuple(types), answer)

    def run_printed(
        self, sql: str, params: Sequence[Value], columns: tuple, types: tuple
    ) -> Outcome:
        """Run SQL another engine printed, with ? for each value."""
        if self.mark != "?":
            sql = sql.replace("%", "%%").replace("?", self.mark)
        given = [
            self.to_db(v, _type_name(v)) if v is not None else None for v in params
        ]
        try:
            rows, _ = self.execute(sql, given)
        except Exception as exc:
            why = self.refusal(exc)
            return Refused(why) if why else Crashed(f"{type(exc).__name__}: {exc}")
        if not columns:
            return Number(rows[0][0])
        return self._rows(columns, types, rows)


class Sqlite(SqlEngine):
    """SQLite, in memory, with STRICT tables so a column keeps its type.

    It has no decimal type and its LIKE ignores case, so it leaves those out.
    """

    name = "sqlite"
    table_suffix = " STRICT"
    type_names: ClassVar[dict[str, str]] = {
        "int": "INTEGER",
        "text": "TEXT",
        "bool": "INTEGER",
        "float": "REAL",
        "date": "TEXT",
        "instant": "TEXT",
    }

    def __init__(self) -> None:
        self.db = self._connect()

    def _written_where(
        self, tables: Tables, step: Update | Delete
    ) -> tuple[str, list[Any]]:
        """Every row is picked before any changes. SQLite 3.40 can run a subquery
        partway through a delete, when some of the rows it reads are gone."""
        where, params = self._where(tables, step.table, step.where)
        rows = f"SELECT rowid FROM {q(step.table)}{where}"
        return f" WHERE rowid IN ({rows})", params

    @staticmethod
    def _connect() -> sqlite3.Connection:
        db = sqlite3.connect(":memory:", isolation_level=None)
        # SQLite checks foreign keys only on a connection that asks for it
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def version(self) -> str:
        return sqlite3.sqlite_version

    def features(self) -> frozenset[str]:
        return SQL_FEATURES | {f"type.{name}" for name in self.type_names}

    def reset(self) -> None:
        self.db.close()
        self.db = self._connect()

    def close(self) -> None:
        self.db.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        found = self.db.execute(sql, tuple(params))
        return found.fetchall(), found.rowcount

    @contextmanager
    def together(self) -> Iterator[None]:
        self.db.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def paging(self, limit: int | None, offset: int | None) -> str:
        # SQLite takes an OFFSET only after a LIMIT, and -1 means no limit
        return super().paging(
            -1 if limit is None and offset is not None else limit, offset
        )

    def to_db(self, value: Value, type_name: str) -> Any:
        if value is None:
            return None
        if type_name == "bool":
            return int(value)
        if type_name == "date":
            return value.isoformat()
        if type_name == "instant":
            # one fixed width, so the text sorts the way the instants do
            utc = value.astimezone(UTC).isoformat(timespec="microseconds")
            return utc.replace("+00:00", "Z")
        return value

    def from_db(self, value: Any, type_name: str) -> Value:
        if value is None:
            return None
        if type_name == "bool":
            return bool(value)
        if type_name == "date":
            return date.fromisoformat(value)
        if type_name == "instant":
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    def refusal(self, exc: Exception) -> str | None:
        if not isinstance(exc, sqlite3.IntegrityError):
            return None
        text = str(exc)
        if "UNIQUE constraint failed" in text:
            return "duplicate_key"
        if "NOT NULL constraint failed" in text:
            return "null_not_allowed"
        if "FOREIGN KEY constraint failed" in text:
            return "foreign_key"
        return "wrong_type" if "cannot store" in text else "integrity"


# The throwaway server bench/README.md starts, reached through its socket.
DEFAULT_DSN = "host=/tmp/bidbms-bench-pg port=5434 user=postgres dbname=postgres"
SQLSTATES = {
    "23505": "duplicate_key",
    "23502": "null_not_allowed",
    "23503": "foreign_key",
    "23001": "foreign_key",  # what RESTRICT raises from PostgreSQL 18
    "22P02": "wrong_type",
    "42804": "wrong_type",
}


class Postgres(SqlEngine):
    """PostgreSQL through psycopg, in a schema of its own that each case empties.

    The pg_c_utf8 collation, new in version 17, sorts text as Python does."""

    name = "postgresql"
    mark = "%s"
    type_names: ClassVar[dict[str, str]] = {
        "int": "bigint",
        "text": "text COLLATE pg_c_utf8",
        "bool": "boolean",
        "float": "double precision",
        "decimal": "numeric",
        "date": "date",
        "instant": "timestamptz",
    }

    def __init__(self, dsn: str | None = None) -> None:
        try:
            import psycopg
        except ImportError as exc:
            raise Unavailable("psycopg is not installed") from exc
        self.psycopg = psycopg
        dsn = dsn or os.environ.get("BIDBMS_POSTGRES_DSN") or DEFAULT_DSN
        try:
            # The next case reuses table names, which breaks a prepared statement.
            self.db = psycopg.connect(dsn, autocommit=True, prepare_threshold=None)
        except psycopg.OperationalError as exc:
            # the reason can hold the address, which may be private: leave it out
            raise Unavailable("no PostgreSQL server answered") from exc
        if self.db.info.server_version < 170000:
            self.db.close()
            raise Unavailable("PostgreSQL is older than version 17")
        self.db.execute("SET TIME ZONE 'UTC'")

    def version(self) -> str:
        return self.db.execute("SHOW server_version").fetchone()[0].split()[0]

    def features(self) -> frozenset[str]:
        types = {f"type.{name}" for name in self.type_names}
        only_here = {
            "where.like",
            "where.contains",
            "function",
            "arithmetic",
            "update.from_row",
            "aggregate.percentile",
        }
        return SQL_FEATURES | types | only_here

    def reset(self) -> None:
        self.db.execute("DROP SCHEMA IF EXISTS conformance CASCADE")
        self.db.execute("CREATE SCHEMA conformance")
        self.db.execute("SET search_path TO conformance")

    def close(self) -> None:
        self.db.close()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> tuple[list, int]:
        found = self.db.execute(sql, tuple(params))
        return (found.fetchall() if found.description else []), found.rowcount

    def together(self) -> Any:
        return self.db.transaction()

    def like(self, ref: str, op: str) -> str:
        return f"{ref} {op.upper()} {self.mark} ESCAPE ''"

    def contains(self, ref: str, op: str) -> str:
        if op == "icontains":
            return f"strpos(lower({ref}), lower({self.mark}::text)) > 0"
        return f"strpos({ref}, {self.mark}::text) > 0"

    def to_db(self, value: Value, type_name: str) -> Any:
        if type_name == "decimal" and value is not None:
            return Decimal(value)
        return value

    def from_db(self, value: Any, type_name: str) -> Value:
        # percentile_cont answers in floats, of which 15 digits are sure
        if type_name == "decimal" and isinstance(value, float):
            return Decimal(format(value, ".15g"))
        return super().from_db(value, type_name)

    def refusal(self, exc: Exception) -> str | None:
        if isinstance(exc, self.psycopg.DataError) and exc.sqlstate is None:
            return "bad_value"  # psycopg refused the value before sending it
        state = getattr(exc, "sqlstate", None)
        if state is None:
            return None
        if state in SQLSTATES:
            return SQLSTATES[state]
        return "bad_value" if state.startswith("22") else None
