"""The shapes the suite is made of: a table, a step, a case and an outcome.

A case is data, so it can exist before an engine can run it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar

Value = int | str | bool | float | Decimal | date | datetime | None
# column, operator, and a value: a tuple for in and not in, a Col, or a Read
Condition = tuple["Expression", str, Any]
# the column or the function, "asc" or "desc", NULLs "first" or "last"
Order = tuple["Expression", str, str]

PYTHON_TYPES: dict[str, type] = {
    "int": int,
    "text": str,
    "bool": bool,
    "float": float,
    "decimal": Decimal,
    "date": date,
    "instant": datetime,
}
OPERATORS = {
    "=": "where",
    "!=": "where",
    "<": "where",
    "<=": "where",
    ">": "where",
    ">=": "where",
    "in": "where.in",
    "not in": "where.in",
    "like": "where.like",
    "ilike": "where.like",
    "contains": "where.contains",
    "icontains": "where.contains",
    "is": "null",
    "is not": "null",
    "is distinct from": "where.distinct",
    "is not distinct from": "where.distinct",
}
SET_OPERATORS = ("in", "not in")
FUNCTIONS = {"year": "int", "month": "int", "date_trunc": "date"}  # what each gives
MATH = ("+", "-", "*", "/")
# what each gives, and None for the type of the column it reads
WINDOW_FUNCTIONS = {"rank": "int", "previous": None, "next": None}


@dataclass(frozen=True)
class Call:
    """A function of a column or of another call, with its other arguments."""

    func: str
    of: Expression
    arguments: tuple[str, ...] = ()


@dataclass(frozen=True)
class Literal:
    """A value in arithmetic, where a string would be a column."""

    value: Value

    @property
    def type(self) -> str:
        """The type whose Python value it is."""
        [name] = (n for n, t in PYTHON_TYPES.items() if type(self.value) is t)
        return name


@dataclass(frozen=True)
class Math:
    """Two columns, functions or values with + - * or / between them."""

    left: Expression | Literal
    op: str
    right: Expression | Literal


@dataclass(frozen=True)
class Window:
    """A window function, or an aggregate over a window. Its order is written out
    whole, as the one of a read is."""

    func: str
    of: Expression | None = None
    arguments: tuple[int | str, ...] = ()  # rows for previous, or percentile's fraction
    per: tuple[Expression, ...] = ()
    order_by: tuple[Order, ...] = ()


# what can stand where a column does
Expression = str | Call | Math | Window
EXPRESSIONS = Call | Math | Window


@dataclass(frozen=True)
class Named:
    """A function in a select or a group_by, under the name it answers with."""

    name: str
    call: Expression


def expression_json(item: Expression | Literal) -> Any:
    """A column's name, a function as [function, column, *arguments], arithmetic
    as [left, op, right], or a window as {"window": function, "per", "order_by"}."""
    if isinstance(item, str):
        return item
    if isinstance(item, Literal):
        shown = encode(item.value, item.type)
        return shown if item.type == "int" else {item.type: shown}
    if isinstance(item, Math):
        return [expression_json(item.left), item.op, expression_json(item.right)]
    if isinstance(item, Window):
        of = () if item.of is None else (expression_json(item.of),)
        out: dict[str, Any] = {"window": [item.func, *of, *item.arguments]}
        if item.per:
            out["per"] = [expression_json(each) for each in item.per]
        if item.order_by:
            out["order_by"] = _order_json(item.order_by)
        return out
    return [item.func, expression_json(item.of), *item.arguments]


def _order_json(order: tuple[Order, ...]) -> list[Any]:
    return [[expression_json(c), *way] for c, *way in order]


def _order_from(raw: Sequence[Any]) -> tuple[Order, ...]:
    """Each column with its direction and NULLs, filled in where left out."""
    return tuple(
        (
            expression_from(o[0]),
            o[1] if len(o) > 1 else "asc",
            o[2] if len(o) > 2 else "last",
        )
        for o in raw
    )


def _operand_from(raw: Any) -> Expression | Literal:
    if type(raw) is int:
        return Literal(raw)
    if isinstance(raw, dict) and "window" not in raw:
        ((kind, value),) = raw.items()
        return Literal(decode(value, kind))
    return expression_from(raw)


def expression_from(raw: Any) -> Expression:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        func, *rest = raw["window"]
        if func not in WINDOW_FUNCTIONS and func not in AGG_FUNCS:
            raise ValueError(f"Not a window function: {func}")
        return Window(
            func,
            expression_from(rest[0]) if rest else None,
            tuple(rest[1:]),
            tuple(map(expression_from, raw.get("per", ()))),
            _order_from(raw.get("order_by", ())),
        )
    if len(raw) == 3 and raw[1] in MATH:
        return Math(_operand_from(raw[0]), raw[1], _operand_from(raw[2]))
    func, of, *arguments = raw
    if func not in FUNCTIONS:
        raise ValueError(f"Unknown function: {func}")
    return Call(func, expression_from(of), tuple(arguments))


def _item_json(item: str | Named) -> Any:
    if isinstance(item, str):
        return item
    return {item.name: expression_json(item.call)}


def _item_from(raw: Any) -> str | Named:
    if isinstance(raw, str):
        return raw
    ((name, spec),) = raw.items()
    return Named(name, expression_from(spec))


def _name(item: str | Named) -> str:
    return item if isinstance(item, str) else item.name


def _math_type(op: str, left: str, right: str) -> str:
    """The type two types give: dates count days, and an int divided is a decimal."""
    if "date" in (left, right):
        return "int" if left == right else "date"
    if left == right == "int" and op != "/":
        return "int"
    return "float" if left == "float" else "decimal"


def total_type(func: str, kind: str) -> str:
    """Counts are int. SUM and AVG are float for a float column and decimal for
    an int or decimal one, as in PostgreSQL. MIN and MAX keep the column's type."""
    if func in ("count", "count_distinct"):
        return "int"
    if func in ("sum", "avg", "percentile") and kind != "float":
        return "decimal"
    return kind


def typed(kind_of: Callable[[str], str]) -> Callable[[Expression], str]:
    """The type of a column or a function, from what gives a column's type."""

    def kind(item: Expression | Literal) -> str:
        match item:
            case str():
                return kind_of(item)
            case Literal():
                return item.type
            case Math(left, op, right):
                return _math_type(op, kind(left), kind(right))
            case Window(func, of):
                own = "int" if of in (None, "*") else kind(of)
                if func in WINDOW_FUNCTIONS:
                    return WINDOW_FUNCTIONS[func] or own
                return total_type(func, own)
        return FUNCTIONS[item.func]

    return kind


def _parts(item: Any) -> Iterator[Any]:
    """An expression, and every one inside it."""
    yield item
    inside: tuple[Any, ...] = ()
    if isinstance(item, Call):
        inside = (item.of,)
    elif isinstance(item, Math):
        inside = (item.left, item.right)
    elif isinstance(item, Window):
        inside = (item.of, *item.per, *(c for c, _, _ in item.order_by))
    for each in inside:
        yield from _parts(each)


def rewritten(item: Any, change: Callable[[str], Expression]) -> Any:
    """An expression, with change() made to each column it reads."""
    match item:
        case str():
            return change(item) if item != "*" else item
        case Call():
            return replace(item, of=rewritten(item.of, change))
        case Math(left, _, right):
            sides = (rewritten(left, change), rewritten(right, change))
            return replace(item, left=sides[0], right=sides[1])
        case Window():
            return replace(
                item,
                of=rewritten(item.of, change),
                per=tuple(rewritten(each, change) for each in item.per),
                order_by=tuple((rewritten(c, change), *w) for c, *w in item.order_by),
            )
    return item


def windows_in(items: Sequence[Any]) -> Iterator[Window]:
    """Every window function in these, inside a name in a select or not."""
    for item in items:
        inside = _parts(item.call if isinstance(item, Named) else item)
        yield from (part for part in inside if isinstance(part, Window))


def columns_read(filters: Sequence[Filter]) -> list[str]:
    """Every column that these filters read, each once."""
    found: list[str] = []
    for tested, _, value in conditions_in(filters):
        other = value.name if isinstance(value, Col) else value
        read = (tested, other) if isinstance(value, Col | EXPRESSIONS) else (tested,)
        found += [c for item in read for c in _parts(item) if isinstance(c, str)]
    return [column for column in dict.fromkeys(found) if column != "*"]


def _expression_needs(*items: Any) -> set[str]:
    """The features these expressions need."""
    kinds = {Call: "function", Math: "arithmetic", Window: "window"}
    parts = [part for item in items for part in _parts(item)]
    needs = {kinds[type(part)] for part in parts if type(part) in kinds}
    literals = (part for part in parts if isinstance(part, Literal))
    if any(isinstance(part, Window) and part.func == "percentile" for part in parts):
        needs.add("aggregate.percentile")
    return needs | {f"type.{literal.type}" for literal in literals}


@dataclass(frozen=True)
class Col:
    """Another column of the same row, as what a filter compares with."""

    name: str


@dataclass(frozen=True)
class Group:
    """Filters of which any one, or every one, must match."""

    kind: str  # any_of or all_of
    filters: tuple[Filter, ...]


Filter = Condition | Group


def conditions_in(filters: Sequence[Filter]) -> Iterator[Condition]:
    """Every condition in the filters, those inside groups too."""
    for item in filters:
        if isinstance(item, Group):
            yield from conditions_in(item.filters)
        else:
            yield item


def encode(value: Value, type_name: str) -> Any:
    """A value as JSON holds it."""
    if value is None:
        return None
    if type_name == "decimal":
        return str(value)
    if type_name == "date":
        return value.isoformat()
    if type_name == "instant":
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return value


def decode(raw: Any, type_name: str) -> Value:
    """A value read back from JSON, as its type's Python value."""
    if raw is None:
        return None
    if type_name == "decimal":
        return Decimal(raw)
    if type_name == "date":
        return date.fromisoformat(raw)
    if type_name == "instant":
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if type_name == "float" and type(raw) is int:
        return float(raw)
    if type(raw) is not PYTHON_TYPES[type_name]:
        raise ValueError(f"{raw!r} is not a value of type {type_name}")
    return raw


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool = False


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    primary_key: tuple[str, ...]
    unique: tuple[tuple[str, ...], ...] = ()
    # column, the table it points to, and that table's primary key column
    foreign_keys: tuple[tuple[str, str, str], ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def type_of(self, column: str) -> str:
        for c in self.columns:
            if c.name == column:
                return c.type
        raise ValueError(f"Table {self.name} has no column {column}")

    def to_json(self) -> dict[str, Any]:
        columns = []
        for c in self.columns:
            col: dict[str, Any] = {"name": c.name, "type": c.type}
            if c.nullable:
                col["nullable"] = True
            columns.append(col)
        out: dict[str, Any] = {
            "name": self.name,
            "primary_key": list(self.primary_key),
            "columns": columns,
        }
        if self.unique:
            out["unique"] = [list(u) for u in self.unique]
        if self.foreign_keys:
            out["foreign_keys"] = {c: [t, k] for c, t, k in self.foreign_keys}
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> Table:
        columns = tuple(
            Column(c["name"], c["type"], bool(c.get("nullable", False)))
            for c in raw["columns"]
        )
        for c in columns:
            if c.type not in PYTHON_TYPES:
                raise ValueError(f"{raw['name']}.{c.name}: unknown type {c.type}")
        return cls(
            raw["name"],
            columns,
            tuple(raw["primary_key"]),
            tuple(tuple(u) for u in raw.get("unique", ())),
            tuple((c, t, k) for c, (t, k) in raw.get("foreign_keys", {}).items()),
        )


Tables = Mapping[str, Table]


def check_foreign_keys(tables: tuple[Table, ...]) -> None:
    """A foreign key points at the primary key of a table listed before it.

    Listed before, so that tables are made and loaded parents first.
    """
    seen: dict[str, Table] = {}
    for table in tables:
        for column, parent, key in table.foreign_keys:
            where = f"{table.name}.{column}"
            if parent not in seen:
                raise ValueError(f"{where} points at {parent}, not listed before it")
            if seen[parent].primary_key != (key,):
                raise ValueError(f"{where} must point at {parent}'s primary key")
            if table.type_of(column) != seen[parent].type_of(key):
                raise ValueError(f"{where} and {parent}.{key} differ in type")
        seen[table.name] = table


def type_of(tables: Tables, table: str, column: str) -> str:
    """A column's type, by its bare name or as table.column."""
    if "." in column:
        table, column = column.split(".", 1)
    return tables[table].type_of(column)


def kind_in(tables: Tables, table: str) -> Callable[[Expression], str]:
    """How a filter on a table's rows finds a column's type: by its bare
    name, or as table.column in a join."""
    return typed(lambda column: type_of(tables, table, column))


def _value_json(tables: Tables, kind: str, value: Any) -> Any:
    """What a filter compares with, as JSON: a decimal beside an int column is
    text, and an int beside a decimal one is a number."""
    if isinstance(value, Read):
        return {"query": value.body(tables)}
    if isinstance(value, Col):
        return {"col": value.name}
    if isinstance(value, (Call, Math, Window)):
        return {"call": expression_json(value)}
    if isinstance(value, tuple):
        return [_value_json(tables, kind, each) for each in value]
    if type(value) is int and kind == "decimal":
        return value
    return encode(value, "decimal" if isinstance(value, Decimal) else kind)


def _value_from(tables: Tables, kind: str, raw: Any) -> Any:
    if isinstance(raw, dict):
        ((form, body),) = raw.items()
        if form == "query":
            return Read.read(body, tables)
        return Col(body) if form == "col" else expression_from(body)
    if isinstance(raw, list):
        return tuple(_value_from(tables, kind, each) for each in raw)
    if type(raw) is int and kind == "decimal":
        return raw
    return decode(raw, "decimal" if isinstance(raw, str) and kind == "int" else kind)


def _filters_json(
    tables: Tables, kind_of: Callable[[Expression], str], filters: tuple[Filter, ...]
) -> list:
    """Filters as JSON, each value written by its column's type."""
    out: list[Any] = []
    for item in filters:
        if isinstance(item, Group):
            out.append({item.kind: _filters_json(tables, kind_of, item.filters)})
            continue
        column, op, value = item
        shown = _value_json(tables, kind_of(column), value)
        out.append([expression_json(column), op, shown])
    return out


def _filters_from(
    tables: Tables, kind_of: Callable[[Expression], str], raw: list
) -> tuple[Filter, ...]:
    """Filters read from JSON, each value read by its column's type."""
    out: list[Filter] = []
    for item in raw:
        if isinstance(item, dict):
            ((group, members),) = item.items()
            if group not in ("any_of", "all_of"):
                raise ValueError(f"Unknown group {group!r}")
            out.append(Group(group, _filters_from(tables, kind_of, members)))
            continue
        given, op, value = item
        column = expression_from(given)
        if op not in OPERATORS:
            raise ValueError(f"Unknown operator {op!r}")
        if op in ("is", "is not") and value is not None:
            raise ValueError(f"{op!r} takes only null")
        out.append((column, op, _value_from(tables, kind_of(column), value)))
    return tuple(out)


def _where_json(tables: Tables, table: str, filters: tuple[Filter, ...]) -> list:
    return _filters_json(tables, kind_in(tables, table), filters)


def _where_from(tables: Tables, table: str, raw: Mapping[str, Any]) -> tuple:
    return _filters_from(tables, kind_in(tables, table), raw.get("where", []))


def _filter_needs(filters: tuple[Filter, ...]) -> set[str]:
    needs: set[str] = set()
    if any(isinstance(item, Group) for item in filters):
        needs.add("where.any_of")
    for column, op, value in conditions_in(filters):
        needs.add(OPERATORS[op])
        needs |= _expression_needs(column, value)
        if isinstance(value, Read):
            needs |= {"where.subquery"} | value.needs()
            continue
        if isinstance(value, Col):
            needs.add("where.col")
            continue
        if isinstance(value, (Call, Math, Window)):
            continue
        values = value if op in SET_OPERATORS else (value,)
        if any(isinstance(v, Decimal) for v in values):
            needs.add("type.decimal")
        if any(v is None for v in values):
            needs.add("null")
    return needs


def _values_json(tables: Tables, table: str, values: Mapping[str, Any]) -> dict:
    def shown(column: str, value: Any) -> Any:
        if isinstance(value, Col):
            return {"col": value.name}
        if isinstance(value, (Call, Math)):
            return {"call": expression_json(value)}
        return encode(value, type_of(tables, table, column))

    return {c: shown(c, v) for c, v in values.items()}


def _values_from(tables: Tables, table: str, raw: Mapping[str, Any]) -> dict:
    def value(column: str, given: Any) -> Any:
        if not isinstance(given, dict):
            return decode(given, type_of(tables, table, column))
        ((form, body),) = given.items()
        return Col(body) if form == "col" else expression_from(body)

    return {c: value(c, v) for c, v in raw.items()}


class Step:
    """One thing asked of an engine. A new kind of step is a new subclass."""

    kind: ClassVar[str]
    writes: ClassVar[bool] = False
    kinds: ClassVar[dict[str, type[Step]]] = {}
    table: str

    def __init_subclass__(cls) -> None:
        Step.kinds[cls.kind] = cls

    def needs(self) -> set[str]:
        raise NotImplementedError

    def body(self, tables: Tables) -> dict[str, Any]:
        raise NotImplementedError

    def to_json(self, tables: Tables) -> dict[str, Any]:
        return {self.kind: self.body(tables)}

    @staticmethod
    def from_json(raw: Mapping[str, Any], tables: Tables) -> Step:
        ((kind, body),) = raw.items()
        if kind not in Step.kinds:
            raise ValueError(f"Unknown kind of step: {kind}")
        return Step.kinds[kind].read(body, tables)


@dataclass(frozen=True)
class Insert(Step):
    kind: ClassVar[str] = "insert"
    writes: ClassVar[bool] = True
    table: str
    values: Mapping[str, Value]

    def needs(self) -> set[str]:
        return {"insert"} | ({"null"} if None in self.values.values() else set())

    def body(self, tables: Tables) -> dict[str, Any]:
        values = _values_json(tables, self.table, self.values)
        return {"table": self.table, "values": values}

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Insert:
        return cls(raw["table"], _values_from(tables, raw["table"], raw["values"]))


@dataclass(frozen=True)
class InsertMany(Step):
    """Several rows in one call: all of them are written, or none is."""

    kind: ClassVar[str] = "insert_many"
    writes: ClassVar[bool] = True
    table: str
    rows: tuple[Mapping[str, Value], ...]

    def needs(self) -> set[str]:
        nulls = any(None in row.values() for row in self.rows)
        return {"insert_many"} | ({"null"} if nulls else set())

    def body(self, tables: Tables) -> dict[str, Any]:
        rows = [_values_json(tables, self.table, row) for row in self.rows]
        return {"table": self.table, "rows": rows}

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> InsertMany:
        table = raw["table"]
        return cls(table, tuple(_values_from(tables, table, r) for r in raw["rows"]))


@dataclass(frozen=True)
class Upsert(Step):
    """Update the row that has these values in its key, or insert it."""

    kind: ClassVar[str] = "upsert"
    writes: ClassVar[bool] = True
    table: str
    key: tuple[str, ...]
    values: Mapping[str, Value]

    def needs(self) -> set[str]:
        return {"upsert"} | ({"null"} if None in self.values.values() else set())

    def body(self, tables: Tables) -> dict[str, Any]:
        values = _values_json(tables, self.table, self.values)
        return {"table": self.table, "key": list(self.key), "values": values}

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Upsert:
        table = raw["table"]
        return cls(table, tuple(raw["key"]), _values_from(tables, table, raw["values"]))


@dataclass(frozen=True)
class Update(Step):
    """Set values on the rows the filters match; with no filter, on every row.
    A value can be worked out from the row, as {"call": ["pages", "+", 1]}."""

    kind: ClassVar[str] = "update"
    writes: ClassVar[bool] = True
    table: str
    values: Mapping[str, Value | Col | Expression]
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        nulls = {"null"} if None in self.values.values() else set()
        needs = {"update"} | nulls | _filter_needs(self.where)
        if any(isinstance(v, (Col, Call, Math)) for v in self.values.values()):
            needs.add("update.from_row")
        return needs | _expression_needs(*self.values.values())

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {
            "table": self.table,
            "values": _values_json(tables, self.table, self.values),
        }
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Update:
        table = raw["table"]
        return cls(
            table,
            _values_from(tables, table, raw["values"]),
            _where_from(tables, table, raw),
        )


@dataclass(frozen=True)
class Delete(Step):
    """Delete the rows the filters match; with no filter, every row."""

    kind: ClassVar[str] = "delete"
    writes: ClassVar[bool] = True
    table: str
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        return {"delete"} | _filter_needs(self.where)

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Delete:
        table = raw["table"]
        return cls(table, _where_from(tables, table, raw))


JOIN_KINDS = ("inner", "left", "full")
AGG_FUNCS = ("count", "count_distinct", "sum", "avg", "min", "max", "percentile")


@dataclass(frozen=True)
class Aggregate:
    """One named aggregate expression in a read step."""

    alias: str
    func: str
    column: Expression
    fraction: str | None = None  # how far along, for percentile

    def output_type(self, tables: Tables, table: str) -> str:
        kind = "int" if self.column == "*" else kind_in(tables, table)(self.column)
        return total_type(self.func, kind)

    def to_json(self) -> list[Any]:
        column = expression_json(self.column)
        return [self.func, column, *([self.fraction] if self.fraction else [])]

    @classmethod
    def from_json(cls, alias: str, raw: Sequence[Any]) -> Aggregate:
        func, column, *fraction = raw
        if func not in AGG_FUNCS or bool(fraction) != (func == "percentile"):
            raise ValueError(f"Not an aggregate: {raw}")
        return cls(alias, func, expression_from(column), *fraction)


@dataclass(frozen=True)
class Join:
    """One more table in a read, matched where two columns are equal."""

    table: str
    on: tuple[str, str]
    kind: str = "inner"

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table, "on": list(self.on)}
        if self.kind != "inner":
            out["kind"] = self.kind
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> Join:
        kind = raw.get("kind", "inner")
        if kind not in JOIN_KINDS:
            raise ValueError(f"Unknown kind of join: {kind}")
        left, right = raw["on"]
        return cls(raw["table"], (left, right), kind)


@dataclass(frozen=True)
class Read(Step):
    """Rows of a table, or of tables joined, as the API's query reads them.

    In a join, columns are named table.column. A read in named is a table here."""

    kind: ClassVar[str] = "read"
    table: str
    select: tuple[str | Named, ...] = ("*",)
    where: tuple[Filter, ...] = ()
    order_by: tuple[Order, ...] = ()
    limit: int | None = None
    offset: int | None = None
    joins: tuple[Join, ...] = ()
    group_by: tuple[str | Named, ...] = ()
    aggregates: tuple[Aggregate, ...] = ()
    having: tuple[Filter, ...] = ()
    named: tuple[tuple[str, Read], ...] = ()
    limit_per: tuple[int, tuple[Expression, ...]] | None = None
    keep: tuple[Filter, ...] = ()

    @property
    def group_names(self) -> tuple[str, ...]:
        return tuple(map(_name, self.group_by))

    def _expressions(self) -> Iterator[Expression]:
        """Everything it reads or works out, outside its filters."""
        used = (
            *self.select,
            *self.group_by,
            *(agg.column for agg in self.aggregates),
            *(column for column, _, _ in self.order_by),
            *(self.limit_per[1] if self.limit_per else ()),
        )
        return (each.call if isinstance(each, Named) else each for each in used)

    def scope(self, tables: Tables) -> Tables:
        """The tables it can read: the case's, and its own named reads."""
        named = {name: read.as_table(name, tables) for name, read in self.named}
        return {**tables, **named}

    def as_table(self, name: str, tables: Tables) -> Table:
        """The table its answer is to a read that names it. A column drops its
        own table's name, as in SQL, and every column together is the key."""
        names = map(bare, self.columns(tables))
        types = self.column_types(tables)
        columns = tuple(Column(c, t) for c, t in zip(names, types, strict=True))
        return Table(name, columns, tuple(c.name for c in columns))

    def needs(self) -> set[str]:
        needs = {"read"} | _filter_needs((*self.where, *self.having, *self.keep))
        for _, read in self.named:
            needs |= {"read.from_query"} | read.needs()
        if self.order_by:
            needs.add("order_by")
        if any(nulls != "last" for _, _, nulls in self.order_by):
            needs.add("order_by.nulls")
        if self.limit is not None or self.offset is not None:
            needs.add("limit")
        if self.joins:
            needs.add("join")
        if any(j.kind == "left" for j in self.joins):
            # a row with no match answers with NULLs
            needs.update(("join.left", "null"))
        if any(j.kind == "full" for j in self.joins):
            needs.update(("join.full", "null"))
        if self.limit_per:
            needs.add("limit.per")
        if self.group_by:
            needs.add("group_by")
        needs |= _expression_needs(*self._expressions())
        if any(
            isinstance(item, Named) and isinstance(item.call, str)
            for item in (*self.select, *self.group_by)
        ):
            needs.add("select.as")
        if self.aggregates:
            needs.add("aggregate")
        if any(a.func == "percentile" for a in self.aggregates):
            needs.add("aggregate.percentile")
        if self.having:
            needs.add("having")
        if self.keep:
            needs.add("keep")
        return needs

    def post_types(self, tables: Tables) -> dict[str, str]:
        """Output column types available after group_by/aggregate."""
        tables = self.scope(tables)
        if not (self.group_names or self.aggregates):
            if not self.joins:
                return {c.name: c.type for c in tables[self.table].columns}
            joined = (self.table, *(j.table for j in self.joins))
            return {f"{t}.{c.name}": c.type for t in joined for c in tables[t].columns}
        kind_of = kind_in(tables, self.table)
        out = {
            _name(key): kind_of(key if isinstance(key, str) else key.call)
            for key in self.group_by
        }
        for agg in self.aggregates:
            out[agg.alias] = agg.output_type(tables, self.table)
        return out

    def columns(self, tables: Tables) -> tuple[str, ...]:
        """The columns it answers with, a bare * spelled out."""
        tables = self.scope(tables)
        if self.select != ("*",):
            return tuple(map(_name, self.select))
        if self.group_names or self.aggregates:
            return (*self.group_names, *(a.alias for a in self.aggregates))
        if not self.joins:
            return tables[self.table].names
        joined = (self.table, *(j.table for j in self.joins))
        return tuple(f"{t}.{c}" for t in joined for c in tables[t].names)

    def column_types(self, tables: Tables) -> tuple[str, ...]:
        """The type of each column in columns(tables)."""
        return tuple(map(self.kind_of(tables), self.columns(tables)))

    def kind_of(self, tables: Tables) -> Callable[[Expression], str]:
        """The type of a name the select gives, which comes first, or of a column."""
        kind = typed(self.post_types(tables).__getitem__)
        named = {n: kind(call) for n, call in self.spelled_out(tables).items()}
        return typed(lambda name: named.get(name) or kind(name))

    def spelled_out(self, tables: Tables) -> dict[str, Expression]:
        """What each name the select gives stands for, down to columns. Inside the
        select, a column comes before a name."""
        given = {c.name: c.call for c in self.select if isinstance(c, Named)}
        names = given.keys() - self.post_types(tables).keys()

        def whole(item: Expression) -> Expression:
            return rewritten(item, lambda c: whole(given[c]) if c in names else c)

        return {name: whole(call) for name, call in given.items()}

    def unique_order(self, tables: Tables) -> bool:
        """Whether its order leaves no two rows tied, so the answer is one list."""
        tables = self.scope(tables)
        if self.group_names:
            ordered = {c for c, _, _ in self.order_by}
            return all(c in ordered for c in self.group_names)
        if self.aggregates:
            return True
        renamed = {c.name for c in self.select if isinstance(c, Named)}
        plain = {c for c, _, _ in self.order_by if isinstance(c, str)} - renamed
        ordered = {c if "." in c else f"{self.table}.{c}" for c in plain}
        joined = (self.table, *(j.table for j in self.joins))
        return all(f"{t}.{c}" in ordered for t in joined for c in tables[t].primary_key)

    def check(self, tables: Tables) -> None:
        paged = (self.limit, self.offset, self.limit_per) != (None, None, None)
        if paged and not self.unique_order(tables):
            raise ValueError(
                "A read with limit or offset must order by the primary key last, "
                "so that ties cannot change which rows it answers with"
            )

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.named:
            out["with"] = {name: read.body(tables) for name, read in self.named}
            tables = self.scope(tables)
        if self.joins:
            out["joins"] = [j.to_json() for j in self.joins]
        if self.select != ("*",):
            out["select"] = [_item_json(c) for c in self.select]
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        if self.group_by:
            out["group_by"] = [_item_json(key) for key in self.group_by]
        if self.aggregates:
            out["aggregate"] = {a.alias: a.to_json() for a in self.aggregates}
        if self.having:
            kind_of = typed(self.post_types(tables).__getitem__)
            out["having"] = _filters_json(tables, kind_of, self.having)
        if self.keep:
            out["keep"] = _filters_json(tables, self.kind_of(tables), self.keep)
        if self.order_by:
            out["order_by"] = _order_json(self.order_by)
        if self.limit_per:
            n, per = self.limit_per
            out["limit_per"] = [n, [expression_json(c) for c in per]]
        if self.limit is not None:
            out["limit"] = self.limit
        if self.offset is not None:
            out["offset"] = self.offset
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Read:
        table = raw["table"]
        named = tuple((n, cls.read(r, tables)) for n, r in raw.get("with", {}).items())
        tables = cls(table, named=named).scope(tables)
        group_by = tuple(map(_item_from, raw.get("group_by", ())))
        aggs = tuple(
            Aggregate.from_json(alias, spec)
            for alias, spec in raw.get("aggregate", {}).items()
        )
        joins = tuple(Join.from_json(j) for j in raw.get("joins", ()))
        order = _order_from(raw.get("order_by", ()))
        per = raw.get("limit_per")
        step = cls(
            table,
            tuple(map(_item_from, raw.get("select", ("*",)))),
            _where_from(tables, table, raw),
            order,
            raw.get("limit"),
            raw.get("offset"),
            joins,
            group_by,
            aggs,
            named=named,
            limit_per=(per[0], tuple(map(expression_from, per[1]))) if per else None,
        )
        # having names the grouped columns, so its values read by their types
        kind_of = typed(step.post_types(tables).__getitem__)
        having = _filters_from(tables, kind_of, raw.get("having", []))
        keep = _filters_from(tables, step.kind_of(tables), raw.get("keep", []))
        step = replace(step, having=having, keep=keep)
        step.check(tables)
        return step


def bare(name: str) -> str:
    """A column's name without its table."""
    return name.rpartition(".")[2]


# One step of a query: its method, and what that takes.
QueryStep = tuple[str, Any]


class Names:
    """What each name stands for part of the way through a query: a cell of the rows,
    whose id never changes, so that a new column with an old name is another cell."""

    def __init__(self, tables: Tables, table: str) -> None:
        self._schemas = tables
        self.tables: list[str] = []
        self.types: dict[str, str] = {}  # of each cell, by its id
        self.names: dict[str, str] = {}  # the ids of what the rows would answer with
        self.left_out: dict[str, str] = {}  # by a select, though still in the rows
        self.key: set[str] = set()  # the cells that tell the rows apart
        self.order: tuple[Order, ...] = ()  # of cells
        self._order_used = False
        self._chosen = False  # whether a step has named what the rows answer with
        self.join(Join(table, ("", "")))

    @property
    def open_order(self) -> tuple[Order, ...]:
        """What another order_by would break the ties of."""
        return () if self._order_used else self.order

    def find(self, name: str, *, beyond: bool = True) -> str:
        """The cell a name stands for. A column can go without its table while there
        is one table, and once a select or a group has named it."""
        for names in (self.names, self.left_out) if beyond else (self.names,):
            if name in names:
                return names[name]
            alone = len(self.tables) == 1 or (self._chosen and names is self.names)
            for full in names if alone else ():
                if bare(full) == name:
                    return names[full]
        raise KeyError(name)

    def _full(self, name: str) -> str:
        """The name with its table, for a column of one."""
        found = (full for full in self.names if bare(full) == name)
        return name if name in self.names else next(found)

    def _answer_with(self, names: dict[str, str], *given: Sequence[object]) -> None:
        """Take these names, once no two are one without their tables."""
        if len(set(map(bare, names))) < sum(map(len, given)):
            raise ValueError(f"Two columns with one name in {list(names)}")
        self.names, self._chosen = names, True

    def in_cells(self, item: Any) -> Any:
        """An expression or a filter, reading cells where it read names."""
        if isinstance(item, Group):
            return replace(item, filters=tuple(map(self.in_cells, item.filters)))
        if isinstance(item, tuple):
            column, op, value = item
            if isinstance(value, Col):
                value = Col(self.find(value.name))
            elif isinstance(value, (Call, Math, Window)):
                value = self.in_cells(value)
            return (self.in_cells(column), op, value)
        return rewritten(item, self.find)

    def kind_of(self, item: Expression) -> str:
        return typed(lambda name: self.types[self.find(name)])(item)

    def cell(self, item: Expression) -> tuple[str, Expression]:
        """The cell for an expression, a new one unless it is a column, and what goes
        in it."""
        inside = self.in_cells(item)
        if isinstance(inside, str):
            return inside, inside
        made = f"#{len(self.types)}"
        self.types[made] = self.kind_of(item)
        return made, inside

    def join(self, join: Join) -> None:
        table = self._schemas[join.table]
        self.tables.append(join.table)
        for column in table.columns:
            full = f"{join.table}.{column.name}"
            self.names[full] = full
            self.types[full] = column.type
        self.key |= {f"{join.table}.{column}" for column in table.primary_key}
        self._chosen = False

    def select(self, items: tuple[str | Named, ...]) -> list[tuple[str, Expression]]:
        """The new cells of a select. In it, a column comes before a name it gives."""
        if items == ("*",):
            self._answer_with(self.names, tuple(self.names))
            return []
        given = {c.name: c.call for c in items if isinstance(c, Named)}

        def whole(name: str) -> Expression:
            if name in given and not self._gives(name):
                return rewritten(given[name], whole)
            return name

        made, names = [], {}
        for item in items:
            if isinstance(item, str):
                names[self._full(item)] = self.find(item, beyond=False)
                continue
            cell, inside = self.cell(rewritten(item.call, whole))
            names[item.name] = cell
            if cell != inside:
                made.append((cell, inside))
        self.left_out |= self.names
        self._answer_with(names, items)
        return made

    def _gives(self, name: str) -> bool:
        try:
            return bool(self.find(name, beyond=False))
        except KeyError:
            return False

    def group(
        self, keys: tuple[str | Named, ...], totals: tuple[Aggregate, ...]
    ) -> tuple[list[tuple[str, Expression]], list[tuple[str, Aggregate]]]:
        """The cells of the groups: one for each key, and one for each total."""
        made, summed, names = [], [], {}
        for key in keys:
            of = key if isinstance(key, str) else key.call
            cell = f"#{len(self.types)}"
            self.types[cell] = self.kind_of(of)
            made.append((cell, self.in_cells(of)))
            names[self._full(key) if isinstance(key, str) else key.name] = cell
        for total in totals:
            cell = f"#{len(self.types)}"
            every = total.column == "*"
            kind = "int" if every else self.kind_of(total.column)
            self.types[cell] = total_type(total.func, kind)
            column = "*" if every else self.in_cells(total.column)
            summed.append((cell, replace(total, column=column)))
            names[total.alias] = cell
        self._answer_with(names, keys, totals)
        self.left_out = {}
        self.key = {cell for cell, _ in made}
        self.order, self._order_used = (), False
        return made, summed

    def order_by(self, order: Order) -> list[tuple[str, Expression]]:
        """Sort by one more thing, or anew when a limit has used the order so far."""
        item, way, nulls = order
        cell, inside = self.cell(item)
        self.order = (*self.open_order, (cell, way, nulls))
        self._order_used = False
        return [] if cell == inside else [(cell, inside)]

    def cut(self) -> None:
        """Take some of the rows, which needs an order that leaves no two tied."""
        if not self.sorted:
            raise ValueError("A limit or an offset needs an order that ends in the key")
        self._order_used = True

    @property
    def sorted(self) -> bool:
        return self.key <= {cell for cell, _, _ in self.order}


@dataclass(frozen=True)
class Query(Step):
    """A read, or a count of its rows, as the steps of a query in the order they are
    written. A read in named is a table here."""

    kind: ClassVar[str] = "query"
    table: str
    steps: tuple[QueryStep, ...]
    count: bool = False
    named: tuple[tuple[str, Read], ...] = ()

    def scope(self, tables: Tables) -> Tables:
        return {**tables, **{n: read.as_table(n, tables) for n, read in self.named}}

    def in_order(self) -> list[QueryStep]:
        """The steps as they take effect, which is as they are written but for two
        things: a where between group_by and aggregate filters the rows, and a limit
        and an offset side by side are one page, which skips its rows first."""
        out: list[QueryStep] = []
        waiting: tuple[Any, ...] | None = None  # a group_by with no totals yet
        beside = False
        for method, given in self.steps:
            if waiting is not None and method not in ("where", "aggregate"):
                out.append(("group", (waiting, ())))
                waiting = None
            if method == "group_by":
                waiting = given
            elif method == "aggregate":
                out.append(("group", (waiting or (), given)))
                waiting = None
            elif method in ("limit", "offset"):
                page = {method: given}
                if beside and method not in out[-1][1]:
                    page |= out.pop()[1]
                out.append(("page", page))
            else:
                out.append((method, given))
            beside = method in ("limit", "offset")
        return out if waiting is None else [*out, ("group", (waiting, ()))]

    def walk(self, names: Names) -> Iterator[tuple[str, Any]]:
        """Each step in cells, once names has taken it in."""
        for method, given in self.in_order():
            match method:
                case "where":
                    yield method, names.in_cells(given)
                case "select":
                    yield method, names.select(given)
                case "group":
                    yield method, names.group(*given)
                case "order_by":
                    yield method, names.order_by(given)
                case "page":
                    names.cut()
                    yield method, given
                case "limit_per":
                    names.cut()
                    n, per = given
                    yield method, (n, tuple(map(names.in_cells, per)))
                case "join":
                    one, other = given.on
                    ours = one.startswith(f"{given.table}.")
                    outer, inner = (other, one) if ours else (one, other)
                    cell = names.find(outer)
                    names.join(given)
                    yield method, (given, cell, inner)

    def ends(self, tables: Tables) -> Names:
        """What its names stand for after every step."""
        tables = self.scope(tables)
        names = Names(tables, self.table)
        for _ in self.walk(names):
            pass
        return names

    def columns(self, tables: Tables) -> tuple[str, ...]:
        if self.count:
            return ()
        return tuple(map(bare, self.ends(tables).names))

    def column_types(self, tables: Tables) -> tuple[str, ...]:
        if self.count:
            return ()
        names = self.ends(tables)
        return tuple(names.types[cell] for cell in names.names.values())

    def order(self, tables: Tables) -> tuple[bool, tuple[int, ...]]:
        """Whether it answers with one list, and where the columns it sorts by are."""
        names = self.ends(tables)
        if names.sorted:
            return True, ()
        places = {cell: i for i, cell in enumerate(names.names.values())}
        wanted = [cell for cell, _, _ in names.order]
        shown = all(cell in places for cell in wanted)
        return False, tuple(places[cell] for cell in wanted) if shown else ()

    def filters(self) -> tuple[Filter, ...]:
        return tuple(given for method, given in self.steps if method == "where")

    def expressions(self) -> Iterator[Any]:
        """Everything it reads or works out, outside its filters."""
        for method, given in self.steps:
            match method:
                case "select" | "group_by":
                    yield from (c.call if isinstance(c, Named) else c for c in given)
                case "aggregate":
                    yield from (total.column for total in given)
                case "order_by":
                    yield given[0]
                case "limit_per":
                    yield from given[1]

    def needs(self) -> set[str]:
        needs = {"query"} | _filter_needs(self.filters())
        needs |= _expression_needs(*self.expressions())
        for method, given in self.steps:
            if method == "join" and given.kind != "inner":
                needs |= {f"join.{given.kind}", "null"}
            if method == "aggregate" and any(t.func == "percentile" for t in given):
                needs.add("aggregate.percentile")
        for _, read in self.named:
            needs |= {"read.from_query"} | read.needs()
        return needs

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.named:
            out["with"] = {name: read.body(tables) for name, read in self.named}
        if self.count:
            out["count"] = True
        out["steps"] = []
        tables = self.scope(tables)
        kinds = self._kinds(tables)
        for (method, given), kind_of in zip(self.steps, kinds, strict=True):
            shown: Any = given
            match method:
                case "where":
                    [shown] = _filters_json(tables, kind_of, (given,))
                case "select" | "group_by":
                    shown = [_item_json(item) for item in given]
                case "aggregate":
                    shown = {total.alias: total.to_json() for total in given}
                case "order_by":
                    [shown] = _order_json((given,))
                case "limit_per":
                    shown = [given[0], [expression_json(item) for item in given[1]]]
                case "join":
                    shown = given.to_json()
            out["steps"].append({method: shown})
        return out

    def _kinds(self, tables: Tables) -> Iterator[Callable[[Expression], str]]:
        """What gives the type of what each step reads."""
        for place, (method, _) in enumerate(self.steps):
            before = replace(self, steps=self.steps[:place], named=())
            yield before.read_by(method, tables).kind_of

    def read_by(self, method: str, tables: Tables) -> Names:
        """The names that one more step can read. A where after a group_by with no
        totals yet reads the rows, and not the groups."""
        steps = list(self.steps)
        last = next((i for i, s in enumerate(steps[::-1], 1) if s[0] != "where"), 0)
        if method == "where" and last and steps[-last][0] == "group_by":
            del steps[-last]
        return replace(self, steps=tuple(steps)).ends(tables)

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Query:
        named = tuple((n, Read.read(r, tables)) for n, r in raw.get("with", {}).items())
        made = cls(raw["table"], (), raw.get("count", False), named)
        scope = made.scope(tables)
        for step in raw["steps"]:
            ((method, shown),) = step.items()
            given: Any = shown
            match method:
                case "where":
                    kind_of = replace(made, named=()).read_by(method, scope).kind_of
                    [given] = _filters_from(scope, kind_of, [shown])
                case "select" | "group_by":
                    given = tuple(map(_item_from, shown))
                case "aggregate":
                    totals = shown.items()
                    given = tuple(Aggregate.from_json(alias, t) for alias, t in totals)
                case "order_by":
                    [given] = _order_from([shown])
                case "limit_per":
                    given = (shown[0], tuple(map(expression_from, shown[1])))
                case "join":
                    given = Join.from_json(shown)
                case "limit" | "offset":
                    pass
                case _:
                    raise ValueError(f"Unknown step of a query: {method}")
            made = replace(made, steps=(*made.steps, (method, given)))
        made.ends(tables)
        return made


def expressions_in(step: Step) -> Iterator[Any]:
    """Every column, function and arithmetic a step reads outside its filters."""
    if isinstance(step, Update):
        for value in step.values.values():
            yield from _parts(value)
    if isinstance(step, Query):
        for item in step.expressions():
            yield from _parts(item)
    for read in reads_in(step):
        for item in read._expressions():
            yield from _parts(item)


def reads_in(step: Step) -> Iterator[Read]:
    """The read a step is, if it is one, and each read inside its conditions."""
    if isinstance(step, Read):
        yield step
    if isinstance(step, Read | Query):
        for _, read in step.named:
            yield from reads_in(read)
    kinds = ("where", "having", "keep")
    filters = [each for kind in kinds for each in getattr(step, kind, ())]
    filters += step.filters() if isinstance(step, Query) else ()
    for _, _, value in conditions_in(filters):
        if isinstance(value, Read):
            yield from reads_in(value)


@dataclass(frozen=True)
class Count(Step):
    """How many rows the filters match."""

    kind: ClassVar[str] = "count"
    table: str
    where: tuple[Filter, ...] = ()

    def needs(self) -> set[str]:
        return {"count"} | _filter_needs(self.where)

    def body(self, tables: Tables) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table}
        if self.where:
            out["where"] = _where_json(tables, self.table, self.where)
        return out

    @classmethod
    def read(cls, raw: Mapping[str, Any], tables: Tables) -> Count:
        table = raw["table"]
        return cls(table, _where_from(tables, table, raw))


@dataclass(frozen=True)
class Case:
    """Tables, the rows they start with, and the steps run on them in order."""

    name: str
    tables: tuple[Table, ...]
    rows: Mapping[str, tuple[tuple[Value, ...], ...]]
    steps: tuple[Step, ...]
    about: str = ""
    shows: tuple[str, ...] = ()  # the listed differences it is here to show
    reference: str = "postgresql"
    area: str = ""  # the file it came from, which the report groups by

    @property
    def by_name(self) -> dict[str, Table]:
        return {t.name: t for t in self.tables}

    def needs(self) -> frozenset[str]:
        needs: set[str] = set()
        for table in self.tables:
            needs.update(f"type.{c.type}" for c in table.columns)
            if any(c.nullable for c in table.columns):
                needs.add("null")
            if table.foreign_keys:
                needs.add("foreign_key")
        if any(v is None for rows in self.rows.values() for r in rows for v in r):
            needs.add("null")
        tables = self.by_name
        for step in self.steps:
            needs.update(step.needs())
            if isinstance(step, Query):
                needs.update(f"type.{t}" for t in step.ends(tables).types.values())
            for read in reads_in(step):
                # an answer can hold a type no table has: SUM of int is decimal
                needs.update(f"type.{kind}" for kind in read.column_types(tables))
                kind_of = typed(read.post_types(tables).__getitem__)
                tested = (c for c, _, _ in conditions_in(read.having))
                needs.update(f"type.{kind_of(c)}" for c in tested)
        return frozenset(needs)

    def to_json(self) -> dict[str, Any]:
        tables = self.by_name
        out: dict[str, Any] = {"name": self.name}
        if self.about:
            out["about"] = self.about
        if self.shows:
            out["shows"] = list(self.shows)
        if self.reference != "postgresql":
            out["reference"] = self.reference
        out["tables"] = [t.to_json() for t in self.tables]
        out["rows"] = {
            name: [
                [
                    encode(v, c.type)
                    for v, c in zip(row, tables[name].columns, strict=True)
                ]
                for row in rows
            ]
            for name, rows in self.rows.items()
        }
        out["steps"] = [s.to_json(tables) for s in self.steps]
        return out

    @classmethod
    def from_json(cls, raw: Mapping[str, Any], area: str = "") -> Case:
        tables = tuple(Table.from_json(t) for t in raw["tables"])
        by_name = {t.name: t for t in tables}
        try:
            check_foreign_keys(tables)
        except ValueError as exc:
            raise ValueError(f"Case {raw['name']}: {exc}") from exc
        rows = {}
        for name, table_rows in raw.get("rows", {}).items():
            columns = by_name[name].columns
            rows[name] = tuple(
                tuple(decode(v, c.type) for v, c in zip(row, columns, strict=True))
                for row in table_rows
            )
        try:
            steps = tuple(Step.from_json(s, by_name) for s in raw["steps"])
        except ValueError as exc:
            raise ValueError(f"Case {raw['name']}: {exc}") from exc
        return cls(
            raw["name"],
            tables,
            rows,
            steps,
            raw.get("about", ""),
            tuple(raw.get("shows", ())),
            raw.get("reference", "postgresql"),
            area,
        )

    def digest(self) -> str:
        """What ties a saved answer to this exact case."""
        body = self.to_json()
        body.pop("about", None)
        text = json.dumps(body, sort_keys=True, ensure_ascii=True)
        return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Rows:
    columns: tuple[str, ...]
    types: tuple[str, ...]
    rows: tuple[tuple[Value, ...], ...]


@dataclass(frozen=True)
class Number:
    """How many rows a write changed, or a count answered."""

    count: int


@dataclass(frozen=True)
class Refused:
    """The engine said no, and why: duplicate_key, foreign_key, and so on."""

    why: str


@dataclass(frozen=True)
class NotBuilt:
    """The engine does not have a feature the case needs."""

    feature: str


@dataclass(frozen=True)
class Crashed:
    """An error no rule expects."""

    error: str


Outcome = Rows | Number | Refused | NotBuilt | Crashed


def outcome_to_json(outcome: Outcome) -> dict[str, Any]:
    match outcome:
        case Rows(columns, types, rows):
            body = {
                "columns": list(columns),
                "types": list(types),
                "rows": [
                    [encode(v, t) for v, t in zip(row, types, strict=True)]
                    for row in rows
                ],
            }
            return {"rows": body}
        case Number(count):
            return {"number": count}
        case Refused(why):
            return {"refused": why}
        case NotBuilt(feature):
            return {"not_built": feature}
        case Crashed(error):
            return {"crashed": error}
    raise TypeError(f"Not an outcome: {outcome!r}")


def outcome_from_json(raw: Mapping[str, Any]) -> Outcome:
    ((kind, body),) = raw.items()
    match kind:
        case "rows":
            types = tuple(body["types"])
            rows = tuple(
                tuple(decode(v, t) for v, t in zip(row, types, strict=True))
                for row in body["rows"]
            )
            return Rows(tuple(body["columns"]), types, rows)
        case "number":
            return Number(body)
        case "refused":
            return Refused(body)
        case "not_built":
            return NotBuilt(body)
        case "crashed":
            return Crashed(body)
    raise ValueError(f"Unknown kind of outcome: {kind}")
