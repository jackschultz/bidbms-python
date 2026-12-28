"""limit(per=...), functions, arithmetic and windows: what they refuse, print and
plan. Their answers are checked against PostgreSQL in conformance/."""

import tempfile
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from bidbms import BIDBMS, Column, Query, col, fn
from bidbms.functions import FUNCTIONS, Call
from tests.reversed_rows import reverse_rows

setUpModule = reverse_rows


class TestQuestions(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = db = BIDBMS(folder.name)
        db.create_table(
            "reads",
            {"id": "int", "book": "text", "day": "date", "at": "instant", "n": "int"},
            primary_key="id",
        )
        self.reads = db.table("reads")
        at = datetime(2026, 1, 1, tzinfo=UTC)
        for i, book in enumerate("aabbb", start=1):
            day = date(2024 + i % 2, 8, i)
            self.reads.insert(id=i, book=book, day=day, at=at, n=i)

    def test_limit_per_sorts_once_and_reads_the_columns_it_needs(self) -> None:
        last = self.reads.order_by("day", "desc").limit(1, per="book").select("id")
        self.assertEqual(last.all(), [{"id": 5}, {"id": 1}])
        self.assertEqual(
            last.explain().splitlines(),
            [
                "Project (columns=id)",
                "-> Limit (count=1, per=book)",
                "  -> Sort (by=day DESC NULLS LAST)",
                "    -> Scan (table=reads, columns=id, book, day)",
            ],
        )

    def test_limit_per_prints_the_sql_that_numbers_the_rows(self) -> None:
        last = self.reads.order_by("day", "desc").limit(1, per="book").select("n")
        self.assertEqual(
            last.sql()[0],
            "SELECT n FROM (SELECT n, day, ROW_NUMBER() OVER "
            "(PARTITION BY book ORDER BY day DESC NULLS LAST) AS n_ FROM reads) "
            "AS numbered WHERE n_ <= 1 ORDER BY day DESC NULLS LAST",
        )

    def test_limit_per_is_refused_where_a_limit_is(self) -> None:
        per_book = self.reads.limit(1, per="book")
        with self.assertRaisesRegex(ValueError, "with no order_by"):
            per_book.select("*").all()
        with self.assertRaisesRegex(ValueError, "limit"):
            per_book.where("id", "=", 1).delete()
        with self.assertRaisesRegex(ValueError, "Unknown column: nope"):
            self.reads.order_by("id").limit(1, per="nope").select("*").all()
        with self.assertRaisesRegex(ValueError, "must appear in group_by"):
            self.reads.group_by("book").order_by("book").limit(1, per="n").select(
                "book"
            ).all()

    def test_a_group_of_one_row_can_join_as_a_key(self) -> None:
        last = self.reads.order_by("day", "desc").limit(1, per="book")
        table = last.select("book", "id").as_table("last")
        one = self.reads.where("reads.id", "=", 4)
        joined = one.join(table, on=("reads.book", "last.book")).select("last.id")
        self.assertEqual(joined.first(), {"id": 5})

    def test_a_function_runs_in_the_node_that_needs_it(self) -> None:
        year = fn.year("day")
        rows = self.reads.where(year, ">", 2023).order_by(year).limit(1, per=year)
        self.assertEqual(
            rows.select("id", month=fn.month("day")).explain().splitlines(),
            [
                "Project (columns=id, CAST(EXTRACT(MONTH FROM day) AS INT) AS month)",
                "-> Limit (count=1, per=CAST(EXTRACT(YEAR FROM day) AS INT))",
                "  -> Sort (by=CAST(EXTRACT(YEAR FROM day) AS INT) ASC NULLS LAST)",
                "    -> Filter (CAST(EXTRACT(YEAR FROM day) AS INT) > 2023)",
                "      -> Scan (table=reads, columns=id, day)",
            ],
        )
        months = self.reads.aggregate(months=fn.count_distinct(fn.month("day")))
        self.assertEqual(
            months.select("*").explain().splitlines()[1:],
            [
                "-> Aggregate (COUNT(DISTINCT CAST(EXTRACT(MONTH FROM day) AS INT)) "
                "AS months)",
                "  -> Scan (table=reads, columns=day)",
            ],
        )

    def test_a_function_runs_once_a_row_in_each_node(self) -> None:
        seen: list[date] = []

        def year(day: date) -> int:
            seen.append(day)
            return day.year

        with patch.dict(FUNCTIONS["year"].versions, {("date",): ("int", year)}):
            self.reads.select("id", y=fn.year("day")).order_by("y").all()
        self.assertEqual(len(seen), 2 * 5)  # Sort and Project, for 5 rows

    def test_order_by_and_per_take_a_name_that_select_gives(self) -> None:
        # n is a column too, and the name in select comes first, as in SQL
        named = self.reads.select("id", n=fn.year("day")).order_by("n", "desc")
        year = "CAST(EXTRACT(YEAR FROM day) AS INT)"
        self.assertEqual(
            named.sql()[0],
            f"SELECT id, {year} AS n FROM reads ORDER BY n DESC NULLS LAST",
        )
        per_year = named.limit(1, per="n")
        self.assertEqual({row["n"] for row in per_year.all()}, {2025, 2024})
        self.assertEqual(
            per_year.sql()[0],
            f"SELECT id, {year} AS n FROM (SELECT id, day, ROW_NUMBER() OVER "
            f"(PARTITION BY {year} ORDER BY {year} DESC NULLS LAST) AS n_ FROM reads) "
            "AS numbered WHERE n_ <= 1 ORDER BY n DESC NULLS LAST",
        )

    def test_a_name_in_select_is_worked_out_once_for_all_that_read_it(self) -> None:
        above = self.reads.select(
            more=col("n") - col("average"), average=fn.avg("n", per="book")
        ).where(col("more") + col("average"), ">", 0)
        self.assertEqual(above.order_by("more").explain().count("AVG(n)"), 1)

    def test_a_column_comes_before_a_name_in_select(self) -> None:
        rows = self.reads.select("id", n=col("n") + 1, double=col("n") * 2)
        plain = self.reads.select("id", double=col("n") * 2).order_by("id").all()
        got = rows.order_by("id").all()
        self.assertEqual([r["double"] for r in got], [r["double"] for r in plain])
        text, _ = rows.sql()
        self.assertIn("n + 1 AS n, n * 2 AS double", text)

    def test_names_in_select_that_need_each_other_are_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "work these out: a needs b needs a"):
            self.reads.select(a=col("b") + 1, b=col("a") + 1).all()
        with self.assertRaisesRegex(ValueError, "Unknown column: a "):
            self.reads.select(a=col("a") + 1).all()

    def test_one_value_of_a_function_is_not_one_value_of_its_column(self) -> None:
        in_2025 = fn.year("day"), "=", 2025
        for many in (
            self.reads.where(*in_2025),
            self.reads.where("id", "=", fn.month("day")),
            self.reads.where(*in_2025).group_by("day"),
        ):
            with self.assertRaisesRegex(ValueError, "with no order_by"):
                many.select("day").first()
        one_group = self.reads.where(*in_2025).group_by(year=fn.year("day"))
        self.assertEqual(one_group.select("*").first(), {"year": 2025})
        one_day = self.reads.where("day", "=", date(2025, 8, 1))
        one_group = one_day.group_by(year=fn.year("day"))
        self.assertEqual(one_group.select("*").first(), {"year": 2025})

    def test_a_function_named_like_a_key_is_not_a_key(self) -> None:
        months = self.reads.select(id=fn.month("day")).as_table("months")
        with self.assertRaisesRegex(ValueError, "with no order_by"):
            self.reads._db.table(months).where("id", "=", 8).select("*").first()
        last = self.reads.order_by("day", "desc").limit(1, per=fn.year("day"))
        years = last.select("id", year=fn.year("day")).as_table("years")
        in_2024 = self.reads._db.table(years).where("year", "=", 2024)
        self.assertEqual(in_2024.select("id").first(), {"id": 4})

    def test_a_function_says_what_it_takes(self) -> None:
        reads, year = self.reads, fn.year("day")
        for run, message in (
            (lambda: reads.group_by(year), "by name, as in year=fn.year('day')"),
            (lambda: reads.select(year), "by name, as in year=fn.year('day')"),
            (lambda: reads.group_by(year="day"), "such as fn.year"),
            (lambda: reads.select(year="day"), "such as fn.year"),
            (lambda: fn.year("at"), "at is instant, whose date depends on the time"),
            (lambda: fn.month("n"), "fn.month() takes a date column: n is int"),
            (lambda: fn.month(year), "takes a date column: fn.year('day') is int"),
            (lambda: fn.year("nope"), "Unknown column: nope"),
            (lambda: fn.year(fn.max("day")), "or a function of one, not fn.max('day')"),
            (lambda: fn.sum(fn.sum("n")), "or a function of one, not fn.sum('n')"),
            (lambda: fn.date_trunc("day", "hour"), "'quarter', 'month', 'week', not"),
            (lambda: reads.where(fn.max("n"), "=", 1), "name it in aggregate()"),
            (lambda: reads.where("n", "=", fn.max("n")), "name it in aggregate()"),
            (lambda: reads.order_by(fn.count()), "name it in aggregate()"),
            (lambda: reads.limit(1, per=fn.count()), "name it in aggregate()"),
            (lambda: reads.where("book", "=", year), "book is text and fn.year('day')"),
            (lambda: reads.where(year, "=", "2025"), "fn.year('day') must be int"),
            (lambda: reads.where(year, "like", "2%"), "a text column: fn.year('day')"),
            (lambda: reads.where("book", "like", year), "text (str), not a function"),
            (
                lambda: reads.group_by("book").order_by(year),
                "'day' must appear in group_by()",
            ),
            (
                lambda: reads.join(
                    reads.select("id").as_table("r"), on=("reads.id", "r.id")
                ),
                "in a join, name each column as table.column",
            ),
        ):
            with self.subTest(message=message):
                with self.assertRaises((TypeError, ValueError)) as caught:
                    made = run()
                    query = made if isinstance(made, Query) else reads
                    chosen = made if isinstance(made, Call) else year
                    query.select(chosen=chosen).all()
                self.assertIn(message, str(caught.exception))

    def test_a_function_that_can_be_null_is_refused_in_not_in(self) -> None:
        columns = {"id": "int", "day": Column("date", nullable=True)}
        self.reads._db.create_table("plans", columns, primary_key="id")
        plans = self.reads._db.table("plans")
        plans.insert(id=1, day=None)
        years = plans.select(year=fn.year("day"))
        for nullable in (years, years.where(fn.year("day"), "is distinct from", 2020)):
            found = self.reads.where("n", "not in", nullable).select("n")
            with self.assertRaisesRegex(ValueError, r"\.where\('year', 'is not', None"):
                found.all()
        dated = years.where("year", "is not", None)
        found = self.reads.where("n", "not in", dated).select("n")
        self.assertEqual(len(found.all()), 5)

    def test_a_percentile_is_from_0_to_1_of_a_number(self) -> None:
        for fraction in (90, -0.1, True, "0.5", float("nan")):
            with self.subTest(fraction), self.assertRaisesRegex(ValueError, "0 to 1"):
                fn.percentile("n", fraction)  # type: ignore[arg-type]
        with self.assertRaisesRegex(TypeError, "book"):
            self.reads.aggregate(middle=fn.median("book")).select("*").all()

    def test_windows_that_are_alike_share_a_node_and_a_sort(self) -> None:
        by_day = ["day", "id"]
        numbered = self.reads.select(
            "id",
            place=fn.rank(per="book", order_by=by_day),
            days=col("day") - fn.previous("day", per="book", order_by=by_day),
            of=fn.count(of_all=True),
        )
        self.assertEqual(
            numbered.where("place", "<", 3).order_by("place", "desc").explain(),
            "Project (columns=id, place, day - lag AS days, of)\n"
            "-> Sort (by=place DESC NULLS LAST)\n"
            "  -> Filter (place < 3)\n"
            "    -> WindowAgg (COUNT(*) AS of)\n"
            "      -> WindowAgg (per=book; by=day ASC NULLS LAST, id ASC NULLS LAST; "
            "RANK() AS place, LAG(day) AS lag)\n"
            "        -> Sort (by=book ASC NULLS LAST, day ASC NULLS LAST, "
            "id ASC NULLS LAST)\n"
            "          -> Scan (table=reads, columns=id, book, day)",
        )

    def test_rows_already_in_order_are_not_sorted_again(self) -> None:
        so_far = self.reads.select(
            "id", s=fn.running_sum("n", per="book", order_by=["day", "id"])
        )
        for order, sorts in (
            (("book",), 1),
            (("book", "day"), 1),
            (("day",), 2),
            (("book", "id"), 2),
        ):
            # keep() leaves the rows in the order they were in
            query = so_far.where("s", ">", 0)
            for name in order:
                query = query.order_by(name)
            with self.subTest(order=order):
                self.assertEqual(query.explain().count("Sort ("), sorts)

    def test_a_window_counts_its_groups_and_the_largest(self) -> None:
        for rows, shown in ((5, "groups=2, buffered=3,"), (3, "groups=2, buffered=2,")):
            query = self.reads.where("id", "<=", rows).select(
                n=fn.rank(per="book", order_by="id")
            )
            self.assertIn(shown, query.explain(analyze=True))

    def test_a_window_and_a_column_with_one_name_stay_apart(self) -> None:
        # the cell of previous can't be called n, or the total of n would read it
        both = self.reads.order_by("id").select(
            n=fn.previous("n", order_by="id"), all=fn.sum("n", of_all=True)
        )
        self.assertEqual(both.first(), {"n": None, "all": 15})

    def test_per_takes_a_column_or_a_list_of_them(self) -> None:
        for per, wanted in (("book", [1, 2, 1, 2, 3]), (["book", "day"], [1] * 5)):
            place = fn.rank(per=per, order_by="id")
            found = self.reads.select(place=place).order_by("id").all()
            with self.subTest(per=per):
                self.assertEqual([row["place"] for row in found], wanted)

    def test_a_total_with_no_rows_named_is_refused_after_a_group(self) -> None:
        # SQL reads COUNT(*) here as the rows of each group, and not as the groups
        books = self.reads.group_by("book").aggregate(reads=fn.count())
        for run in (
            lambda: books.where(fn.count(), ">", 2),
            lambda: books.order_by(fn.count(), "desc"),
        ):
            with self.assertRaisesRegex(TypeError, "name it in aggregate"):
                run()

    def test_every_total_has_a_running_one(self) -> None:
        for name in ("count", "count_distinct", "sum", "avg", "min", "max", "median"):
            with self.subTest(name):
                running = getattr(fn, f"running_{name}")("n", order_by="id")
                last = self.reads.select("id", x=running).order_by("id", "desc")
                total = self.reads.aggregate(x=getattr(fn, name)("n")).select("*")
                row, whole = last.first(), total.first()
                assert row and whole
                self.assertEqual(row["x"], whole["x"])

    def test_a_count_of_different_values_so_far_ranks_with_no_gaps(self) -> None:
        dense = fn.running_count_distinct("book", order_by=["book", "id"])
        found = self.reads.select(place=dense).order_by("id").all()
        self.assertEqual([row["place"] for row in found], [1, 1, 2, 2, 2])

    def test_an_order_that_can_tie_is_refused_with_the_key_to_add(self) -> None:
        self.db.create_table(
            "cards",
            {"id": "int", "code": Column("text", nullable=True), "shelf": "text"},
            primary_key="id",
            unique=["code"],
        )
        cards, reads = self.db.table("cards"), self.reads
        shelves = cards.group_by("shelf").aggregate(cards=fn.count()).select("*")
        per_shelf = self.db.table(shelves.as_table("per_shelf"))
        codes = self.db.table(cards.select("code").as_table("codes"))
        joined = reads.join("cards", on=("reads.n", "cards.id"))
        for query, order, wanted in (
            (reads, "day", "order_by=['day', 'id']"),
            (reads, ("day", "desc"), "order_by=[('day', 'desc'), 'id']"),
            (reads, ("day", "asc", "first"), "[('day', 'asc', 'first'), 'id']"),
            (per_shelf, "cards", "order_by=['cards', 'shelf']"),
            (joined, "cards.id", "order_by=['cards.id', 'reads.id']"),
            # a unique column can be NULL in many rows
            (cards, "code", "order_by=['code', 'id']"),
            (codes, "code", "select a key of the table"),
        ):
            asked = query.select(x=fn.running_count(order_by=order))
            with (
                self.subTest(wanted=wanted),
                self.assertRaises(ValueError) as caught,
            ):
                asked.all()
            self.assertIn(wanted, str(caught.exception))
        for query, settled in (
            (reads, fn.previous("n", order_by=["day", "id"])),
            (reads, fn.running_count(per="id", order_by="day")),
            (reads, fn.rank(order_by="day")),
            (per_shelf, fn.next("cards", order_by="shelf")),
            (joined, fn.running_count(order_by="reads.id")),
            (cards.where("code", "=", "a"), fn.running_count(order_by="shelf")),
        ):
            with self.subTest(settled=settled):
                query.select(x=settled).all()

    def test_a_window_is_refused_where_it_cannot_be_worked_out(self) -> None:
        reads, first = self.reads, fn.rank(order_by="id")
        for message, run in (
            ("group_by() can't take fn.rank", lambda: reads.group_by(n=first)),
            ("limit(per=...) can't take", lambda: reads.limit(1, per=first)),
            ("fn.sum() can't take fn.rank", lambda: fn.sum(first)),
            ("both are window functions", lambda: fn.rank(order_by=first)),
            (
                "read the name in a second select()",
                lambda: reads.select(
                    place=first, best=fn.rank(order_by="place")
                ).all(),
            ),
            ("update() can't take fn.rank", lambda: reads.update_all(n=first)),
            ("where() of update()", lambda: reads.where(first, "=", 1).update(n=1)),
            ("match them with 'in'", reads.where("n", "=", first).delete),
        ):
            with (
                self.subTest(message=message),
                self.assertRaises(ValueError) as caught,
            ):
                run()
            self.assertIn(message, str(caught.exception))

    def test_a_window_is_refused_with_what_to_write(self) -> None:
        total, sideways = fn.sum("n"), [("book", "asc", "sideways")]
        for message, run in (
            ("needs a column", lambda: fn.rank(order_by=[])),
            ("at least one column", lambda: fn.sum("n", per=[])),
            ("at least one column", lambda: fn.rank(per=[], order_by="id")),
            ("not both", lambda: fn.sum("n", per="book", of_all=True)),
            ("Did you mean per='book'?", lambda: fn.sum("n", of_all="book")),  # type: ignore[arg-type]
            ("('book', 'day')", lambda: fn.rank(order_by=("book", "day"))),
            ("'sideways'", lambda: fn.rank(order_by=sideways)),
            ("take columns", lambda: fn.rank(order_by=3)),
            (
                "write .order_by('day').order_by('id')",
                lambda: self.reads.order_by("day", "id").select("n").all(),
            ),
            ("take columns", lambda: fn.sum("n", per=[("book", "day")])),
            ("1 or more rows away, not 0", lambda: fn.next("n", 0, order_by="id")),
            ("nope", lambda: self.reads.select(n=fn.sum("n", per="nope")).all()),
            ("as in fn.sum('n', of_all=True)", lambda: self.reads.select(n=total)),
        ):
            with (
                self.subTest(message=message),
                self.assertRaises((AttributeError, TypeError, ValueError)) as caught,
            ):
                run()
            self.assertIn(message, str(caught.exception))

    def test_arithmetic_is_refused_with_what_to_write(self) -> None:
        reads, n = self.reads, col("n")
        for message, run in (
            ("write col('id')", lambda: n + "id"),
            ("not True", lambda: n + True),
            ("out of 64-bit", lambda: n + 2**63),
            ("cannot be NaN", lambda: n * float("nan")),
            ("or a name in aggregate()", lambda: fn.sum("n") / fn.count()),
            ("needs its rows, as in per=", lambda: n - fn.avg("n")),
            ("(col('n') + 1) * col('book'): * can't", lambda: (n + 1) * col("book")),
            ("- can't take instant and int, whose", lambda: col("at") - 1),
            ("+ can't take int and float", lambda: n + 1.5),
            ("col('n') / 0: division by zero", lambda: n / 0),
            ("date out of range", lambda: col("day") + 4_000_000),
            ("such as fn.year('n')", lambda: "n"),
        ):
            with (
                self.subTest(message=message),
                self.assertRaises((TypeError, ValueError)) as caught,
            ):
                reads.select(answer=run()).all()
            self.assertIn(message, str(caught.exception))

    def test_arithmetic_prints_sql_that_gives_the_same_answer(self) -> None:
        n = col("n")
        for item, shown in (
            ((n + 1) * 2, "(n + 1) * 2"),
            (n - (n - 1), "n - (n - 1)"),
            (n / 2, "n * 1. / 2"),
            (n * Decimal(2), "n * CAST(2 AS NUMERIC)"),
            (n * Decimal("0.5"), "n * 0.5"),
            (date(2026, 1, 2) - col("day"), "DATE '2026-01-02' - day"),
        ):
            self.assertEqual(
                self.reads.select(a=item).sql()[0], f"SELECT {shown} AS a FROM reads"
            )
        grouped = self.reads.group_by(more=n + 1).select(twice=col("more") * 2)
        self.assertEqual(
            grouped.sql()[0], "SELECT (n + 1) * 2 AS twice FROM reads GROUP BY n + 1"
        )

    def test_an_update_from_the_row_keeps_the_type_and_the_table(self) -> None:
        before = self.reads.select("*").order_by("id").all()
        for message, values in (
            ("n is int and col('n') / 2 is decimal", {"n": col("n") / 2}),
            ("Unknown column: nope", {"nope": col("n")}),
            ("Unknown column: nope", {"n": col("nope") + 1}),
            # the rows before it were already worked out
            ("out of 64-bit", {"n": (col("n") - 4) * 2**62 * 2}),
        ):
            with (
                self.subTest(message=message),
                self.assertRaises((TypeError, ValueError)) as caught,
            ):
                self.reads.update_all(**values)
            self.assertIn(message, str(caught.exception))
        self.assertEqual(self.reads.select("*").order_by("id").all(), before)

    def test_a_limit_per_that_sorts_by_a_window_prints_it_inside(self) -> None:
        place = fn.rank(order_by="day")
        first = self.reads.order_by(place).limit(1, per="book").select("id")
        rank = "RANK() OVER (ORDER BY day ASC NULLS LAST)"
        self.assertEqual(
            first.sql()[0],
            "SELECT id FROM (SELECT id, rank, ROW_NUMBER() OVER "
            "(PARTITION BY book ORDER BY rank ASC NULLS LAST) AS n FROM "
            f"(SELECT id, book, {rank} AS rank FROM reads) AS answered) "
            "AS numbered WHERE n <= 1 ORDER BY rank ASC NULLS LAST",
        )
