"""Random queries, a step at a time, in orders nobody would think to write a case for.

Each step reads only what the ones before it left, and no limit is left to chance."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from typing import Any

from .shapes import (
    Aggregate,
    Col,
    Filter,
    Group,
    Join,
    Named,
    Names,
    Order,
    Query,
    QueryStep,
    Read,
    Table,
    Value,
    Window,
    bare,
)

MOST_STEPS = 8
COMPARISONS = ("=", "!=", "<", "<=", ">", ">=", "is distinct from")
LEAST = ("int", "text", "date", "float")  # what min is asked of
STEPS = ("where", "where", "select", "order_by", "page", "limit_per", "group", "join")


def random_query(
    rng: random.Random,
    table: Table,
    pools: Mapping[str, Sequence[Value]],
    features: frozenset[str],
    other: Read | None,
) -> Query:
    """Steps on a table, whose pools are values to compare each type with, and
    sometimes a join to the other rows, which are of the same table."""
    named = (("d", other),) if other else ()
    writer = _Writer(rng, table, pools, features, Query(table.name, (), named=named))
    for _ in range(rng.randint(1, MOST_STEPS)):
        getattr(writer, rng.choice(STEPS))()
    return writer.finished()


class _Writer:
    def __init__(
        self,
        rng: random.Random,
        table: Table,
        pools: Mapping[str, Sequence[Value]],
        features: frozenset[str],
        start: Query,
    ) -> None:
        self.rng, self.table, self.pools = rng, table, pools
        self.features = features
        self.start = start
        self.steps: list[QueryStep] = []
        self.now = self._names()
        self.windowed = False  # whether a select has worked out a window
        self.must_select = True  # as a query must once, and again after a join

    def _names(self) -> Names:
        tables = {self.table.name: self.table}
        named = self.start.named
        return Query(self.start.table, tuple(self.steps), named=named).ends(tables)

    def _add(self, method: str, given: Any) -> None:
        self.steps.append((method, given))
        self.now = self._names()

    def _maybe(self, chance: float) -> bool:
        return self.rng.random() < chance

    def finished(self) -> Query:
        count = self._maybe(0.15)
        if self.must_select and not count:
            self.select()
        return Query(self.start.table, tuple(self.steps), count, self.start.named)

    # names

    def _kinds(self, *, left_out: bool = False) -> dict[str, str]:
        """Each name that can be read now, after the type of what it stands for."""
        names = {**self.now.left_out, **self.now.names} if left_out else self.now.names
        return {name: self.now.types[cell] for name, cell in names.items()}

    def _name(self, kinds: Mapping[str, str], *wanted: str) -> str | None:
        """One of these names, of a type that is wanted."""
        found = sorted(n for n, kind in kinds.items() if not wanted or kind in wanted)
        return self._written(self.rng.choice(found)) if found else None

    def _written(self, name: str) -> str:
        """The name, sometimes without its table when it is clear which one it has."""
        try:
            clear = self.now.find(bare(name)) == self.now.find(name)
        except KeyError:
            return name
        return bare(name) if clear and self._maybe(0.7) else name

    def _key(self, kinds: Mapping[str, str]) -> list[str] | None:
        """Names that no two rows share all of, or None when one can't be read."""
        names = {self.now.find(name): name for name in kinds}
        if not self.now.key <= names.keys():
            return None
        return [self._written(names[cell]) for cell in sorted(self.now.key)]

    # what a step reads

    def _window(self, kinds: Mapping[str, str]) -> Window | None:
        """A place or a total over the rows, whose order can tie only for rank."""
        if "window" not in self.features:
            return None
        rng = self.rng
        func = rng.choice(("rank", "rank", "previous", "count", "min", "sum"))
        per = tuple(self._name(kinds) or "" for _ in range(rng.randint(0, 2)))
        by, key = [self._name(kinds) or ""], self._key(kinds)
        if func != "rank" or self._maybe(0.5):
            if key is None:
                return None
            by += [name for name in key if name not in by]
        order = tuple((name, rng.choice(("asc", "desc")), "last") for name in by)
        if func == "rank":
            return Window(func, per=per, order_by=order)
        if func == "previous":
            return Window(func, self._name(kinds), (1,), per, order)
        order = order if self._maybe(0.5) else ()
        of = "*" if func == "count" else self._total_of(func, kinds)
        return Window(func, of, per=per, order_by=order) if of else None

    def _total_of(self, func: str, kinds: Mapping[str, str]) -> str | None:
        if func == "min":
            return self._name(kinds, *LEAST)
        exact = "type.decimal" in self.features
        return self._name(kinds, "int", "decimal") if exact else None

    def _filter(self, kinds: Mapping[str, str]) -> Filter | None:
        rng = self.rng
        if self._maybe(0.2):
            both = (self._filter(kinds), self._filter(kinds))
            some = tuple(each for each in both if each)
            return Group(rng.choice(("any_of", "all_of")), some) if some else None
        tested = self._window(kinds) if self._maybe(0.3) else self._name(kinds)
        if tested is None:
            return None
        kind, op = self.now.kind_of(tested), rng.choice(COMPARISONS)
        roll = rng.random()
        if roll < 0.15:
            return (tested, rng.choice(("is", "is not")), None)
        if roll < 0.35 and (other := self._name(kinds, kind)):
            return (tested, op, Col(other))
        pool = self.pools[kind]
        if roll < 0.45:
            listed = rng.sample(pool, rng.randint(0, min(3, len(pool))))
            return (tested, rng.choice(("in", "not in")), tuple(listed))
        return (tested, op, rng.choice(pool))

    # the steps, each of which can find nothing it could do here

    def where(self) -> None:
        test = self._filter(self._kinds(left_out=not self.windowed))
        if test:
            self._add("where", test)

    def select(self) -> None:
        kinds, rng = self._kinds(), self.rng
        self.must_select = False
        if self._maybe(0.1) and len(set(map(bare, kinds))) == len(kinds):
            return self._add("select", ("*",))
        some = rng.sample(sorted(kinds), rng.randint(1, len(kinds)))
        items = self._one_of_each(some)
        if self._maybe(0.2):
            items.append(Named(f"x{len(self.steps)}", self._name(kinds) or some[0]))
        if self._maybe(0.4) and (window := self._window(kinds)):
            gone = [n for n in kinds if n not in some and "." not in n]
            # a name that stood for something else is this from here on
            name = gone[0] if gone and self._maybe(0.5) else f"w{len(self.steps)}"
            items.append(Named(name, window))
            self.windowed = True
        return self._add("select", tuple(items))

    def _one_of_each(self, names: Sequence[str]) -> list[str | Named]:
        """These columns, with another name for each that would repeat one."""
        plain = {bare(name): name for name in reversed(names)}.values()
        again = (name for name in names if name not in plain)
        renamed = (Named(name.replace(".", "_"), name) for name in again)
        return [*(self._written(name) for name in names if name in plain), *renamed]

    def order_by(self) -> None:
        name = self._name(self._kinds(left_out=True)) or ""
        ways = self.rng.choice(("asc", "desc")), self.rng.choice(("first", "last"))
        self._add("order_by", (name, *ways))

    def _end_with_key(self) -> bool:
        """Sort by what is left of the key, so that no two rows tie."""
        if self.now.sorted:
            return True
        key = self._key(self._kinds(left_out=True))
        for name in key or ():
            if self.now.find(name) not in {cell for cell, _, _ in self.now.open_order}:
                order: Order = (name, "asc", "last")
                self._add("order_by", order)
        return key is not None

    def page(self) -> None:
        if self._end_with_key():
            both = self.rng.sample(("limit", "offset"), self.rng.randint(1, 2))
            for method in both:
                most = {"limit": 6, "offset": 2}[method]
                self._add(method, self.rng.randint(0, most))

    def limit_per(self) -> None:
        if self._end_with_key():
            per = self._name(self._kinds(left_out=True)) or ""
            self._add("limit_per", (self.rng.randint(1, 2), (per,)))

    def group(self) -> None:
        """Groups, unless that would lose an order that nothing has used."""
        if self.now.open_order:
            return
        kinds, rng = self._kinds(), self.rng
        if self._maybe(0.8):
            some = rng.sample(sorted(kinds), rng.randint(1, min(2, len(kinds))))
            keys = tuple(self._one_of_each(some))
            test = self._filter(kinds) if self._maybe(0.3) else None
            self.steps.append(("group_by", keys))
            if test:
                self.steps.append(("where", test))
        place = len(self.steps)
        read = {func: self._total_of(func, kinds) for func in ("sum", "min")}
        totals = [Aggregate(f"{f}{place}", f, of) for f, of in read.items() if of]
        self._add("aggregate", (Aggregate(f"n{place}", "count", "*"), *totals))
        self.windowed = self.must_select = False

    def join(self) -> None:
        if not self.start.named or len(self.now.tables) > 1:
            return
        columns = {column.name: column.type for column in self.table.columns}
        inner = self.rng.choice(sorted(columns))
        outer = self._name(self._kinds(), columns[inner])
        if outer:
            on = (outer, f"d.{inner}")
            self._add("join", Join("d", on, self.rng.choice(("inner", "left", "full"))))
            self.must_select = True
