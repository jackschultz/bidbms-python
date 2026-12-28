"""Every read the pages make. Each is a query with parameters, and runs nothing.
Wherever a row has them, book_id and title are its book, and user_id and person are
who it is about."""

from datetime import date
from typing import Any

from bidbms import BIDBMS, Query, QueryTable, any_of, col, fn

Row = dict[str, Any]

SORTS = {
    "title": ("title", "asc"),
    "author": ("author", "asc"),
    "rating": ("rating", "desc"),
    "longest": ("pages", "desc"),
    "newest": ("year", "desc"),
}


# Parts that other queries read from


def open_loans(db: BIDBMS) -> Query:
    return db.table("loans").where("returned_at", "is", None)


def copies_here(db: BIDBMS) -> Query:
    """The copies no open loan holds."""
    lent_out = open_loans(db).select("copy_id")
    return db.table("copies").where("id", "not in", lent_out)


def here(db: BIDBMS) -> QueryTable:
    per_book = copies_here(db).group_by("book_id").aggregate(copies=fn.count())
    return per_book.as_table("here")


def owned(db: BIDBMS) -> QueryTable:
    per_book = db.table("copies").group_by("book_id").aggregate(copies=fn.count())
    return per_book.as_table("owned")


def ratings(db: BIDBMS) -> QueryTable:
    """What each person thinks of each book now, by their latest rating of it."""
    return (
        db.table("reviews")
        .where("rating", "is not", None)
        .order_by("reviewed_at", "desc")
        .limit(1, per=("user_id", "book_id"))
        .select("book_id", "rating")
        .as_table("ratings")
    )


def rated(db: BIDBMS) -> QueryTable:
    per_book = db.table(ratings(db)).group_by("book_id")
    return per_book.aggregate(rating=fn.avg("rating")).as_table("rated")


# Books


def books(
    db: BIDBMS,
    *,
    words: str = "",
    author_id: int | None = None,
    only_here: bool = False,
) -> Query:
    """The books that match. Each word is in the title or in the author's name."""
    found = db.table("books").join("authors", on=("books.author_id", "authors.id"))
    for word in words.split():
        found = found.where(
            any_of(
                ("books.title", "icontains", word), ("authors.name", "icontains", word)
            )
        )
    if author_id is not None:
        found = found.where("books.author_id", "=", author_id)
    if only_here:
        found = found.where("books.id", "in", copies_here(db).select("book_id"))
    return found


def shelf(db: BIDBMS, found: Query, sort: str = "title") -> Query:
    """Those books with their copies and ratings, in a page's order."""
    column, direction = SORTS[sort]
    return (
        found.left_join(owned(db), on=("books.id", "owned.book_id"))
        .left_join(here(db), on=("books.id", "here.book_id"))
        .left_join(rated(db), on=("books.id", "rated.book_id"))
        .select(
            "books.title",
            "books.year",
            "books.pages",
            "books.author_id",
            "rated.rating",
            book_id=col("books.id"),
            author=col("authors.name"),
            owned=col("owned.copies"),
            here=col("here.copies"),
        )
        .order_by(column, direction)
        .order_by("book_id")
    )


def book(db: BIDBMS, book_id: int) -> Query:
    return shelf(db, books(db).where("books.id", "=", book_id))


def copies_of(db: BIDBMS, book_id: int) -> Query:
    """A book's copies, each with who has it now."""
    out = open_loans(db).select("id", "copy_id", "user_id", "due_at").as_table("out")
    return (
        db.table("copies")
        .left_join(out, on=("copies.id", "out.copy_id"))
        .left_join("users", on=("out.user_id", "users.id"))
        .where("copies.book_id", "=", book_id)
        .order_by("copies.copy_num")
        .select(
            "copies.id",
            "copies.copy_num",
            "copies.hardcover",
            "copies.acquired_on",
            "out.due_at",
            "out.user_id",
            loan_id=col("out.id"),
            person=col("users.name"),
        )
    )


def reviews_of(db: BIDBMS, book_id: int) -> Query:
    return (
        db.table("reviews")
        .join("users", on=("reviews.user_id", "users.id"))
        .where("reviews.book_id", "=", book_id)
        .order_by("reviews.reviewed_at", "desc")
        .order_by("reviews.id", "desc")
        .select(
            "reviews.rating",
            "reviews.notes",
            "reviews.reviewed_at",
            person=col("users.name"),
        )
    )


def reads_of(db: BIDBMS, book_id: int) -> Query:
    return (
        db.table("reads")
        .join("users", on=("reads.user_id", "users.id"))
        .where("reads.book_id", "=", book_id)
        .order_by("reads.started_at", "desc")
        .order_by("reads.id", "desc")
        .select(
            "reads.id",
            "reads.started_at",
            "reads.finished_at",
            "reads.status",
            "reads.pages_read",
            "reads.user_id",
            person=col("users.name"),
        )
    )


# Authors


def authors(db: BIDBMS) -> Query:
    """Each author with their books here, and the average of their ratings."""
    rated = (
        db.table("books")
        .join(ratings(db), on=("books.id", "ratings.book_id"))
        .group_by("books.author_id")
        .aggregate(rating=fn.avg("ratings.rating"))
        .as_table("rated")
    )
    written = (
        db.table("books")
        .group_by("author_id")
        .aggregate(books=fn.count(), pages=fn.sum("pages"))
        .as_table("written")
    )
    return (
        db.table("authors")
        .left_join(written, on=("authors.id", "written.author_id"))
        .left_join(rated, on=("authors.id", "rated.author_id"))
        .order_by("authors.name")
        .select(
            "authors.id",
            "authors.name",
            "written.books",
            "written.pages",
            "rated.rating",
        )
    )


def author(db: BIDBMS, author_id: int) -> Query:
    return db.table("authors").where("id", "=", author_id).select("id", "name")


# Loans and requests


def loans(db: BIDBMS) -> Query:
    return (
        db.table("loans")
        .join("copies", on=("loans.copy_id", "copies.id"))
        .join("books", on=("copies.book_id", "books.id"))
        .join("users", on=("loans.user_id", "users.id"))
        .select(
            "loans.id",
            "loans.lent_at",
            "loans.due_at",
            "loans.returned_at",
            "loans.user_id",
            "copies.book_id",
            "books.title",
            person=col("users.name"),
        )
    )


def loans_out(db: BIDBMS) -> Query:
    """What is out now, the soonest due first."""
    out = loans(db).where("returned_at", "is", None)
    return out.order_by("due_at").order_by("id")


def loans_to(db: BIDBMS, user_id: int) -> Query:
    """Everything a person has borrowed, what is still out first."""
    return (
        loans(db)
        .where("user_id", "=", user_id)
        .order_by("returned_at", "desc", nulls="first")
        .order_by("due_at")
        .order_by("id")
    )


def requests(db: BIDBMS) -> Query:
    """Who is waiting for what, the longest wait first."""
    return (
        db.table("requests")
        .join("users", on=("requests.user_id", "users.id"))
        .join("books", on=("requests.book_id", "books.id"))
        .left_join(here(db), on=("requests.book_id", "here.book_id"))
        .order_by("requests.asked_at")
        .order_by("requests.user_id")
        .select(
            "requests.asked_at",
            "requests.user_id",
            "requests.book_id",
            "books.title",
            person=col("users.name"),
            here=col("here.copies"),
        )
    )


# People


def user(db: BIDBMS, user_id: int) -> Query:
    return db.table("users").where("id", "=", user_id).select("*")


def names(db: BIDBMS) -> Query:
    return db.table("users").order_by("id").select("*")


def people(db: BIDBMS) -> Query:
    """Everyone, with their loans and the books they finished."""
    borrowed = (
        db.table("loans")
        .group_by("user_id")
        .aggregate(loans=fn.count(), returned=fn.count("returned_at"))
        .as_table("borrowed")
    )
    finished = (
        db.table("reads")
        .where("status", "=", "finished")
        .group_by("user_id")
        .aggregate(books=fn.count_distinct("book_id"))
        .as_table("finished")
    )
    return (
        db.table("users")
        .left_join(borrowed, on=("users.id", "borrowed.user_id"))
        .left_join(finished, on=("users.id", "finished.user_id"))
        .order_by("users.name")
        .select(
            "users.librarian",
            "borrowed.loans",
            "borrowed.returned",
            "finished.books",
            user_id=col("users.id"),
            person=col("users.name"),
        )
    )


def reads_by(db: BIDBMS, user_id: int) -> Query:
    """A person's reading, what they are in the middle of first."""
    return (
        db.table("reads")
        .join("books", on=("reads.book_id", "books.id"))
        .join("authors", on=("books.author_id", "authors.id"))
        .where("reads.user_id", "=", user_id)
        .order_by("reads.finished_at", "desc", nulls="first")
        .order_by("reads.started_at", "desc")
        .order_by("reads.id")
        .select(
            "reads.id",
            "reads.started_at",
            "reads.finished_at",
            "reads.status",
            "reads.pages_read",
            "reads.book_id",
            "books.title",
            "books.pages",
            author=col("authors.name"),
        )
    )


# The library in numbers


def overdue(db: BIDBMS, today: date) -> Query:
    return open_loans(db).where("due_at", "<", today)


def loans_per_person(db: BIDBMS) -> Query:
    """The average number of loans, counting the people with none."""
    per_person = (
        db.table("users")
        .left_join("loans", on=("users.id", "loans.user_id"))
        .group_by("users.id")
        .aggregate(loans=fn.count("loans.id"))
    )
    return per_person.aggregate(average=fn.avg("loans"))


def most_borrowed(db: BIDBMS) -> Query:
    return (
        db.table("loans")
        .join("copies", on=("loans.copy_id", "copies.id"))
        .join("books", on=("copies.book_id", "books.id"))
        .group_by("copies.book_id", "books.title")
        .aggregate(loans=fn.count(), people=fn.count_distinct("loans.user_id"))
        .order_by("loans", "desc")
        .order_by("title")
        .order_by("book_id")
        .limit(5)
    )


def pages_read(db: BIDBMS) -> Query:
    return (
        db.table("reads")
        .join("users", on=("reads.user_id", "users.id"))
        .group_by("reads.user_id", person=col("users.name"))
        .aggregate(reads=fn.count(), pages=fn.sum("reads.pages_read"))
        .order_by("pages", "desc")
        .order_by("user_id")
    )


def finished_each_year(db: BIDBMS) -> Query:
    return (
        db.table("reads")
        .where("status", "=", "finished")
        .group_by(year=fn.year("finished_at"))
        .aggregate(books=fn.count())
        .order_by("year", "desc")
    )


def typical_length(db: BIDBMS) -> Query:
    return db.table("books").aggregate(pages=fn.median("pages"))


def long_for_their_author(db: BIDBMS) -> Query:
    """The books longer than their own author's average."""
    per_author = (
        db.table("books")
        .group_by("author_id")
        .aggregate(average=fn.avg("pages"))
        .as_table("per_author")
    )
    return (
        db.table("books")
        .join(per_author, on=("books.author_id", "per_author.author_id"))
        .join("authors", on=("books.author_id", "authors.id"))
        .where("books.pages", ">", col("per_author.average"))
        .order_by("books.pages", "desc")
        .order_by("books.id")
        .select(
            "books.title",
            "books.pages",
            "per_author.average",
            book_id=col("books.id"),
            author=col("authors.name"),
        )
    )
