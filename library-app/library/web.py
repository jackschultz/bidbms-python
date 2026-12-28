"""What a page is given, what it answers with, and which path is whose."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

from bidbms import BIDBMS, Query

from .changes import Refused
from .html import Html
from .queries import Row


@dataclass(frozen=True)
class Ran:
    """A query a page ran, kept to show at the bottom of the page."""

    sql: str
    params: list[Any]
    rows: int
    seconds: float


@dataclass
class Request:
    db: BIDBMS
    now: datetime
    method: str = "GET"
    path: str = "/"
    query: dict[str, str] = field(default_factory=dict)
    form: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    user: Row | None = None
    said: str = ""
    refused: bool = False
    ran: list[Ran] = field(default_factory=list)

    @property
    def today(self) -> date:
        return self.now.date()

    @property
    def user_id(self) -> int:
        assert self.user is not None  # the route asked for a user
        user_id: int = self.user["id"]
        return user_id

    @property
    def is_librarian(self) -> bool:
        return self.user is not None and self.user["librarian"]

    def all(self, query: Query) -> list[Row]:
        started = time.perf_counter()
        rows = query.all()
        self._keep(query.sql(), len(rows), started)
        return rows

    def first(self, query: Query) -> Row | None:
        started = time.perf_counter()
        row = query.first()
        self._keep(query.sql(), int(row is not None), started)
        return row

    def count(self, query: Query) -> int:
        started = time.perf_counter()
        found = query.count()
        self._keep(query.sql(count=True), 1, started)
        return found

    def _keep(self, sql: tuple[str, list[Any]], rows: int, started: float) -> None:
        self.ran.append(Ran(*sql, rows, time.perf_counter() - started))

    def text(self, name: str) -> str:
        return " ".join(self.form.get(name, "").split())

    def number(self, name: str) -> int:
        written = self.text(name)
        if not re.fullmatch(r"[0-9]{1,9}", written):
            raise Refused(f"{name.replace('_', ' ').capitalize()} is a whole number.")
        return int(written)


@dataclass
class Response:
    body: Html = field(default_factory=Html)
    status: HTTPStatus = HTTPStatus.OK
    headers: list[tuple[str, str]] = field(default_factory=list)


class NotFound(Exception):
    """There is nothing at this address."""


type Handler = Callable[..., Response]


@dataclass(frozen=True)
class Route:
    method: str
    path: re.Pattern[str]
    handler: Handler
    needs: str  # "", "user" or "librarian"


def routes(kept: list[Route]) -> Callable[..., Callable[[Handler], Handler]]:
    """The decorator that adds a module's handlers to its list of routes."""

    def route(
        method: str, path: str, *, needs: str = ""
    ) -> Callable[[Handler], Handler]:
        # /books/{book_id} hands the handler book_id, a number
        pattern = re.sub(r"\{(\w+)\}", r"(?P<\1>[0-9]{1,18})", path)

        def add(handler: Handler) -> Handler:
            kept.append(Route(method, re.compile(pattern), handler, needs))
            return handler

        return add

    return route


def local(path: str) -> str:
    """The path when it is on this site, and the front page when it isn't."""
    return path if re.fullmatch(r"/(?![/\\])[!-\[\]-~]*", path) else "/"


def cookie(name: str, value: str) -> tuple[str, str]:
    ends = "" if value else "; Max-Age=0"
    kept = f"{name}={quote(value)}; Path=/; HttpOnly; SameSite=Lax{ends}"
    return ("Set-Cookie", kept)


def go(path: str, said: str = "", *, refused: bool = False) -> Response:
    """Send the browser to a page, which shows what was said once."""
    headers = [("Location", quote(local(path), safe="/?=&%+-._~"))]
    if said:
        headers.append(cookie("said", ("!" if refused else "") + said))
    return Response(status=HTTPStatus.SEE_OTHER, headers=headers)
