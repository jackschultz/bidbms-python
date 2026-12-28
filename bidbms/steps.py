"""The steps of a query, as they were written.

resolve.py works out what each one reads, from the steps before it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .aggregates import NamedAggregates
from .conditions import Condition
from .functions import Expression, Named
from .windows import OrderTerm


@dataclass(frozen=True)
class JoinTable:
    method: str  # join, left_join or full_join
    table: Any  # its name, or a named query
    on: tuple[str, str]


@dataclass(frozen=True)
class Where:
    condition: Condition
    method: str = "where"


@dataclass(frozen=True)
class GroupBy:
    keys: Named
    method: str = "group_by"


@dataclass(frozen=True)
class AddTotals:
    totals: NamedAggregates
    method: str = "aggregate"


@dataclass(frozen=True)
class Select:
    items: Named
    method: str = "select"


@dataclass(frozen=True)
class OrderBy:
    term: OrderTerm
    method: str = "order_by"


@dataclass(frozen=True)
class TakeRows:
    """limit(n), or limit(n, per=...)."""

    n: int
    per: tuple[Expression, ...] | None = None
    method: str = "limit"


@dataclass(frozen=True)
class SkipRows:
    n: int
    method: str = "offset"


Step = (
    JoinTable | Where | GroupBy | AddTotals | Select | OrderBy | TakeRows | SkipRows
)


def names_given(step: Step) -> tuple[str, ...]:
    """The names a step adds, which only the steps after it can read."""
    match step:
        case JoinTable(_, table):
            return (table if isinstance(table, str) else table.name,)
        case GroupBy(named) | Select(named):
            return tuple(name for name, item in named if name != item)
        case AddTotals(totals):
            return tuple(name for name, _ in totals)
    return ()
