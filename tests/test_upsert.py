"""upsert's row, its id and its refusals. The rows it leaves are checked against
PostgreSQL in conformance/cases/upsert.json."""

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from bidbms import BIDBMS, Column, IntegrityError

KEY = ("user_id", "book_id", "reviewed_at")
DAY = date(2026, 12, 21)


class TestUpsert(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = BIDBMS(folder.name)
        db.create_table(
            "reviews",
            {
                "id": Column("int", default=db.create_sequence("review_ids")),
                "user_id": "int",
                "book_id": "int",
                "reviewed_at": "date",
                "rating": "decimal",
                "notes": Column("text", nullable=True, default=None),
            },
            primary_key="id",
            unique=[KEY],
        )
        self.reviews = db.table("reviews")
        self.file = Path(folder.name) / "reviews.csv"

    def review(self, book_id: int, rating: str, **more: str) -> dict[str, object]:
        row: dict[str, object] = self.reviews.upsert(
            KEY,
            user_id=1,
            book_id=book_id,
            reviewed_at=DAY,
            rating=Decimal(rating),
            **more,
        )
        return row

    def test_the_second_call_changes_the_row_and_uses_no_id(self) -> None:
        first = self.review(16, "4.5", notes="Long")
        again = self.review(16, "4.95")
        self.assertEqual(again, first | {"rating": Decimal("4.95")})
        self.assertEqual(self.review(17, "4")["id"], 2)

    def test_a_new_row_is_added_without_copying_the_file(self) -> None:
        self.review(16, "4.5")
        before = self.file.stat().st_ino
        self.review(17, "4")
        self.assertEqual(self.file.stat().st_ino, before)

    def test_a_missing_column_is_refused_whether_the_row_is_there_or_not(self) -> None:
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, r"Missing columns: \['rating'\]"):
                self.reviews.upsert(KEY, user_id=1, book_id=16, reviewed_at=DAY)
            self.review(16, "4.5")

    def test_it_finds_a_row_only_by_a_key_with_a_value(self) -> None:
        self.review(16, "4.5")
        rest = {"user_id": 1, "book_id": 16, "reviewed_at": DAY, "rating": Decimal(1)}
        for key in ("book_id", ("user_id", "book_id"), (), "nope"):
            with self.assertRaisesRegex(ValueError, "upsert\\(\\) needs a key of rev"):
                self.reviews.upsert(key, **rest)
        with self.assertRaisesRegex(ValueError, "finds a row by id"):
            self.reviews.upsert("id", **rest)
        with self.assertRaisesRegex(ValueError, r"cannot be used with \.where"):
            self.reviews.where("id", "=", 1).upsert(KEY, **rest)
        self.assertEqual(self.reviews.count(), 1)

    def test_a_refused_change_leaves_the_row_alone(self) -> None:
        self.review(16, "4.5")
        self.review(17, "4")
        with self.assertRaises(IntegrityError):
            self.reviews.upsert(
                "id", id=2, user_id=1, book_id=16, reviewed_at=DAY, rating=Decimal(1)
            )
        ratings = self.reviews.order_by("id").select("rating").all()
        self.assertEqual([r["rating"] for r in ratings], [Decimal("4.5"), Decimal(4)])
