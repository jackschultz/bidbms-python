"""Every form the pages send. Each makes one change, then goes back to a page."""

import re
from decimal import Decimal
from typing import Any

from . import changes
from .changes import Refused
from .layout import day_text
from .pages import book_form
from .web import Request, Response, Route, cookie, go, routes

ROUTES: list[Route] = []
route = routes(ROUTES)


def back(request: Request, said: str) -> Response:
    return go(request.form.get("back", "/"), said)


# Anyone who said who they are


@route("POST", "/books/{book_id}/ask", needs="user")
def ask(request: Request, book_id: int) -> Response:
    changes.ask(request.db, request.user_id, book_id, request.now)
    return back(request, "Asked for.")


@route("POST", "/books/{book_id}/cancel", needs="user")
def cancel(request: Request, book_id: int) -> Response:
    changes.cancel(request.db, request.user_id, book_id)
    return back(request, "Cancelled.")


@route("POST", "/books/{book_id}/read", needs="user")
def start_reading(request: Request, book_id: int) -> Response:
    changes.start_reading(request.db, request.user_id, book_id, request.today)
    return back(request, "Started.")


@route("POST", "/reads/{read_id}/turn", needs="user")
def turn(request: Request, read_id: int) -> Response:
    page = request.number("page")
    changes.turn_to(request.db, request.user_id, read_id, page)
    return back(request, f"You are on page {page}.")


@route("POST", "/reads/{read_id}/finish", needs="user")
def finish(request: Request, read_id: int) -> Response:
    changes.finish(request.db, request.user_id, read_id, request.today)
    return back(request, "Finished.")


@route("POST", "/reads/{read_id}/stop", needs="user")
def stop(request: Request, read_id: int) -> Response:
    changes.stop(request.db, request.user_id, read_id)
    return back(request, "Stopped.")


@route("POST", "/books/{book_id}/review", needs="user")
def review(request: Request, book_id: int) -> Response:
    written = request.text("rating")
    if written and not re.fullmatch(r"[0-9](\.[0-9]{1,2})?", written):
        raise Refused("A rating is from 0 to 5, such as 4.75.")
    rating = Decimal(written) if written else None
    notes = request.form.get("notes", "").strip() or None
    today = request.today
    changes.review(request.db, request.user_id, book_id, rating, notes, today)
    return back(request, "Review saved.")


@route("POST", "/loans/{loan_id}/renew", needs="user")
def renew(request: Request, loan_id: int) -> Response:
    me, librarian = request.user_id, request.is_librarian
    due = changes.renew(request.db, loan_id, me, request.today, librarian=librarian)
    return back(request, f"Renewed, and due {day_text(due)}.")


# The librarian


@route("POST", "/copies/{copy_id}/lend", needs="librarian")
def lend(request: Request, copy_id: int) -> Response:
    due = changes.lend(request.db, copy_id, request.number("to"), request.today)
    return back(request, f"Lent, and due {day_text(due)}.")


@route("POST", "/books/{book_id}/lend", needs="librarian")
def lend_any_copy(request: Request, book_id: int) -> Response:
    to = request.number("to")
    due = changes.lend_any_copy(request.db, book_id, to, request.today)
    return back(request, f"Lent, and due {day_text(due)}.")


@route("POST", "/loans/{loan_id}/back", needs="librarian")
def take_back(request: Request, loan_id: int) -> Response:
    changes.take_back(request.db, loan_id, request.today)
    return back(request, "Back on the shelf.")


@route("POST", "/books/{book_id}/copies", needs="librarian")
def add_copy(request: Request, book_id: int) -> Response:
    hardcover = "hardcover" in request.form
    number = changes.add_copy(request.db, book_id, hardcover, request.now)
    return back(request, f"Added copy no. {number}.")


def typed_book(request: Request) -> dict[str, Any]:
    title, author = request.text("title"), request.text("author")
    if not title or not author:
        raise Refused("A book needs a title and an author.")
    year, pages = request.number("year"), request.number("pages")
    return {"title": title, "author": author, "year": year, "pages": pages}


@route("POST", "/books/new", needs="librarian")
def add_book(request: Request) -> Response:
    hardcover = "hardcover" in request.form
    try:
        book = typed_book(request)
        book_id = changes.add_book(
            request.db, **book, hardcover=hardcover, now=request.now
        )
    except Refused as refusal:
        return book_form(request, "Add a book", request.form, str(refusal))
    return go(f"/books/{book_id}", f"Added {book['title']}.")


@route("POST", "/books/{book_id}/edit", needs="librarian")
def edit_book(request: Request, book_id: int) -> Response:
    try:
        changes.edit_book(request.db, book_id, **typed_book(request))
    except Refused as refusal:
        return book_form(request, "Edit a book", request.form, str(refusal))
    return go(f"/books/{book_id}", "Saved.")


@route("POST", "/users", needs="librarian")
def add_user(request: Request) -> Response:
    name = request.text("name")
    if not name:
        raise Refused("A person needs a name.")
    changes.add_user(request.db, name, librarian="librarian" in request.form)
    return back(request, f"Added {name}.")


# Who you are


@route("POST", "/who")
def pick(request: Request) -> Response:
    response = go(request.form.get("next", "/"))
    response.headers.append(cookie("user", str(request.number("user"))))
    return response


@route("POST", "/leave")
def leave(_request: Request) -> Response:
    response = go("/")
    response.headers.append(cookie("user", ""))
    return response
