"""What to write instead, for the calls people try that bidbms takes another way.

The examples use the tables of docs/api.md, and a test runs them."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

LOAN_ORDER = 'order_by=["lent_at", "id"]'
OR = '(("pages", ">", 600), ("author_id", "=", 2))'

# For each kind of thing, the names tried on it, what to write, and more about it.
INSTEAD: dict[str, tuple[tuple[str, str, str], ...]] = {
    "Query": (
        (
            "having",
            '.group_by("author_id").aggregate(books=fn.count()).where("books", ">", 1)',
            ", since steps take effect in the order they are written",
        ),
        (
            "qualify",
            '.select("title", place=fn.rank(order_by="pages")).where("place", "=", 1)',
            ", since steps take effect in the order they are written",
        ),
        (
            "or_ or_where where_or where_any any_of",
            f".where(any_of{OR})",
            ", with any_of from bidbms",
        ),
        (
            "and_ and_where filter filter_by",
            '.where("pages", ">", 600)',
            ", with one more .where(...) for each condition that must also match",
        ),
        (
            "distinct unique",
            '.group_by("person").all()',
            ", which has one row for each person",
        ),
        (
            "one one_or_none scalar",
            '.select("title").order_by("id").first()',
            ", which is a row as a dict, or None when there is no row",
        ),
        (
            "as_ alias named subquery",
            'db.table(query.as_table("long_books"))',
            " to use a query as a table",
        ),
        (
            "insert_ignore insert_or_ignore get_or_create get_or_insert on_conflict",
            'db.table("authors").upsert("name", name="Han Kang")',
            ", which updates the row with that name, or inserts one",
        ),
    ),
    "A named query": (
        (
            "select where join left_join group_by aggregate order_by limit all first",
            'db.table(query.as_table("long_books")).select("title")',
            ", since it stands where a table goes",
        ),
    ),
    "BIDBMS": (
        (
            "from_ from_query query select",
            'db.table(query.as_table("long_books")).select("title")',
            ", or add the next step to the query itself",
        ),
    ),
    "fn": (
        (
            "row_number",
            'fn.rank(per="book_id", order_by=[("lent_at", "desc"), "id"])',
            ". With the key at the end of the order, it numbers the rows 1, 2, 3",
        ),
        (
            "dense_rank",
            'fn.running_count_distinct("pages", order_by=["pages", "id"])',
            ", or fn.rank(), which leaves a gap after a tie",
        ),
        (
            "lag",
            f'fn.previous("lent_at", per="person", {LOAN_ORDER})',
            ", or leave out per for the row before of anyone's",
        ),
        (
            "lead",
            f'fn.next("lent_at", per="person", {LOAN_ORDER})',
            ", or leave out per for the row after of anyone's",
        ),
        (
            "running_total cumulative_sum cumsum",
            'fn.running_sum("pages", order_by="id")',
            "",
        ),
        (
            "days_between date_diff datediff",
            'col("returned_at") - col("lent_at")',
            ", which is a number of days",
        ),
    ),
    "A total": (
        (
            "per over of of_each by partition_by of_all",
            'fn.avg("pages", per="author_id")',
            ", or with of_all=True for every row",
        ),
        (
            "order_by running so_far",
            'fn.running_sum("pages", order_by="id")',
            ', or with per="author_id" to start again for each author',
        ),
        (
            "where filter",
            '.where("returned_at", "is", None).group_by("person")'
            ".aggregate(open=fn.count())",
            ", which leaves the other rows out before they are counted",
        ),
        ("as_ alias label", '.aggregate(pages=fn.sum("pages"))', ""),
    ),
    "A window function": (
        (
            "per over partition_by by of of_each",
            'fn.rank(per="author_id", order_by=["pages", "id"])',
            "",
        ),
        (
            "order_by so_far",
            'fn.running_sum("pages", per="author_id", order_by="id")',
            "",
        ),
        (
            "where filter",
            '.select("title", place=fn.rank(order_by="pages")).where("place", "=", 1)',
            "",
        ),
        ("as_ alias label", '.select("id", place=fn.rank(order_by="pages"))', ""),
    ),
    "A column": (
        (
            "is_ is_null isnull is_not is_not_null in_ isin not_in like ilike between",
            '.where("returned_at", "is", None)',
            ". A condition is a column, an operator and a value",
        ),
        ("asc desc", '.order_by("pages", "desc")', ""),
        ("as_ alias label", '.select("id", length=col("pages"))', ""),
    ),
    "bidbms": (("or_ and_", f"any_of{OR}", ", or all_of(...), inside where()"),),
}

COLUMN_TYPES = (
    'A column is a type, such as "text", or a Column, from bidbms. '
    'Column("text", nullable=True, default=None) can be left out of an insert and is '
    'then NULL, and Column("int", default=db.create_sequence("loan_ids")) numbers '
    "itself"
)
CREATE_TABLE = (
    'create_table("loans", {"id": "int", "book_id": "int", "person": "text"}, '
    'primary_key="id", unique=[("book_id", "person")], '
    f'foreign_keys={{"book_id": ("books", "id")}}). {COLUMN_TYPES}'
)


def instead_of(kind: str, name: str) -> str:
    """That this kind of thing has no such name, and what to write if that is known."""
    for names, code, more in INSTEAD[kind]:
        if name in names.split():
            return f"{kind} has no {name}(). Write {code}{more}"
    return f"{kind} has no {name}()"


class Explained:
    """Answers a name it doesn't have with what to write instead."""

    _kind: ClassVar[str]  # its key in INSTEAD

    if not TYPE_CHECKING:  # or a type checker would accept any name

        def __getattr__(self, name: str) -> Any:
            message = instead_of(self._kind, name)
            # given the thing, Python adds the nearest name it has, which can mislead
            near = None if ". Write " in message else self
            raise AttributeError(message, name=name, obj=near)


def written[**P, T](example: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Answer arguments that don't fit this function with a call that does."""

    def explain(function: Callable[P, T]) -> Callable[P, T]:
        @functools.wraps(function)
        def call(*args: P.args, **kwargs: P.kwargs) -> T:
            try:
                return function(*args, **kwargs)
            except TypeError:
                why = _misfit(function, args, kwargs)
                if not why:
                    raise
            name = example.partition("(")[0].lstrip(".")
            raise TypeError(f"{name}(): {why}. Write {example}")

        return call

    return explain


def _misfit(function: Callable[..., Any], args: Any, kwargs: Any) -> str:
    """How the arguments don't fit, or nothing if it was refused for something else."""
    try:
        inspect.signature(function).bind(*args, **kwargs)
    except TypeError as error:
        return str(error)
    return ""
