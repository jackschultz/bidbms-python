"""Steps in the order they are written: what is refused, and the nodes and the SQL they
become. Their answers are checked against PostgreSQL in conformance/."""

import tempfile
import unittest
from collections.abc import Callable
from datetime import date
from typing import Any

from bidbms import BIDBMS, Column, Query, col, fn
from tests.reversed_rows import reverse_rows

setUpModule = reverse_rows


class TestSteps(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = BIDBMS(folder.name)
        db.create_table(
            "books",
            {"id": "int", "title": "text", "author": "text", "pages": "int"},
            primary_key="id",
        )
        db.create_table(
            "loans",
            {"id": "int", "book_id": "int", "back": Column("date", nullable=True)},
            primary_key="id",
        )
        self.books, self.loans = db.table("books"), db.table("loans")
        for i, (author, pages) in enumerate((("M", 843), ("M", 280), ("K", 467)), 1):
            self.books.insert(id=i, title=f"b{i}", author=author, pages=pages)
            self.loans.insert(id=i, book_id=i, back=date(2026, 1, i))
        self.longest = self.books.order_by("pages", "desc")

    def nodes(self, query: Query) -> list[str]:
        return [
            line.strip().removeprefix("-> ") for line in query.explain().splitlines()
        ]

    def assert_refused(self, message: str, run: Callable[[], Any]) -> None:
        with self.assertRaises((AttributeError, ValueError)) as caught:
            run()
        self.assertIn(message, str(caught.exception))

    def test_a_step_runs_where_it_is_written(self) -> None:
        after = self.longest.limit(2).where("author", "=", "M").select("title")
        self.assertEqual(
            self.nodes(after),
            [
                "Project (columns=title)",
                "Filter (author = 'M')",
                "Limit (count=2)",
                "Sort (by=pages DESC NULLS LAST)",
                "Scan (table=books, columns=title, author, pages)",
            ],
        )

    def test_a_where_before_a_join_runs_before_it(self) -> None:
        def joined(books: Query) -> Query:
            return books.join("loans", on=("loans.book_id", "books.id"))

        before = joined(self.books.where("pages", ">", 800)).select("loans.id")
        after = joined(self.books).where("books.pages", ">", 800).select("loans.id")
        self.assertEqual(before.all(), after.all())
        kinds = [[n.partition(" (")[0] for n in self.nodes(q)] for q in (before, after)]
        self.assertEqual(
            kinds,
            [
                ["Project", "Nested Loop Join", "Filter", "Scan", "Scan"],
                ["Project", "Filter", "Nested Loop Join", "Scan", "Scan"],
            ],
        )

    def test_wheres_side_by_side_are_one_node(self) -> None:
        both = self.books.where("pages", ">", 1).where("author", "=", "M").select("id")
        self.assertIn("Filter (pages > 1 AND author = 'M')", self.nodes(both))

    def test_a_cell_is_dropped_once_no_later_step_reads_it(self) -> None:
        place = fn.rank(order_by=["pages", "id"])
        unread = self.books.select("title", place=place).select("title")
        self.assertEqual(
            self.nodes(unread),
            ["Project (columns=title)", "Scan (table=books, columns=title)"],
        )

    def test_what_a_step_cannot_read_is_refused_with_the_order_to_write(self) -> None:
        books, place = self.books, fn.rank(order_by=["pages", "id"])
        ranked = books.select("title", place=place)
        per_author = books.group_by("author").aggregate(n=fn.count())
        for message, query in (
            (
                "where() can't read 'place' yet: a later select() gives it",
                books.where("place", "=", 1).select("title", place=place),
            ),
            (
                "a later aggregate() gives it",
                books.where("n", ">", 1).group_by("author").aggregate(n=fn.count()),
            ),
            (
                "a later join() gives it",
                books.where("loans.id", "=", 1).join(
                    "loans", on=("loans.book_id", "books.id")
                ),
            ),
            (
                "select() can't read 'pages': the select() before it left it out",
                books.select("title").select("pages"),
            ),
            (
                "To filter the rows that reads, write where() before select()",
                ranked.where("pages", ">", 300),
            ),
            (
                "To filter the rows before they are grouped, write where() before",
                per_author.where("pages", ">", 300),
            ),
            (
                "in a join, name each column as table.column",
                books.join("loans", on=("loans.book_id", "books.id"))
                .where("title", "=", "b1")
                .select("loans.id"),
            ),
        ):
            with self.subTest(message=message):
                self.assert_refused(message, query.all)

    def test_an_order_that_would_do_nothing_is_refused(self) -> None:
        self.assert_refused(
            "Write it after aggregate()",
            self.longest.group_by("author").aggregate(n=fn.count()).all,
        )
        longest = self.longest.limit(2).aggregate(pages=fn.sum("pages"))
        self.assertEqual(longest.all(), [{"pages": 1310}])

    def test_a_limit_needs_its_order_before_it(self) -> None:
        for query in (
            self.books.limit(1).order_by("id").select("id"),
            self.books.select("id").offset(1).order_by("id"),
        ):
            self.assert_refused("with no order_by() before it", query.all)

    def test_groups_need_no_select_and_a_join_after_them_does(self) -> None:
        per_book = self.loans.group_by("book_id").aggregate(n=fn.count())
        self.assertEqual(per_book.order_by("book_id").first(), {"book_id": 1, "n": 1})
        joined = per_book.join("books", on=("loans.book_id", "books.id"))
        self.assert_refused("select", joined.all)

    def test_sql_nests_only_a_step_past_its_place(self) -> None:
        books, longest = self.books, self.longest
        average = fn.avg("pages", per="author")
        per_author = books.group_by("author").aggregate(n=fn.count())
        for query, printed in (
            (
                per_author.where("n", ">", 1),
                "SELECT author, COUNT(*) AS n FROM books GROUP BY author "
                "HAVING COUNT(*) > ?",
            ),
            (
                books.where("pages", ">", average).select("title"),
                "SELECT title FROM (SELECT title, pages, AVG(pages) OVER "
                "(PARTITION BY author) AS avg FROM books) AS answered "
                "WHERE pages > avg",
            ),
            (
                longest.limit(2).aggregate(pages=fn.sum("pages")),
                "SELECT SUM(pages) AS pages FROM (SELECT pages FROM books "
                "ORDER BY pages DESC NULLS LAST LIMIT 2) AS answered",
            ),
            (
                per_author.aggregate(authors=fn.count()),
                "SELECT COUNT(*) AS authors FROM (SELECT 1 FROM books "
                "GROUP BY author) AS answered",
            ),
            (
                longest.limit(2).order_by("title").select("title"),
                "SELECT title FROM (SELECT title FROM books "
                "ORDER BY pages DESC NULLS LAST LIMIT 2) AS answered "
                "ORDER BY title ASC NULLS LAST",
            ),
            (
                longest.limit(2)
                .join("loans", on=("loans.book_id", "books.id"))
                .select("books.title", "loans.back"),
                "SELECT books.title, loans.back FROM (SELECT books.title, books.id, "
                "books.pages FROM books ORDER BY books.pages DESC NULLS LAST LIMIT 2) "
                "AS books JOIN loans ON loans.book_id = books.id "
                "ORDER BY books.pages DESC NULLS LAST",
            ),
        ):
            with self.subTest(printed=printed):
                self.assertEqual(query.sql()[0], printed)

    def test_a_name_that_was_a_column_is_the_new_one_from_there(self) -> None:
        halved = self.books.order_by("pages").select("id", pages=col("pages") / 2)
        self.assertEqual([row["id"] for row in halved.all()], [2, 3, 1])
        self.assertEqual(halved.where("pages", ">", 300).count(), 1)


if __name__ == "__main__":
    unittest.main()
