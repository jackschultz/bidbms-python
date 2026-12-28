"""A wrong call is answered with a right one, so every one shown has to run."""

import tempfile
import traceback
import unittest
from datetime import date
from pathlib import Path
from typing import Any

from bidbms import BIDBMS, Column, Query, any_of, col, fn
from bidbms.conditions import AnyOf
from bidbms.hints import INSTEAD
from tests.reversed_rows import reverse_rows

setUpModule = reverse_rows


class TestHints(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = db = BIDBMS(Path(folder.name))
        # the tables of docs/api.md
        author_ids = Column("int", default=db.create_sequence("author_ids"))
        unknown = Column("date", nullable=True, default=None)
        db.create_table(
            "authors",
            {"id": author_ids, "name": "text"},
            primary_key="id",
            unique=["name"],
        )
        db.create_table(
            "books",
            {
                "id": "int",
                "title": "text",
                "author_id": "int",
                "pages": "int",
                "rating": Column("decimal", nullable=True, default=None),
            },
            primary_key="id",
        )
        db.create_table(
            "loans",
            {
                "id": "int",
                "book_id": "int",
                "person": "text",
                "lent_at": "date",
                "returned_at": unknown,
            },
            primary_key="id",
        )
        self.books, self.loans = db.table("books"), db.table("loans")
        self.books.insert(id=1, title="Emma", author_id=1, pages=474)
        self.loans.insert(id=1, book_id=1, person="Lucy", lent_at=date(2026, 1, 5))

    def _run(self, code: str) -> None:
        """Run what a hint says to write, on whichever table has its columns."""
        names = {"db": self.db, "fn": fn, "col": col, "any_of": any_of}
        refused = []
        for table in (self.books, self.loans):
            start = "query" if code.startswith(".") else ""
            try:
                found = eval(start + code, {**names, "query": table.select("*")})
                if isinstance(found, AnyOf):
                    found = table.where(found)
                elif not isinstance(found, (Query, dict, list)):
                    found = table.select("id", found=found)
                if isinstance(found, Query):
                    found.count()
                return
            except ValueError as error:
                refused.append(str(error))
        self.fail(f"{code}: {refused}")

    def test_what_each_wrong_name_says_to_write_runs(self) -> None:
        things = {
            "Query": self.books,
            "A named query": self.books.as_table("long_books"),
            "BIDBMS": self.db,
            "fn": fn,
            "A total": fn.sum("pages"),
            "A window function": fn.rank(order_by="pages"),
            "A column": col("pages"),
        }
        self.assertEqual({*things, "bidbms"}, {*INSTEAD})
        for kind, rows in INSTEAD.items():
            for names, code, _ in rows:
                with self.subTest(kind=kind, code=code):
                    self._run(code)
                for name in names.split() if kind in things else ():
                    with (
                        self.subTest(kind=kind, name=name),
                        self.assertRaises(AttributeError) as caught,
                    ):
                        getattr(things[kind], name)
                    shown = traceback.format_exception_only(caught.exception)
                    self.assertIn(f"{kind} has no {name}(). Write {code}", shown[0])
                    self.assertNotIn("Did you mean", shown[0])

    def test_a_call_that_does_not_fit_is_shown_whole(self) -> None:
        db: Any = self.db
        books: Any = self.books
        loans: Any = self.loans
        pages: Any = fn.sum("pages")
        table = 'create_table("loans", {"id": "int", "book_id": "int", "person":'
        note = 'Column("text", nullable=True, default=None)'
        for run, message in (
            (lambda: db.create_table("t", {"id": "int"}), table),
            (lambda: db.create_table("t", id="int", name="text"), table),
            (lambda: db.create_table("t", ["id", "name"], primary_key="id"), table),
            (
                lambda: db.create_table("t", {"id": "serial"}, primary_key="id"),
                'default=db.create_sequence("loan_ids")) numbers itself',
            ),
            (lambda: Column("int", auto_increment=True), "Column(): got an unexpected"),
            (lambda: Column("text", False, None, True), note),
            (lambda: loans.insert(id=2, book_id=1), note),
            (lambda: loans.insert({"id": 2}), "insert_many([{...}])"),
            (lambda: books.update({"title": "Emma"}), 'update(title="Emma")'),
            (
                lambda: books.where("id", "=", 1).update(rating=4.5),
                "rating must be a Decimal, as in Decimal('4.5'), got 4.5",
            ),
            (lambda: loans.join("books"), 'on=("loans.book_id", "books.id")'),
            (lambda: loans.join("books", "book_id", "id"), "join(): too many"),
            (lambda: books.order_by("a", "b", "c"), '"desc").order_by("id")'),
            (books.as_table, 'as_table("long_books")'),
            (fn.rank, 'fn.rank(order_by=["pages", "id"])'),
            (lambda: fn.previous("pages"), 'fn.previous("lent_at", order_by='),
            (lambda: fn.count("id", where=1), "a .where(...) before the aggregate()"),
            (lambda: fn.percentile("pages"), 'fn.percentile("pages", 0.9)'),
            (lambda: fn.avg("pages", by="id"), 'fn.avg("pages", per="author_id")'),
            (lambda: fn.running_sum("pages"), 'fn.running_sum("pages", order_by="id")'),
            (lambda: col("pages") > 5, ".where('pages', '>', 5)"),
            (lambda: col("pages") < 5, ".where('pages', '<', 5)"),
            (lambda: pages >= 5, ".where('total', '>=', 5)"),
            (lambda: books.where(col("id") == 5), 'as in where("pages", ">", 600)'),
        ):
            with (
                self.subTest(message=message),
                self.assertRaises((TypeError, ValueError)) as caught,
            ):
                run()
            self.assertIn(message, str(caught.exception))

    def test_an_error_inside_a_call_that_fits_is_left_alone(self) -> None:
        with self.assertRaises(TypeError) as caught:
            self.books.order_by("pages", 3)
        self.assertEqual(
            str(caught.exception), "order_by() direction must be str, not 3"
        )

    def test_an_import_says_what_to_import(self) -> None:
        with self.assertRaisesRegex(ImportError, r"has no or_\(\)\. Write any_of\("):
            from bidbms import or_  # noqa: F401
        with self.assertRaisesRegex(ImportError, "cannot import name 'nope'"):
            from bidbms import nope  # noqa: F401

    def test_a_near_miss_is_left_to_python(self) -> None:
        with self.assertRaises(AttributeError) as caught:
            self.books.group_bye  # noqa: B018
        [shown] = traceback.format_exception_only(caught.exception)
        self.assertIn("Did you mean", shown)
        self.assertIn("group_by", shown)
