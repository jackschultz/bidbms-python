"""The library as a WSGI app, which any Python web server can run."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from bidbms import BIDBMS

from . import forms, pages, queries
from .changes import Refused
from .layout import error_page
from .web import NotFound, Request, Response, cookie, go, local

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIEnvironment

LONGEST_FORM = 64 * 1024
ROUTES = (*pages.ROUTES, *forms.ROUTES)
STYLE = (Path(__file__).parent / "style.css").read_bytes()


class Library:
    """The whole app, on one bidbms folder. It answers one request at a time,
    since a bidbms write reads the table and then writes it."""

    def __init__(
        self,
        data_dir: str | Path,
        clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
        hosts: Collection[str] = ("127.0.0.1", "localhost"),
    ) -> None:
        self.db = BIDBMS(data_dir)
        self.clock = clock
        self.hosts = hosts
        self.lock = Lock()

    def __call__(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        if environ["PATH_INFO"] == "/style.css":
            start_response("200 OK", [("Content-Type", "text/css; charset=utf-8")])
            return [STYLE]
        request = Request(self.db, self.clock())
        # before the lock, since a form can be slow to arrive
        refused = self._read(request, environ)
        with self.lock:
            response = (
                error_page(request, refused) if refused else self._answer(request)
            )
        body = response.body.encode()
        if request.said and response.status is not HTTPStatus.SEE_OTHER:
            response.headers.append(cookie("said", ""))
        headers = [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            *response.headers,
        ]
        status = f"{response.status.value} {response.status.phrase}"
        start_response(status, headers)
        return [] if environ["REQUEST_METHOD"] == "HEAD" else [body]

    def _read(self, request: Request, environ: WSGIEnvironment) -> HTTPStatus | None:
        """Fill in the request, or say why it is refused."""
        # another site can point its own name at this computer
        host = environ.get("HTTP_HOST", "")
        if host.partition(":")[0] not in self.hosts:
            return HTTPStatus.MISDIRECTED_REQUEST
        request.method = environ["REQUEST_METHOD"].replace("HEAD", "GET")
        # WSGI hands the path over as latin-1, whatever it was
        request.path = environ["PATH_INFO"].encode("latin-1").decode(errors="replace")
        request.query = dict(parse_qsl(environ.get("QUERY_STRING", "")))
        # not SimpleCookie, which gives up on all of them at one it can't read
        for each in environ.get("HTTP_COOKIE", "").split(";"):
            name, _, value = each.strip().partition("=")
            request.cookies.setdefault(name, unquote(value))
        said = request.cookies.get("said", "")
        request.said, request.refused = said.removeprefix("!"), said.startswith("!")
        if request.method != "POST":
            return None

        # a browser names the site a form came from, and it has to be this one
        origin = environ.get("HTTP_ORIGIN")
        if origin and urlsplit(origin).netloc != host:
            return HTTPStatus.FORBIDDEN
        length = environ.get("CONTENT_LENGTH") or "0"
        if not length.isdecimal() or int(length) > LONGEST_FORM:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        body = environ["wsgi.input"].read(int(length)).decode(errors="replace")
        request.form = dict(parse_qsl(body))
        return None

    def _answer(self, request: Request) -> Response:
        picked = request.cookies.get("user", "")
        if re.fullmatch(r"[0-9]{1,18}", picked):
            request.user = request.first(queries.user(request.db, int(picked)))
        for each in ROUTES:
            found = each.path.fullmatch(request.path)
            if not found or each.method != request.method:
                continue
            if each.needs and request.user is None:
                is_page = request.method == "GET"
                back = request.path if is_page else request.form.get("back", "")
                return go(f"/who?next={quote(local(back))}")
            if each.needs == "librarian" and not request.is_librarian:
                return error_page(request, HTTPStatus.FORBIDDEN)
            numbers = {name: int(value) for name, value in found.groupdict().items()}
            try:
                return each.handler(request, **numbers)
            except NotFound:
                break
            except Refused as refusal:
                return go(request.form.get("back", "/"), str(refusal), refused=True)
        return error_page(request, HTTPStatus.NOT_FOUND)
