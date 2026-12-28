"""The library's tables. One database is one library, and users are its people."""

from bidbms import BIDBMS, Column

# in the order they can be filled, each after the tables it points at
TABLES = (
    "authors",
    "books",
    "copies",
    "users",
    "loans",
    "requests",
    "reads",
    "reviews",
)


def create_tables(db: BIDBMS) -> None:
    def numbered(table: str) -> Column:
        return Column("int", default=db.create_sequence(f"{table}_id_seq"))

    db.create_table(
        "authors",
        {"id": numbered("authors"), "name": "text"},
        primary_key="id",
        unique=["name"],
    )
    db.create_table(
        "books",
        {
            "id": numbered("books"),
            "title": "text",
            "author_id": "int",
            "year": "int",
            "pages": "int",
        },
        primary_key="id",
        unique=[("title", "author_id")],
        foreign_keys={"author_id": ("authors", "id")},
    )
    db.create_table(
        "copies",
        {
            "id": numbered("copies"),
            "book_id": "int",
            "copy_num": Column("int", default=1),
            "hardcover": "bool",
            "acquired_on": "date",
            "added_at": "instant",
        },
        primary_key="id",
        unique=[("book_id", "copy_num")],
        foreign_keys={"book_id": ("books", "id")},
    )
    # A librarian lends, takes back and adds books. Everyone can borrow.
    db.create_table(
        "users",
        {
            "id": numbered("users"),
            "name": "text",
            "librarian": Column("bool", default=False),
        },
        primary_key="id",
        unique=["name"],
    )
    db.create_table(
        "loans",
        {
            "id": numbered("loans"),
            "copy_id": "int",
            "user_id": "int",
            "lent_at": "date",
            "due_at": "date",
            "returned_at": Column("date", nullable=True, default=None),
        },
        primary_key="id",
        unique=[("copy_id", "user_id", "lent_at")],
        foreign_keys={"copy_id": ("copies", "id"), "user_id": ("users", "id")},
    )
    # A row is here while someone waits, so the key holds them to one per book.
    db.create_table(
        "requests",
        {"user_id": "int", "book_id": "int", "asked_at": "instant"},
        primary_key=("user_id", "book_id"),
        foreign_keys={"user_id": ("users", "id"), "book_id": ("books", "id")},
    )
    db.create_table(
        "reads",
        {
            "id": numbered("reads"),
            "user_id": "int",
            "book_id": "int",
            "started_at": "date",
            "finished_at": Column("date", nullable=True, default=None),
            "status": "text",
            "pages_read": "int",
        },
        primary_key="id",
        unique=[("user_id", "book_id", "started_at")],
        foreign_keys={"user_id": ("users", "id"), "book_id": ("books", "id")},
    )
    db.create_table(
        "reviews",
        {
            "id": numbered("reviews"),
            "user_id": "int",
            "book_id": "int",
            "rating": Column("decimal", nullable=True, default=None),
            "notes": Column("text", nullable=True, default=None),
            "reviewed_at": "date",
        },
        primary_key="id",
        unique=[("user_id", "book_id", "reviewed_at")],
        foreign_keys={"user_id": ("users", "id"), "book_id": ("books", "id")},
    )
