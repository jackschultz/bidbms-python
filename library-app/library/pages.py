"""Every page: its queries first, then what it shows."""

from collections.abc import Mapping
from datetime import date

from . import queries
from .html import Child, Html, tag
from .layout import (
    action,
    book_link,
    day,
    due,
    due_in_words,
    field,
    link,
    page,
    plural,
    rating,
    table,
    tick,
)
from .queries import Row
from .web import NotFound, Request, Response, Route, local, routes

ROUTES: list[Route] = []
route = routes(ROUTES)
PER_PAGE = 20


# The shelf


@route("GET", "/")
def shelf(request: Request) -> Response:
    words = " ".join(request.query.get("q", "").split())
    only_here = request.query.get("here") == "yes"
    sort = request.query.get("sort", "title")
    sort = sort if sort in queries.SORTS else "title"
    asked = request.query.get("page", "1")

    found = queries.books(request.db, words=words, only_here=only_here)
    total = request.count(found)
    pages = max(1, -(-total // PER_PAGE))
    at = min(int(asked), pages) if asked.isascii() and asked.isdecimal() else 1
    at = max(at, 1)
    ordered = queries.shelf(request.db, found, sort)
    books = request.all(ordered.offset((at - 1) * PER_PAGE).limit(PER_PAGE))

    here = "yes" if only_here else ""
    box = tag("input", type="search", name="q", value=words, id="q")
    search = tag(
        "form",
        field("Title or author", box),
        tick("here", "On the shelf now", ticked=only_here),
        tag("input", type="hidden", name="sort", value=sort),
        tag("button", "Search"),
        class_="search",
        role="search",
    )
    if not books:
        empty = tag("p", "No book matches. ", link("/", "Show every book"))
        return page(request, "Shelf", tag("h1", "The shelf"), search, empty)

    def sorted_by(name: str, label: str) -> Html:
        if name == sort:
            return tag("span", label, class_="sorted")
        return link("/", label, q=words, here=here, sort=name)

    turns = [
        link("/", label, q=words, here=here, sort=sort, page=str(to))
        for label, to in (("Earlier", at - 1), ("Later", at + 1))
        if 1 <= to <= pages
    ]
    return page(
        request,
        "Shelf",
        tag("h1", "The shelf"),
        search,
        _spines(books),
        tag("p", plural(total, "book"), f", page {at} of {pages}" if pages > 1 else ""),
        _books(
            books,
            sorted_by("title", "Title"),
            sorted_by("author", "Author"),
            sorted_by("newest", "Year"),
            sorted_by("longest", "Pages"),
            sorted_by("rating", "Rating"),
        ),
        tag("nav", turns, class_="turns") if turns else None,
    )


def _spines(books: list[Row]) -> Html:
    """The books standing on a shelf, as thick as they are long. One whose
    copies are all out is a gap. The table under it says the same in words."""
    spines = [
        tag(
            "a",
            tag("span", row["title"]),
            href=f"/books/{row['book_id']}",
            class_=None if row["here"] else "gap",
            style=f"--thick: {min(18 + row['pages'] // 20, 90)}px",
            tabindex="-1",
        )
        for row in books
    ]
    return tag("div", spines, class_="shelf", aria_hidden="true")


def _books(books: list[Row], *headings: Child) -> Html:
    return table(
        (*headings, "Here now"),
        (
            (
                book_link(row),
                link(f"/authors/{row['author_id']}", row["author"]),
                str(row["year"]),
                row["pages"],
                rating(row["rating"]),
                _here(row),
            )
            for row in books
        ),
        kinds="--NNn",
    )


def _here(row: Row) -> Html:
    here, owned = row["here"] or 0, row["owned"] or 0
    words = f"{here} of {owned}" if here else "Out" if owned else "No copies"
    return tag("span", words, class_="here" if here else "out")


# One book


@route("GET", "/books/{book_id}")
def book(request: Request, book_id: int) -> Response:
    db = request.db
    row = request.first(queries.book(db, book_id))
    if row is None:
        raise NotFound
    copies = request.all(queries.copies_of(db, book_id))
    waiting = request.all(queries.requests(db).where("book_id", "=", book_id))
    reviews = request.all(queries.reviews_of(db, book_id))
    reads = request.all(queries.reads_of(db, book_id))
    people = request.all(queries.names(db)) if request.is_librarian else []

    by = link(f"/authors/{row['author_id']}", row["author"])
    facts = f", {row['year']}. {plural(row['pages'], 'page')}."
    average = row["rating"]
    rated = None if average is None else f" Rated {average:.2f} of 5."
    change = link(f"/books/{book_id}/edit", "Edit") if request.is_librarian else None
    return page(
        request,
        row["title"],
        tag("div", tag("h1", row["title"]), change, class_="row"),
        tag("p", by, facts, rated),
        _yours(request, book_id, row["pages"], copies, waiting, reads),
        tag("h2", "Copies"),
        _copies(request, copies, people),
        (request.is_librarian and _add_copy(request, book_id)) or None,
        waiting and (tag("h2", "Waiting"), _waiting(waiting)),
        tag("h2", "Reviews"),
        [_review(each) for each in reviews] or tag("p", "No reviews yet."),
        request.user and _write_review(request, book_id),
        reads and (tag("h2", "Read by"), _readers(reads)),
    )


def _yours(
    request: Request,
    book_id: int,
    pages: int,
    copies: list[Row],
    waiting: list[Row],
    reads: list[Row],
) -> Html:
    """What the person looking has to do with this book, and can do next."""
    if request.user is None:
        who = tag("a", "Say who you are", href=f"/who?next={request.path}")
        return tag("p", who, " to borrow or review this book.")
    me = request.user_id
    here = any(copy["loan_id"] is None for copy in copies)
    mine = next((copy for copy in copies if copy["user_id"] == me), None)
    place = next((n for n, row in enumerate(waiting, 1) if row["user_id"] == me), 0)
    parts: list[Child] = []
    if mine:
        until = due_in_words(mine["due_at"], request.today)
        parts.append(tag("p", "You have it, ", until))
    elif place:
        said = f"You asked for it, and are number {place} in line."
        cancel = action(request, f"/books/{book_id}/cancel", "Cancel")
        parts += [tag("p", said), cancel]
    else:
        label = "Ask to borrow it" if here else "Ask for it when it's back"
        parts.append(action(request, f"/books/{book_id}/ask", label))
    theirs = (row for row in reads if row["user_id"] == me)
    reading = next((row for row in theirs if row["status"] == "reading"), None)
    if reading:
        parts.append(_reading(request, reading, pages))
    else:
        parts.append(action(request, f"/books/{book_id}/read", "Start reading"))
    return tag("section", parts, class_="yours row")


def _reading(request: Request, row: Row, pages: int) -> Html:
    """The forms for a book someone is in the middle of."""
    path = f"/reads/{row['id']}"
    box = tag(
        "input",
        type="number",
        name="page",
        value=row["pages_read"],
        min=0,
        max=pages,
        required=True,
    )
    return tag(
        "div",
        action(request, f"{path}/turn", "Save", field("You are on page", box)),
        action(request, f"{path}/finish", "Finished it"),
        action(request, f"{path}/stop", "Stopped reading"),
        class_="row",
    )


def _copies(request: Request, copies: list[Row], people: list[Row]) -> Html:
    def where(copy: Row) -> Child:
        if copy["loan_id"] is None:
            return tag("span", "On the shelf", class_="here")
        until = due_in_words(copy["due_at"], request.today)
        return (copy["person"], " has it, ", until)

    def change(copy: Row) -> Html:
        if copy["loan_id"] is not None:
            return action(request, f"/loans/{copy['loan_id']}/back", "It's back")
        options = [tag("option", row["name"], value=row["id"]) for row in people]
        to = tag("select", options, name="to", aria_label="Lend to")
        return action(request, f"/copies/{copy['id']}/lend", "Lend", to)

    rows = [
        (
            f"{copy['copy_num']}, "
            + ("hardcover" if copy["hardcover"] else "paperback"),
            where(copy),
            *([change(copy)] if request.is_librarian else []),
            day(copy["acquired_on"]),
        )
        for copy in copies
    ]
    change_heading = ["Change"] if request.is_librarian else []
    headings = ["Copy", "Where it is", *change_heading, "Here since"]
    return table(headings, rows, kinds="---W" if request.is_librarian else "--W")


def _add_copy(request: Request, book_id: int) -> Html:
    path = f"/books/{book_id}/copies"
    return action(request, path, "Add a copy", tick("hardcover", "Hardcover"))


def _waiting(waiting: list[Row]) -> Html:
    rows = ((row["person"], day(_local(row))) for row in waiting)
    return table(("Who", "Asked"), rows)


def _local(row: Row) -> date:
    asked: date = row["asked_at"].astimezone().date()
    return asked


def _review(row: Row) -> Html:
    given = row["rating"]
    return tag(
        "article",
        row["notes"] and tag("p", row["notes"], class_="notes"),
        tag(
            "p",
            row["person"],
            f" gave it {given:.2f}, " if given is not None else ", ",
            day(row["reviewed_at"]),
        ),
        class_="review",
    )


def _write_review(request: Request, book_id: int) -> Html:
    stars = tag(
        "input",
        type="number",
        name="rating",
        min=0,
        max=5,
        step="0.05",
        placeholder="0 to 5",
    )
    return action(
        request,
        f"/books/{book_id}/review",
        "Save review",
        field("Your rating", stars),
        field("What did you think?", tag("textarea", name="notes", rows=3)),
    )


def _status(row: Row) -> Child:
    if row["status"] == "finished":
        return ("Finished ", day(row["finished_at"]))
    verb = "Reading, on" if row["status"] == "reading" else "Stopped at"
    return f"{verb} page {row['pages_read']}"


def _readers(reads: list[Row]) -> Html:
    rows = (
        (row["person"], day(row["started_at"]), _status(row)) for row in reads
    )
    return table(("Who", "Started", "How it went"), rows)


# Authors


@route("GET", "/authors")
def authors(request: Request) -> Response:
    rows = request.all(queries.authors(request.db))
    shown = table(
        ("Author", "Books", "Pages", "Rating"),
        (
            (
                link(f"/authors/{row['id']}", row["name"]),
                row["books"] or 0,
                f"{row['pages'] or 0:,}",
                rating(row["rating"]),
            )
            for row in rows
        ),
        kinds="-nnn",
    )
    return page(request, "Authors", tag("h1", "Authors"), shown)


@route("GET", "/authors/{author_id}")
def author(request: Request, author_id: int) -> Response:
    row = request.first(queries.author(request.db, author_id))
    if row is None:
        raise NotFound
    found = queries.books(request.db, author_id=author_id)
    books = request.all(queries.shelf(request.db, found, "newest"))
    headings = ("Title", "Author", "Year", "Pages", "Rating")
    return page(
        request,
        row["name"],
        tag("h1", row["name"]),
        books and (_spines(books), _books(books, *headings)),
    )


# One person's own page


@route("GET", "/me", needs="user")
def me(request: Request) -> Response:
    return _person(request, request.user_id, "Yours", own=True)


@route("GET", "/users/{user_id}", needs="librarian")
def user(request: Request, user_id: int) -> Response:
    row = request.first(queries.user(request.db, user_id))
    if row is None:
        raise NotFound
    return _person(request, user_id, row["name"], own=user_id == request.user_id)


def _person(request: Request, user_id: int, title: str, *, own: bool) -> Response:
    db = request.db
    loans = request.all(queries.loans_to(db, user_id))
    asked = request.all(queries.requests(db).where("user_id", "=", user_id))
    reads = request.all(queries.reads_by(db, user_id))
    out = [row for row in loans if row["returned_at"] is None]
    back = [row for row in loans if row["returned_at"] is not None]
    now = [row for row in reads if row["status"] == "reading"]
    before = [row for row in reads if row["status"] != "reading"]

    def reading(row: Row) -> Html:
        at = f", {row['pages_read']} of {row['pages']} pages"
        forms = _reading(request, row, row["pages"]) if own else None
        return tag("article", tag("p", book_link(row), at), forms)

    def ask(row: Row) -> tuple[Child, ...]:
        here = "On the shelf" if row["here"] else "Every copy is out"
        cancel = action(request, f"/books/{row['book_id']}/cancel", "Cancel")
        return (book_link(row), day(_local(row)), here, *([cancel] if own else []))

    borrowed = table(
        ("Book", "Lent", "Due", *(["Change"] if own else [])),
        (
            (
                book_link(row),
                day(row["lent_at"]),
                due(row["due_at"], request.today),
                *([_renew(request, row)] if own else []),
            )
            for row in out
        ),
        kinds="-W",
    )
    asks = ("Book", "Asked", "Now", *(["Change"] if own else []))
    history = (
        (book_link(row), day(row["lent_at"]), day(row["returned_at"]))
        for row in back
    )
    log = (
        (
            book_link(row),
            row["author"],
            day(row["started_at"]),
            _status(row),
        )
        for row in before
    )
    return page(
        request,
        title,
        tag("h1", title),
        tag("h2", "Borrowed now"),
        borrowed if out else tag("p", "Nothing is out."),
        asked and (tag("h2", "Asked for"), table(asks, map(ask, asked))),
        now and (tag("h2", "Reading"), map(reading, now)),
        before
        and (
            tag("h2", "Read before"),
            table(("Book", "Author", "Started", "How it went"), log),
        ),
        back
        and (
            tag("h2", "Borrowed before"),
            table(("Book", "Lent", "Back"), history),
        ),
    )


def _renew(request: Request, row: Row) -> Html:
    return action(request, f"/loans/{row['id']}/renew", "Renew")


# The librarian's pages


@route("GET", "/desk", needs="librarian")
def desk(request: Request) -> Response:
    waiting = request.all(queries.requests(request.db))
    out = request.all(queries.loans_out(request.db))

    def lend(row: Row) -> Child:
        if not row["here"]:
            return "Every copy is out"
        to = tag("input", type="hidden", name="to", value=row["user_id"])
        return action(request, f"/books/{row['book_id']}/lend", "Lend", to)

    asked = (
        (_person_link(row), book_link(row), day(_local(row)), lend(row))
        for row in waiting
    )
    loans = (
        (
            book_link(row),
            _person_link(row),
            day(row["lent_at"]),
            due(row["due_at"], request.today),
            tag(
                "div",
                action(request, f"/loans/{row['id']}/back", "It's back"),
                _renew(request, row),
                class_="row",
            ),
        )
        for row in out
    )
    return page(
        request,
        "Desk",
        tag("div", tag("h1", "Desk"), link("/books/new", "Add a book"), class_="row"),
        tag("h2", "Asked for"),
        table(("Who", "Book", "Asked", "Change"), asked)
        if waiting
        else tag("p", "Nobody is waiting."),
        tag("h2", "Out now"),
        table(("Book", "Who", "Lent", "Due", "Change"), loans, kinds="--W")
        if out
        else tag("p", "Every copy is on the shelf."),
    )


def _person_link(row: Row) -> Html:
    return link(f"/users/{row['user_id']}", row["person"])


@route("GET", "/users", needs="librarian")
def users(request: Request) -> Response:
    rows = request.all(queries.people(request.db))
    shown = table(
        ("Name", "Out now", "All loans", "Books finished"),
        (
            (
                (_person_link(row), " (librarian)" if row["librarian"] else None),
                (row["loans"] or 0) - (row["returned"] or 0),
                row["loans"] or 0,
                row["books"] or 0,
            )
            for row in rows
        ),
        kinds="-nnn",
    )
    name = tag("input", name="name", required=True, maxlength=80)
    librarian = tick("librarian", "Librarian")
    add = action(request, "/users", "Add", field("Name", name), librarian)
    heading = tag("h2", "Add a person")
    return page(request, "People", tag("h1", "People"), shown, heading, add)


@route("GET", "/books/new", needs="librarian")
def new_book(request: Request) -> Response:
    return book_form(request, "Add a book", {})


@route("GET", "/books/{book_id}/edit", needs="librarian")
def edit_book(request: Request, book_id: int) -> Response:
    row = request.first(queries.book(request.db, book_id))
    if row is None:
        raise NotFound
    typed = {
        "title": row["title"],
        "author": row["author"],
        "year": row["year"],
        "pages": row["pages"],
    }
    return book_form(request, "Edit a book", typed)


def book_form(
    request: Request, heading: str, typed: Mapping[str, str | int], refused: str = ""
) -> Response:
    """The form for a book. It sends to its own address, and when that is
    refused it is shown again, holding what was typed."""

    def box(name: str, label: str, **more: str | int) -> Html:
        kept = tag("input", name=name, value=typed.get(name), required=True, **more)
        return field(label, kept)

    new = request.path == "/books/new"
    form = action(
        request,
        request.path,
        "Add it" if new else "Save",
        box("title", "Title", maxlength=200),
        box("author", "Author", maxlength=120),
        box("year", "Year", inputmode="numeric", pattern="[0-9]{1,4}"),
        box("pages", "Pages", inputmode="numeric", pattern="[0-9]{1,5}"),
        tick("hardcover", "Hardcover", ticked="hardcover" in typed) if new else None,
    )
    return page(
        request,
        heading,
        tag("h1", heading),
        refused and tag("p", refused, class_="said refused", role="alert"),
        tag("div", form, class_="stack"),
    )


# The library in numbers


@route("GET", "/numbers")
def numbers(request: Request) -> Response:
    db = request.db
    books = request.count(db.table("books"))
    copies = request.count(db.table("copies"))
    out = request.count(queries.open_loans(db))
    late = request.count(queries.overdue(db, request.today))
    average = request.first(queries.loans_per_person(db))
    most = request.all(queries.most_borrowed(db))
    pages = request.all(queries.pages_read(db))
    years = request.all(queries.finished_each_year(db))
    long = request.all(queries.long_for_their_author(db))
    typical = request.first(queries.typical_length(db))
    # a query with no group key answers one row
    assert average is not None and typical is not None

    totals = (
        ("Books", f"{books:,}"),
        ("Copies", f"{copies:,}"),
        ("Out now", f"{out:,}"),
        ("Overdue", f"{late:,}"),
        ("Loans per person", f"{average['average'] or 0:.2f}"),
        ("Median pages", f"{typical['pages'] or 0:,.0f}"),
    )
    return page(
        request,
        "Numbers",
        tag("h1", "Numbers"),
        tag(
            "dl",
            (tag("div", tag("dt", name), tag("dd", value)) for name, value in totals),
        ),
        tag("h2", "Borrowed the most"),
        table(
            ("Book", "Loans", "People"),
            ((book_link(row), row["loans"], row["people"]) for row in most),
            kinds="-nn",
        ),
        tag("h2", "Pages read"),
        table(
            ("Who", "Reads", "Pages"),
            ((row["person"], row["reads"], f"{row['pages']:,}") for row in pages),
            kinds="-nn",
        ),
        tag("h2", "Books finished each year"),
        table(
            ("Year", "Books"),
            ((row["year"], row["books"]) for row in years),
            kinds="-n",
        ),
        tag("h2", "Longer than their author's average"),
        table(
            ("Book", "Author", "Pages", "Author's average"),
            (
                (
                    book_link(row),
                    row["author"],
                    row["pages"],
                    f"{row['average']:.1f}",
                )
                for row in long
            ),
            kinds="--nn",
        ),
    )


# Who you are


@route("GET", "/who")
def who(request: Request) -> Response:
    """Pick a name. There are no passwords while this runs on one computer."""
    after = local(request.query.get("next", "/"))
    people = request.all(queries.names(request.db))

    def pick(row: Row) -> Html:
        label = (row["name"], tag("small", "Librarian") if row["librarian"] else None)
        hidden = tag("input", type="hidden", name="user", value=row["id"])
        after_it = tag("input", type="hidden", name="next", value=after)
        button = tag("button", label)
        return tag("form", hidden, after_it, button, method="post", action="/who")

    leave = request.user and action(request, "/leave", "None of these")
    return page(
        request,
        "Who are you?",
        tag("h1", "Who are you?"),
        tag("div", map(pick, people), leave, class_="people"),
    )

