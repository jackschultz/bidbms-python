"""Random cases: a seeded table and a run of writes and reads on it.

Each column draws from a few hard values, so keys collide and filters match."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

from .random_query import random_query
from .shapes import (
    FUNCTIONS,
    Aggregate,
    Call,
    Case,
    Col,
    Column,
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
    Order,
    Query,
    Read,
    Step,
    Table,
    Update,
    Upsert,
    Value,
    Window,
    typed,
)

POOLS: dict[str, tuple[Value, ...]] = {
    "int": (0, 1, -1, 2, 7, 42, 2**31, -(2**31) - 1, 2**63 - 1, -(2**63)),
    "text": (
        "",
        "a",
        "b",
        "A",
        "a,b",
        'say "hi"',
        "two\nlines",
        "cr\rhere",
        "crlf\r\n",
        " a",
        "a ",
        "\u00e9",  # é as one character
        "e\u0301",  # é as e and a combining accent
        "\U0001f642",
        "NULL",
        "0",
        "\t",
    ),
    "bool": (True, False),
    "float": (0.0, 1.5, -2.25, 0.1, 1e300, 5e-324, 3.0),
    "decimal": (
        Decimal("0"),
        Decimal("1.10"),
        Decimal("1.1"),
        Decimal("-5.5"),
        Decimal("7"),
        Decimal("12345678901234567890.123456789"),
    ),
    "date": (
        date(1970, 1, 1),
        date(2000, 2, 29),
        date(2026, 3, 1),
        date(1, 1, 1),
        date(9999, 12, 31),
    ),
    "instant": (
        datetime(2026, 3, 1, 12, tzinfo=UTC),
        datetime(1970, 1, 1, 0, 0, 0, 1, tzinfo=UTC),
        datetime(2038, 1, 19, 3, 14, 8, tzinfo=UTC),
        datetime(2000, 2, 29, 23, 59, 59, 999999, tzinfo=UTC),
    ),
}
UNITS = ("year", "quarter", "month", "week")
# what a filter compares each function's answer with
ANSWERS: dict[str, tuple[Value, ...]] = {
    "year": (1, 1970, 2000, 2026, 9999),
    "month": (1, 2, 3, 12),
    "date_trunc": (date(1, 1, 1), date(2000, 2, 28), date(2026, 1, 1)),
}
# What arithmetic adds to, takes from, multiplies and divides a column by.
OPERANDS: dict[str, tuple[Value, ...]] = {
    "int": (1, 2, 7, -3),
    "decimal": (1, 7, Decimal("0.5"), Decimal("-2.25")),
    "float": (1.5, -0.25),
    "date": (1, 30, -365),
}
SIGNS = {"int": "+-*/", "decimal": "+-*/", "float": "+-", "date": "+-"}
FAR = 2**32  # past this, arithmetic on an int could overflow
FIRST_ROWS = 6
MOST_STEPS = 30
KINDS = (
    ("insert",) * 6
    + ("insert_many",) * 2
    + ("upsert",) * 2
    + ("update",) * 3
    + ("delete",) * 3
    + ("read",) * 6
    + ("count",)
    + ("query",) * 6
)
COMPARISONS = ("!=", "<", "<=", ">", ">=")


def random_case(seed: int, features: frozenset[str]) -> Case:  # noqa: C901
    """The case a seed makes, using only these features."""
    rng = random.Random(seed)
    types = [t for t in POOLS if f"type.{t}" in features]
    names = [f"c{i}" for i in range(rng.randint(1, 4))]
    kinds = {c: rng.choice(types) for c in names}
    primary_key = tuple(rng.sample(names, rng.randint(1, len(names))))
    unique = tuple(
        tuple(rng.sample(names, rng.randint(1, len(names))))
        for _ in range(rng.randint(0, 2))
    )
    nulls = "null" in features
    nullable = {c: nulls and c not in primary_key and rng.random() < 0.5 for c in names}
    pools: dict[str, tuple[Value, ...]] = {}
    for c in names:
        pool = POOLS[kinds[c]]
        drawn = tuple(rng.sample(pool, rng.randint(1, min(4, len(pool)))))
        pools[c] = drawn + (None,) if nullable[c] else drawn
    columns = tuple(Column(c, kinds[c], nullable[c]) for c in names)
    table = Table("t", columns, primary_key, unique)

    def a_row() -> dict[str, Value]:
        return {c: rng.choice(pools[c]) for c in names}

    def some_values() -> dict[str, Value]:
        return {
            c: rng.choice(pools[c])
            for c in rng.sample(names, rng.randint(1, len(names)))
        }

    def a_subquery(column: str) -> Filter:
        """A list from a column of the same type, or its largest or smallest value."""
        other = rng.choice([c for c in names if kinds[c] == kinds[column]])
        where = (a_filter(rng.choice(names)),) if rng.random() < 0.6 else ()
        if kinds[column] != "bool" and rng.random() < 0.5:
            op = rng.choice(("=", *COMPARISONS))
            most = Aggregate("m", rng.choice(("min", "max")), other)
            return (column, op, Read("t", ("m",), where, aggregates=(most,)))
        op = "in" if nullable[other] else rng.choice(("in", "not in"))
        return (column, op, Read("t", (other,), where))

    dates = [c for c in names if kinds[c] == "date" and "function" in features]

    def a_call(func: str | None = None) -> Call:
        func = func or rng.choice(tuple(FUNCTIONS))
        unit = (rng.choice(UNITS),) if func == "date_trunc" else ()
        of: Expression = rng.choice(dates)
        if rng.random() < 0.2:
            of = Call("date_trunc", of, (rng.choice(UNITS),))
        return Call(func, of, unit)

    def safe(column: str) -> bool:
        """Whether arithmetic on it can't pass the end of its type."""
        held = [v for v in pools[column] if v is not None]
        if kinds[column] == "int":
            return all(abs(v) < FAR for v in held)
        return kinds[column] != "date" or all(1 < v.year < 9999 for v in held)

    numbers = [c for c in names if kinds[c] in SIGNS and "arithmetic" in features]
    steady = [c for c in numbers if safe(c)]

    def math_on(column: str, signs: str | None = None) -> Math:
        """A column and a value, sometimes the other way around."""
        kind = kinds[column]
        sign = rng.choice(signs or SIGNS[kind])
        value = Literal(rng.choice(OPERANDS[kind]))
        if sign in "+*" and rng.random() < 0.3:
            return Math(value, sign, column)
        return Math(column, sign, value)

    def a_math() -> Math:
        if dates and rng.random() < 0.2:
            return Math(rng.choice(dates), "-", rng.choice(dates))
        made = math_on(rng.choice(steady))
        if made.op in "+-" and rng.random() < 0.2:
            [column] = (c for c in (made.left, made.right) if isinstance(c, str))
            return Math(made, "-", column)
        return made

    def or_a_call(column: str) -> Expression:
        if steady and rng.random() < 0.2:
            return a_math()
        return a_call() if dates and rng.random() < 0.3 else column

    def a_window() -> Window:
        """A place or a total. All but rank end an order with the key, or ties would
        leave the answer to chance."""
        per = tuple(map(or_a_call, rng.sample(names, rng.randint(0, len(names)))))
        func = rng.choice(("rank", "previous", "next", "count", "min", "sum"))
        by = rng.sample(names, rng.randint(1, len(names)))
        if func != "rank":
            by += [c for c in primary_key if c not in by]
        order = tuple(
            (c, rng.choice(("asc", "desc")), rng.choice(("first", "last"))) for c in by
        )
        of = rng.choice(names)
        if func in ("previous", "next"):
            return Window(func, of, (rng.randint(1, 3),), per, order)
        if func == "rank":
            return Window(func, per=per, order_by=order)
        order = order if rng.random() < 0.6 else ()
        adds_up = kinds[of] in ("int", "decimal") and "type.decimal" in features
        if (func == "min" and kinds[of] == "bool") or (func == "sum" and not adds_up):
            return Window("count", "*", per=per, order_by=order)
        return Window(func, of, per=per, order_by=order)

    def a_function_filter() -> Filter:
        call = a_call()
        answers = ANSWERS[call.func]
        roll = rng.random()
        if roll < 0.2:
            return (call, rng.choice(("is", "is not")), None)
        if roll < 0.4:
            listed = rng.sample(answers, rng.randint(0, len(answers)))
            return (call, rng.choice(("in", "not in")), tuple(listed))
        ops = ("=", *COMPARISONS, "is distinct from", "is not distinct from")
        if roll < 0.6:
            return (call, rng.choice(ops), a_call(call.func))
        return (call, rng.choice(ops), rng.choice(answers))

    def a_math_filter() -> Filter:
        column = rng.choice(steady)
        signs = "+-*" if kinds[column] in ("int", "decimal") else "+-"
        ops = ("=", *COMPARISONS, "is distinct from", "is not distinct from")
        value = rng.choice([v for v in pools[column] if v is not None])
        other = column if rng.random() < 0.3 else None
        if other and kinds[other] != "date":
            return (math_on(column, signs), rng.choice(ops), math_on(other, signs))
        return (math_on(column, signs), rng.choice(ops), value)

    def a_filter(column: str) -> Filter:
        if dates and rng.random() < 0.2:
            return a_function_filter()
        if steady and rng.random() < 0.15:
            return a_math_filter()
        if "where.subquery" in features and rng.random() < 0.1:
            return a_subquery(column)
        if "where.col" in features and rng.random() < 0.1:
            other = rng.choice([c for c in names if kinds[c] == kinds[column]])
            ops = ("=", *COMPARISONS, "is distinct from", "is not distinct from")
            return (column, rng.choice(ops), Col(other))
        value = rng.choice(pools[column])
        roll = rng.random()
        if roll < 0.15 and "where.in" in features:
            listed = list(rng.sample(pools[column], rng.randint(0, len(pools[column]))))
            return (
                column,
                rng.choice(("in", "not in")),
                tuple(v for v in listed if v is not None),
            )
        if roll < 0.25 and "where.distinct" in features:
            return (
                column,
                rng.choice(("is distinct from", "is not distinct from")),
                value,
            )
        if value is None:
            return (column, rng.choice(("is", "is not")), None)
        if roll < 0.55 and "where" in features:
            return (column, rng.choice(COMPARISONS), value)
        return (column, "=", value)

    def a_group(deepest: int) -> Group:
        members = tuple(
            a_group(deepest - 1)
            if deepest and rng.random() < 0.3
            else a_filter(rng.choice(names))
            for _ in range(rng.randint(1, 3))
        )
        return Group(rng.choice(("any_of", "any_of", "all_of")), members)

    def filters() -> tuple[Filter, ...]:
        plain = tuple(
            a_filter(c) for c in rng.sample(names, rng.randint(1, len(names)))
        )
        if "where.any_of" in features and rng.random() < 0.4:
            return (*plain[1:], a_group(2))
        return plain

    def some_columns() -> tuple[str | Named, ...]:
        columns = rng.sample(names, rng.randint(1, len(names)))
        calls = (Named("f", a_call()),) if dates and rng.random() < 0.5 else ()
        maths = (Named("m", a_math()),) if steady and rng.random() < 0.4 else ()
        some = "window" in features and rng.random() < 0.4
        windows = (Named("w", a_window()),) if some else ()
        named = [*calls, *maths, *windows]
        if maths and rng.random() < 0.5:
            float_too = typed(kinds.__getitem__)(maths[0].call) == "float"
            one = Literal(1.0 if float_too else 1)
            named.append(Named("n", Math("m", "+", one)))
        rng.shuffle(named)
        return (*columns, *named)

    def a_kept(select: tuple[str | Named, ...]) -> Filter:
        """A filter on a window, by its name or written out, or on a column."""
        if "window" not in features or rng.random() < 0.3:
            return a_filter(rng.choice(names))
        named = {c.name: c.call for c in select if isinstance(c, Named)}
        made = named.get("w") if rng.random() < 0.7 else None
        window = made if isinstance(made, Window) else a_window()
        tested = "w" if window is made else window
        ops = ("=", *COMPARISONS, "is distinct from", "is not distinct from")
        if window.func in ("rank", "count"):
            return (tested, rng.choice(ops), rng.randint(0, 4))
        if window.func == "sum" or rng.random() < 0.2:
            return (tested, rng.choice(("is", "is not")), None)
        assert isinstance(window.of, str)
        if "where.col" in features and rng.random() < 0.4:
            return (tested, rng.choice(ops), Col(window.of))
        held = [v for v in pools[window.of] if v is not None]
        return (tested, rng.choice(ops), rng.choice(held))

    def a_read() -> Read:
        select = ("*",) if rng.random() < 0.4 else some_columns()
        where = filters() if rng.random() < 0.8 else ()
        order: list[Order] = []
        if rng.random() < 0.5 and "order_by" in features:
            for c in rng.sample(names, rng.randint(1, len(names))):
                first = "order_by.nulls" in features and rng.random() < 0.3
                way = rng.choice(("asc", "desc"))
                order.append((or_a_call(c), way, "first" if first else "last"))
            if isinstance(select[-1], Named) and rng.random() < 0.5:
                order.insert(0, (select[-1].name, "desc", "last"))
        limit = offset = per = None
        if rng.random() < 0.3 and {"limit", "order_by"} <= features:
            ordered = {c for c, _, _ in order}
            order += [(c, "asc", "last") for c in primary_key if c not in ordered]
            limit = rng.choice((None, 0, 1, 2, 5))
            offset = (
                rng.choice((None, 0, 1, 3))
                if limit is not None
                else rng.choice((0, 1, 3))
            )
            if "limit.per" in features and rng.random() < 0.5:
                columns = rng.sample(names, rng.randint(1, len(names)))
                per = (rng.choice((0, 1, 1, 2)), tuple(map(or_a_call, columns)))
                if select == ("*",):
                    select = some_columns()
        keep: tuple[Filter, ...] = ()
        if "keep" in features and rng.random() < 0.3:
            # printed SQL names the columns of a query it filters
            select = some_columns() if select == ("*",) else select
            keep = tuple(a_kept(select) for _ in range(rng.randint(1, 2)))
            if len(keep) > 1 and rng.random() < 0.3:
                keep = (Group("any_of", keep),)
        if "read.from_query" in features and rng.random() < 0.2:
            within = Read("t", tuple(rng.sample(names, len(names))), filters())
            named = (("d", within),)
            return Read(
                "d",
                select,
                where,
                tuple(order),
                limit,
                offset,
                named=named,
                limit_per=per,
                keep=keep,
            )
        page = (tuple(order), limit, offset)
        return Read("t", select, where, *page, limit_per=per, keep=keep)

    held = {
        kind: [v for c in names if kinds[c] == kind for v in pools[c] if v is not None]
        for kind in POOLS
    }
    compared = {kind: held[kind] or POOLS[kind] for kind in POOLS}
    compared["int"] = [*held["int"], 0, 1, 2, 3]  # what counts and places come to

    def a_query() -> Query:
        joins = rng.random() < 0.3
        other = Read("t", tuple(rng.sample(names, len(names))), filters())
        return random_query(rng, table, compared, features, other if joins else None)

    keyed = {c for key in (primary_key, *unique) for c in key}

    def new_values() -> dict[str, Value | Col | Expression]:
        """What an update sets, some of it worked out from the row. A key isn't,
        since PostgreSQL's answer would depend on the order of its rows."""
        values: dict[str, Value | Col | Expression] = {**some_values()}
        for c in values:
            if "update.from_row" not in features or c in keyed or rng.random() < 0.5:
                continue
            alike = [o for o in names if kinds[o] == kinds[c] and safe(c) <= safe(o)]
            values[c] = Col(rng.choice(alike))
            if c in steady and rng.random() < 0.6:
                values[c] = math_on(c, "+-")
        return values

    # rows for the reads to find, less those that a key refuses
    steps: list[Step] = [Insert("t", a_row()) for _ in range(FIRST_ROWS)]
    for _ in range(rng.randint(1, MOST_STEPS)):
        kind = rng.choice(KINDS)
        if kind == "insert":
            steps.append(Insert("t", a_row()))
        elif kind == "upsert" and "upsert" in features:
            # SQLite can't upsert by a key that holds its integer primary key
            others = [u for u in unique if not set(primary_key) <= set(u)]
            key, row = rng.choice((primary_key, *others)), a_row()
            if None not in [row[c] for c in key]:
                steps.append(Upsert("t", key, row))
        elif kind == "insert_many":
            steps.append(
                InsertMany("t", tuple(a_row() for _ in range(rng.randint(0, 4))))
            )
        elif kind == "update":
            steps.append(
                Update("t", new_values(), filters() if rng.random() < 0.8 else ())
            )
        elif kind == "delete":
            steps.append(Delete("t", filters() if rng.random() < 0.85 else ()))
        elif kind == "query" and "query" in features:
            steps.append(a_query())
        elif kind == "count":
            steps.append(Count("t", filters() if rng.random() < 0.7 else ()))
        else:
            steps.append(a_read())
    return Case(f"random_{seed}", (table,), {}, tuple(steps), area="random")


def cut_down(case: Case, fails: Callable[[Case], bool]) -> Case:
    """The fewest of a failing case's steps that still fail, dropped one at a time."""
    steps = list(case.steps)
    for i in reversed(range(len(steps))):
        fewer = steps[:i] + steps[i + 1 :]
        if fewer and fails(replace(case, steps=tuple(fewer))):
            steps = fewer
    return replace(case, steps=tuple(steps))
