"""Every place an engine is allowed to differ from its reference, and why.

DIFFERENCES.md is written from this list, and a test keeps the two in step."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from .shapes import (
    SET_OPERATORS,
    Call,
    Crashed,
    Group,
    Insert,
    InsertMany,
    Math,
    Number,
    Outcome,
    Query,
    Read,
    Refused,
    Rows,
    Step,
    Update,
    Upsert,
    Window,
    conditions_in,
    expressions_in,
)

KINDS = {
    "pick": "bidbms does it another way on purpose",
    "limit": "The reference cannot do what the API allows",
    "open": "Found by the suite and not decided yet",
}


@dataclass(frozen=True)
class Difference:
    id: str
    kind: str  # pick, limit or open
    engine: str  # the engine that differs, or * for every engine
    reference: str  # the reference it differs from, or * for every reference
    engine_does: str
    reference_does: str
    why: str
    covers: Callable[[Step, Outcome, Outcome], bool]
    parts_ways: bool = False  # afterwards the two hold different rows


def _texts_written(step: Step) -> list[object]:
    if isinstance(step, Insert | Update | Upsert):
        return list(step.values.values())
    if isinstance(step, InsertMany):
        return [v for row in step.rows for v in row.values()]
    return []


def _filter_values(step: Step) -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for _, op, value in conditions_in(getattr(step, "where", ())):
        if not isinstance(value, Read):
            out += [(op, v) for v in (value if op in SET_OPERATORS else (value,))]
    return out


def _answered(outcome: Outcome) -> bool:
    return isinstance(outcome, Rows | Number)


def _nul_character(step: Step, got: Outcome, want: Outcome) -> bool:
    values = _texts_written(step) + [v for _, v in _filter_values(step)]
    has_nul = any(isinstance(v, str) and "\x00" in v for v in values)
    return has_nul and _answered(got) and want == Refused("bad_value")


def _upsert_null_key(step: Step, got: Outcome, want: Outcome) -> bool:
    keyless = isinstance(step, Upsert) and None in [step.values[c] for c in step.key]
    return keyless and isinstance(got, Refused) and want == Number(1)


def _percentile_digits(step: Step, got: Outcome, want: Outcome) -> bool:
    if not isinstance(step, Read) or not isinstance(got, Rows):
        return False
    exact = {a.alias for a in step.aggregates if a.func == "percentile"}
    rounded = tuple(
        tuple(
            Decimal(format(v, ".15g")) if c in exact and isinstance(v, Decimal) else v
            for c, v in zip(got.columns, row, strict=True)
        )
        for row in got.rows
    )
    return rounded == getattr(want, "rows", None)


def _equals_null(step: Step, got: Outcome, want: Outcome) -> bool:
    compared = any(
        v is None and op in ("=", "!=", "in", "not in")
        for op, v in _filter_values(step)
    )
    return compared and isinstance(got, Refused) and _answered(want)


def _not_in_nullable(step: Step, got: Outcome, want: Outcome) -> bool:
    def keeps_nulls(inner: Read) -> bool:
        return not any(op == "is not" for _, op, _ in conditions_in(inner.where))

    asked = any(
        op == "not in" and isinstance(value, Read) and keeps_nulls(value)
        for _, op, value in conditions_in(getattr(step, "where", ()))
    )
    return asked and got == Refused("null_in_not_in") and _answered(want)


def _offset_alone(step: Step, got: Outcome, want: Outcome) -> bool:
    if isinstance(step, Query):
        pages = [given for method, given in step.in_order() if method == "page"]
        alone = any("limit" not in page for page in pages)
    else:
        paged = isinstance(step, Read) and step.offset is not None
        alone = paged and step.limit is None
    return alone and _answered(got) and isinstance(want, Crashed)


def _patterns(step: Step, *ops: str) -> list[str]:
    return [v for op, v in _filter_values(step) if op in ops and isinstance(v, str)]


def _like_backslash(step: Step, got: Outcome, want: Outcome) -> bool:
    patterns = _patterns(step, "like", "ilike")
    return any("\\" in p for p in patterns) and _answered(got) and _answered(want)


def _like_regex(pattern: str) -> re.Pattern[str]:
    """A LIKE pattern as a regex: % is any run of characters and _ is any one."""
    parts = {"%": ".*", "_": "."}
    return re.compile("".join(parts.get(c, re.escape(c)) for c in pattern), re.DOTALL)


def _second_lowercase(step: Step, got: Outcome, want: Outcome) -> bool:
    """Rows only the engine has, none of which match once both sides are lowercased."""
    if not (isinstance(got, Rows) and isinstance(want, Rows)):
        return False
    # An ilike inside a group is left out, since a row can match without it.
    alone = [f for f in getattr(step, "where", ()) if not isinstance(f, Group)]
    ilikes = [(c, p) for c, op, p in alone if op == "ilike"]
    extra = Counter(got.rows) - Counter(want.rows)
    missing = Counter(want.rows) - Counter(got.rows)
    if not ilikes or not extra or missing:
        return False
    if any(c not in got.columns for c, _ in ilikes):
        return False

    def by_lowercase(row: tuple) -> bool:
        values = [(row[got.columns.index(c)], p) for c, p in ilikes]
        return all(
            isinstance(v, str) and _like_regex(p.lower()).fullmatch(v.lower())
            for v, p in values
        )

    return not any(by_lowercase(row) for row in extra)


def _float_underflow(step: Step, got: Outcome, want: Outcome) -> bool:
    math = (each for each in expressions_in(step) if isinstance(each, Math))
    by = any(each.op in "*/" for each in math)
    return by and _answered(got) and want == Refused("bad_value")


def _any_total_over(step: Step, got: Outcome, want: Outcome) -> bool:
    unlike = ("count_distinct", "percentile")
    windows = (each for each in expressions_in(step) if isinstance(each, Window))
    asked = any(each.func in unlike for each in windows)
    return asked and isinstance(got, Rows) and isinstance(want, Crashed)


def _shifts_a_key(step: Step, got: Outcome, want: Outcome) -> bool:
    if not isinstance(step, Update):
        return False
    worked_out = any(isinstance(v, (Call, Math)) for v in step.values.values())
    taken = want == Refused("duplicate_key")
    return worked_out and isinstance(got, Number) and taken


DIFFERENCES: tuple[Difference, ...] = (
    Difference(
        id="nul-character",
        kind="limit",
        engine="*",
        reference="postgresql",
        engine_does="Stores text holding the NUL character (U+0000).",
        reference_does="Refuses it: a PostgreSQL text value cannot hold NUL.",
        why=(
            "NUL is a character like any other in a Python str and in a CSV "
            "file. PostgreSQL's limit comes from its C strings."
        ),
        covers=_nul_character,
        parts_ways=True,
    ),
    Difference(
        id="equals-null",
        kind="pick",
        engine="bidbms",
        reference="*",
        engine_does=(
            "Refuses a comparison with NULL written as = or != or inside an "
            "in list, and points to is and is not."
        ),
        reference_does="Runs it. The comparison is never true, so no row matches.",
        why=(
            "A query that can never match is a mistake nearly every time. "
            "bidbms says so when the query is written."
        ),
        covers=_equals_null,
    ),
    Difference(
        id="not-in-nullable-subquery",
        kind="pick",
        engine="bidbms",
        reference="*",
        engine_does=(
            "Refuses not in with a query whose column can hold NULL, and says "
            "to filter the NULLs out of that query."
        ),
        reference_does="Runs it. One NULL in the query's answer, and no row matches.",
        why=(
            "The rows go missing with no error, on the day the first NULL is "
            "stored. Filtering NULLs out is what the person meant."
        ),
        covers=_not_in_nullable,
    ),
    Difference(
        id="upsert-null-key",
        kind="pick",
        engine="bidbms",
        reference="*",
        engine_does="Refuses an upsert with NULL in the key it finds the row by.",
        reference_does="Inserts a row every time, since NULL is never equal to NULL.",
        why=(
            "The person asked for one row and gets another copy on each call. "
            "insert says plainly what that does."
        ),
        covers=_upsert_null_key,
        parts_ways=True,
    ),
    Difference(
        id="percentile-digits",
        kind="limit",
        engine="*",
        reference="postgresql",
        engine_does="Keeps every digit of a percentile of ints or decimals.",
        reference_does=(
            "Turns the values into floats first, so past about 15 digits the "
            "answer is close and not exact."
        ),
        why="PERCENTILE_CONT is defined only for floats and intervals there.",
        covers=_percentile_digits,
    ),
    Difference(
        id="float-underflow",
        kind="pick",
        engine="*",
        reference="postgresql",
        engine_does="Answers 0 when a float is multiplied to less than any float.",
        reference_does="Refuses it, as it does a float too large.",
        why="0 is the nearest float there is, and what every language answers.",
        covers=_float_underflow,
    ),
    Difference(
        id="any-total-over-a-window",
        kind="limit",
        engine="*",
        reference="postgresql",
        engine_does="Takes any total over a window, such as a median by author.",
        reference_does="Refuses COUNT(DISTINCT) and PERCENTILE_CONT there.",
        why=(
            "A median beside each row is a fair question, and in PostgreSQL it "
            "takes a second query and a join."
        ),
        covers=_any_total_over,
    ),
    Difference(
        id="update-shifts-a-key",
        kind="pick",
        engine="bidbms",
        reference="*",
        engine_does=(
            "Checks a key once every row has changed, so adding 1 to every id "
            "works."
        ),
        reference_does=(
            "Checks each row as it changes, and refuses the first one whose new "
            "id is still another row's old one."
        ),
        why=(
            "No two rows share a key at the end, which is what the SQL standard "
            "asks. Whether PostgreSQL refuses depends on the order of its rows."
        ),
        covers=_shifts_a_key,
        parts_ways=True,
    ),
    Difference(
        id="offset-with-no-limit",
        kind="limit",
        engine="bidbms sql()",
        reference="sqlite",
        engine_does="Prints OFFSET with no LIMIT, which is standard SQL.",
        reference_does="Refuses it: SQLite takes an OFFSET only after a LIMIT.",
        why=(
            "OFFSET alone runs on PostgreSQL. Printing a LIMIT too large to "
            "reach in front of it would run on both, and bidbms does not."
        ),
        covers=_offset_alone,
    ),
    Difference(
        id="ilike-second-lowercase",
        kind="open",
        engine="*",
        reference="postgresql",
        engine_does=(
            "A few capital letters have two lowercase forms: S has s and "
            "\u017f, and \u03a3 has \u03c3 and \u03c2. ilike treats both "
            "forms as the same letter, so congress matches Congre\u017fs."
        ),
        reference_does=(
            "ILIKE lowercases both sides, and the lowercase of \u017f is "
            "\u017f, so the two forms stay different letters."
        ),
        why=(
            "Not decided. bidbms's rule is the one Python's regular "
            "expressions use, which joins every form of a letter. "
            "PostgreSQL's joins a letter only with its own lowercase."
        ),
        covers=_second_lowercase,
    ),
    Difference(
        id="like-backslash-in-printed-sql",
        kind="open",
        engine="bidbms sql()",
        reference="postgresql",
        engine_does=(
            "Prints LIKE ? with no ESCAPE clause, though in bidbms a "
            "backslash in a pattern is a plain character."
        ),
        reference_does=(
            "Reads the backslash as an escape, so the printed SQL matches "
            "other rows than bidbms did."
        ),
        why=(
            "Not decided. PostgreSQL reads a backslash as an escape unless "
            "the query says ESCAPE '', and SQLite refuses ESCAPE ''."
        ),
        covers=_like_backslash,
    ),
)


def find(
    engine: str, reference: str, step: Step, got: Outcome, want: Outcome
) -> Difference | None:
    for d in DIFFERENCES:
        if d.engine not in ("*", engine) or d.reference not in ("*", reference):
            continue
        if d.covers(step, got, want):
            return d
    return None


def render() -> str:
    """DIFFERENCES.md, as this list says it."""
    lines = [
        "# Where an engine differs from its reference",
        "",
        "Written from `conformance/differences.py`. Any other difference fails.",
        "",
    ]
    for d in DIFFERENCES:
        engine = "Every engine" if d.engine == "*" else f"`{d.engine}`"
        reference = "any reference" if d.reference == "*" else f"`{d.reference}`"
        lines += [
            f"## `{d.id}`",
            "",
            f"{engine}, against {reference}. {KINDS[d.kind]}.",
            "",
            f"- **The engine:** {d.engine_does}",
            f"- **The reference:** {d.reference_does}",
            f"- **Why:** {d.why}",
            "",
        ]
    return "\n".join(lines)
