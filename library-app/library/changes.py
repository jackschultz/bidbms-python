"""Every write the pages make, and the library's rules. One that writes twice is
ordered so that a stop between the two can be put right from the pages."""

from contextlib import suppress
from datetime import date, datetime, timedelta
from decimal import Decimal

from bidbms import BIDBMS, IntegrityError, any_of, fn

from . import queries
from .queries import Row

LOAN = timedelta(days=30)


class Refused(ValueError):
    """The library's rules don't allow it. The message is for the person asking."""


def _has(db: BIDBMS, user_id: int, book_id: int) -> bool:
    copies = db.table("copies").where("book_id", "=", book_id).select("id")
    theirs = queries.open_loans(db).where("user_id", "=", user_id)
    return theirs.where("copy_id", "in", copies).count() > 0


def ask(db: BIDBMS, user_id: int, book_id: int, now: datetime) -> None:
    if _has(db, user_id, book_id):
        raise Refused("You have this book now.")
    try:
        db.table("requests").insert(user_id=user_id, book_id=book_id, asked_at=now)
    except IntegrityError:
        raise Refused("You have already asked for this book.") from None


def cancel(db: BIDBMS, user_id: int, book_id: int) -> None:
    mine = db.table("requests").where("user_id", "=", user_id)
    mine.where("book_id", "=", book_id).delete()


def lend(db: BIDBMS, copy_id: int, user_id: int, today: date) -> date:
    """Lend one copy, and answer with the day it is due."""
    copies = db.table("copies").where("id", "=", copy_id)
    copy: Row | None = copies.select("book_id").first()
    if copy is None or not db.table("users").where("id", "=", user_id).count():
        raise Refused("There is no such copy or person.")
    if queries.open_loans(db).where("copy_id", "=", copy_id).count():
        raise Refused("That copy is already out.")
    if _has(db, user_id, copy["book_id"]):
        cancel(db, user_id, copy["book_id"])
        raise Refused("They have this book now.")
    due = today + LOAN
    # lent again to the same person on the same day is the same loan, carried on
    db.table("loans").upsert(
        ("copy_id", "user_id", "lent_at"),
        copy_id=copy_id,
        user_id=user_id,
        lent_at=today,
        due_at=due,
        returned_at=None,
    )
    cancel(db, user_id, copy["book_id"])
    return due


def lend_any_copy(db: BIDBMS, book_id: int, user_id: int, today: date) -> date:
    free = queries.copies_here(db).where("book_id", "=", book_id)
    copy: Row | None = free.order_by("copy_num").select("id").first()
    if copy is None:
        raise Refused("Every copy is out.")
    return lend(db, copy["id"], user_id, today)


def take_back(db: BIDBMS, loan_id: int, today: date) -> None:
    loan = queries.open_loans(db).where("id", "=", loan_id)
    if not loan.update(returned_at=today):
        raise Refused("That loan is already back.")


def renew(
    db: BIDBMS, loan_id: int, user_id: int, today: date, *, librarian: bool
) -> date:
    """Start the loan's time again today, unless someone else needs the copy."""
    loan = queries.open_loans(db).where("id", "=", loan_id)
    if not librarian:
        loan = loan.where("user_id", "=", user_id)
    row: Row | None = loan.select("user_id", "copy_id").first()
    if row is None:
        raise Refused("That loan is not yours to renew.")
    book = db.table("copies").where("id", "=", row["copy_id"]).select("book_id")
    waiting = db.table("requests").where("book_id", "=", book)
    others = waiting.where("user_id", "!=", row["user_id"])
    free = queries.copies_here(db).where("book_id", "=", book)
    if others.count() > free.count():
        raise Refused("Someone is waiting for this book.")
    due = today + LOAN
    loan.update(due_at=due)
    return due


def start_reading(db: BIDBMS, user_id: int, book_id: int, today: date) -> None:
    if not db.table("books").where("id", "=", book_id).count():
        raise Refused("There is no such book.")
    mine = db.table("reads").where("user_id", "=", user_id)
    mine = mine.where("book_id", "=", book_id)
    if mine.where("status", "=", "reading").count():
        raise Refused("You are already reading this book.")
    stopped = mine.where("started_at", "=", today).where("status", "=", "dnf")
    if stopped.update(status="reading"):
        return
    try:
        db.table("reads").insert(
            user_id=user_id,
            book_id=book_id,
            started_at=today,
            status="reading",
            pages_read=0,
        )
    except IntegrityError:
        raise Refused("You finished this book today.") from None


def _reading(db: BIDBMS, user_id: int, read_id: int) -> tuple[str, int]:
    """The title and length of a book this person is in the middle of."""
    row: Row | None = (
        queries.reads_by(db, user_id)
        .where("id", "=", read_id)
        .where("status", "=", "reading")
        .first()
    )
    if row is None:
        raise Refused("You are not reading that now.")
    return row["title"], row["pages"]


def turn_to(db: BIDBMS, user_id: int, read_id: int, page: int) -> None:
    title, pages = _reading(db, user_id, read_id)
    if not 0 <= page <= pages:
        raise Refused(f"{title} has {pages} pages.")
    db.table("reads").where("id", "=", read_id).update(pages_read=page)


def finish(db: BIDBMS, user_id: int, read_id: int, today: date) -> None:
    _, pages = _reading(db, user_id, read_id)
    db.table("reads").where("id", "=", read_id).update(
        status="finished", finished_at=today, pages_read=pages
    )


def stop(db: BIDBMS, user_id: int, read_id: int) -> None:
    _reading(db, user_id, read_id)
    db.table("reads").where("id", "=", read_id).update(status="dnf")


def review(
    db: BIDBMS,
    user_id: int,
    book_id: int,
    rating: Decimal | None,
    notes: str | None,
    today: date,
) -> None:
    """Add a review. A second one on the same day replaces the first."""
    if rating is None and notes is None:
        raise Refused("A review needs a rating or some words.")
    if rating is not None and not 0 <= rating <= 5:
        raise Refused("A rating is from 0 to 5.")
    if not db.table("books").where("id", "=", book_id).count():
        raise Refused("There is no such book.")
    db.table("reviews").upsert(
        ("user_id", "book_id", "reviewed_at"),
        user_id=user_id,
        book_id=book_id,
        reviewed_at=today,
        rating=rating,
        notes=notes,
    )


def add_book(
    db: BIDBMS,
    *,
    title: str,
    author: str,
    year: int,
    pages: int,
    hardcover: bool,
    now: datetime,
) -> int:
    """Add a book and its first copy, with its author when they are new here."""
    author_id = _author(db, author, pages)
    try:
        book: Row = db.table("books").insert(
            title=title, author_id=author_id, year=year, pages=pages
        )
    except IntegrityError:
        raise Refused(f"{title} by {author} is already here.") from None
    add_copy(db, book["id"], hardcover, now)
    book_id: int = book["id"]
    return book_id


def _author(db: BIDBMS, name: str, pages: int) -> int:
    """The author's id, for a book that can be written down."""
    if pages < 1:
        raise Refused("A book has at least one page.")
    author: Row = db.table("authors").upsert("name", name=name)
    author_id: int = author["id"]
    return author_id


def edit_book(
    db: BIDBMS, book_id: int, *, title: str, author: str, year: int, pages: int
) -> None:
    book = db.table("books").where("id", "=", book_id)
    before: Row | None = book.select("author_id").first()
    if before is None:
        raise Refused("There is no such book.")
    author_id = _author(db, author, pages)
    try:
        book.update(title=title, author_id=author_id, year=year, pages=pages)
    except IntegrityError:
        raise Refused(f"{title} by {author} is already here.") from None
    # a finished read is the whole book, and no other goes past its end
    longer = any_of(("status", "=", "finished"), ("pages_read", ">", pages))
    reads = db.table("reads").where("book_id", "=", book_id)
    reads.where(longer).update(pages_read=pages)
    # the foreign key refuses this for an author who still has books
    with suppress(IntegrityError):
        db.table("authors").where("id", "=", before["author_id"]).delete()


def add_copy(db: BIDBMS, book_id: int, hardcover: bool, now: datetime) -> int:
    last: Row | None = (
        db.table("copies")
        .where("book_id", "=", book_id)
        .aggregate(last=fn.max("copy_num"))
        .select("last")
        .first()
    )
    number: int = ((last and last["last"]) or 0) + 1
    try:
        db.table("copies").insert(
            book_id=book_id,
            copy_num=number,
            hardcover=hardcover,
            acquired_on=now.date(),
            added_at=now,
        )
    except IntegrityError:
        raise Refused("There is no such book.") from None
    return number


def add_user(db: BIDBMS, name: str, *, librarian: bool) -> int:
    try:
        user: Row = db.table("users").insert(name=name, librarian=librarian)
    except IntegrityError:
        raise Refused(f"{name} is already here. Names have to differ.") from None
    user_id: int = user["id"]
    return user_id
