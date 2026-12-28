"""Which columns tell a query's rows apart, so that an order is known not to tie."""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass, replace

from .conditions import AllOf, Condition, of_the_row
from .functions import Expression, columns_in

# Each key is what no two rows share. An empty one means one row at most.
Keys = tuple[tuple[Expression, ...], ...]


@dataclass(frozen=True)
class _Key:
    parts: tuple[Expression, ...]
    can_repeat: frozenset[Expression] = frozenset()  # those NULL in many rows

    def beside(self, other: _Key) -> _Key:
        return _Key(self.parts + other.parts, self.can_repeat | other.can_repeat)

    def less(self, held: Set[Expression]) -> _Key:
        return replace(self, parts=tuple(p for p in self.parts if p not in held))


@dataclass(frozen=True)
class SourceKeys:
    """The columns and the keys of a table, or of a query used as one."""

    columns: frozenset[str]
    keys: tuple[_Key, ...]

    @staticmethod
    def of(
        columns: Set[str], keys: tuple[tuple[str, ...], ...], can_repeat: Set[str]
    ) -> SourceKeys:
        nullable = frozenset[Expression](can_repeat)
        return SourceKeys(frozenset(columns), tuple(_Key(k, nullable) for k in keys))


class RowKeys:
    """The keys of a query's rows, kept up to date as each step changes them."""

    def __init__(self, source: SourceKeys) -> None:
        self._keys = source.keys
        self._held: set[Expression] = set()  # what has one value in every row
        self._sources = [source]
        self._pairs: list[set[Expression]] = []
        self._inner_only = True

    def _shortest(self) -> tuple[_Key, ...]:
        """The keys, less each column that can hold only one value."""
        return tuple(key.less(self._held) for key in self._keys)

    @property
    def any(self) -> Keys:
        return tuple(key.parts for key in self._shortest())

    @property
    def whole(self) -> Keys:
        """The keys that hold for the rows with a NULL in one too."""
        found = self._shortest()
        return tuple(k.parts for k in found if k.can_repeat.isdisjoint(k.parts))

    @property
    def one_row(self) -> bool:
        return () in self.any

    def filter(self, conditions: tuple[Condition, ...]) -> None:
        self._held |= _held(conditions)
        self._spread()

    def join(self, kind: str, source: SourceKeys, on: tuple[Expression, str]) -> None:
        """Add a source, whose rows are matched where the two in on are equal."""
        if kind == "full":
            # the new rows that matched nothing have NULL in what was held
            mine, self._held = self._shortest(), set()
            both = (key.beside(new) for key in mine for new in source.keys[:1])
            self._keys = tuple(key for key in both if key.parts)
        else:
            # a row found by its whole key adds no rows
            found = (key.less({on[1]}) for key in source.keys)
            fewest = sorted(found, key=lambda key: len(key.parts))[:1]
            self._keys = tuple(key.beside(new) for key in self._keys for new in fewest)
        self._sources.append(source)
        self._pairs.append(set(on))
        self._inner_only &= kind == "inner"
        self._spread()

    def limit(self, n: int, per: tuple[Expression, ...] = ()) -> None:
        if n <= 1:
            self._keys = (*self._keys, _Key(per))

    def grouped(self, named: tuple[tuple[str, Expression], ...]) -> RowKeys:
        """The keys of one row for each value of these, by the names they have there."""
        columns = {each for each in self._held if isinstance(each, str)}
        differ = tuple(
            name
            for name, key in named
            if key not in self._held and not columns.issuperset(columns_in(key))
        )
        key = _Key(() if self.one_row else differ)
        return RowKeys(SourceKeys(frozenset(name for name, _ in named), (key,)))

    def _spread(self) -> None:
        """Hold every column that a join or a whole key holds to one value too."""
        before = -1
        while before < len(self._held):
            before = len(self._held)
            for source in self._sources:
                # an outer join can put NULLs beside the row of a one-row source
                if any(
                    self._held.issuperset(key.parts)
                    for key in source.keys
                    if key.parts or self._inner_only
                ):
                    self._held |= source.columns
            for pair in self._pairs:
                if pair & self._held:
                    self._held |= pair


def _held(conditions: tuple[Condition, ...]) -> set[Expression]:
    """What these conditions hold to one value."""
    held: set[Expression] = set()
    for each in conditions:
        if isinstance(each, AllOf):
            held |= _held(each.conditions)
        elif isinstance(each, tuple):
            tested, op, value = each
            if op == "=" and of_the_row(value) is None:
                held.add(tested)
    return held
