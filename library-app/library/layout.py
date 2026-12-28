"""The frame around every page, and the parts more than one page shows."""

from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from http import HTTPStatus
from urllib.parse import urlencode

from .html import Child, Html, tag
from .queries import Row
from .web import Request, Response

ERRORS = {
    HTTPStatus.NOT_FOUND: "There is nothing at this address.",
    HTTPStatus.FORBIDDEN: "Only a librarian can do that.",
    HTTPStatus.REQUEST_ENTITY_TOO_LARGE: "That form is too long.",
    HTTPStatus.MISDIRECTED_REQUEST: "The library is not at this address.",
}


def page(
    request: Request, title: str, *main: Child, status: HTTPStatus = HTTPStatus.OK
) -> Response:
    head = (
        tag("meta", charset="utf-8"),
        tag("meta", name="viewport", content="width=device-width, initial-scale=1"),
        tag("title", f"{title} · Library"),
        tag("link", rel="stylesheet", href="/style.css"),
    )
    said = request.said and tag(
        "p", request.said, class_="said refused" if request.refused else "said",
        role="alert" if request.refused else "status",
    )
    body = (
        tag("header", _links(request)),
        tag("main", said or None, main),
        tag("footer", _queries(request)),
    )
    written = tag("html", tag("head", head), tag("body", body), lang="en")
    return Response(Html("<!doctype html>" + written), status)


def error_page(request: Request, status: HTTPStatus) -> Response:
    title = status.phrase.capitalize()
    said = tag("p", ERRORS[status])
    return page(request, title, tag("h1", title), said, status=status)


def _links(request: Request) -> Html:
    links = [("/", "Shelf"), ("/authors", "Authors"), ("/numbers", "Numbers")]
    if request.user is not None:
        links.append(("/me", "Yours"))
    if request.is_librarian:
        links += [("/desk", "Desk"), ("/users", "People")]
    shown = [
        tag("a", name, href=path, aria_current="page" if at else None)
        for path, name in links
        for at in [request.path == path]
    ]
    who = "Who are you?" if request.user is None else request.user["name"]
    return tag("nav", shown, tag("a", who, href="/who", class_="who"))


def _queries(request: Request) -> Html:
    """The queries this page ran, since showing bidbms at work is the point."""
    total = sum(each.seconds for each in request.ran) * 1000
    ran = [
        tag(
            "li",
            tag("code", each.sql),
            tag(
                "p",
                f"with {', '.join(map(str, each.params))}. " if each.params else None,
                f"{plural(each.rows, 'row')}, {each.seconds * 1000:.1f} ms",
            ),
        )
        for each in request.ran
    ]
    summary = f"{plural(len(ran), 'query', 'queries')} on bidbms, {total:.0f} ms"
    return tag("details", tag("summary", summary), tag("ol", ran))


def plural(number: int, one: str, many: str = "") -> str:
    return f"{number:,} {one if number == 1 else many or one + 's'}"


def day_text(value: date) -> str:
    return f"{value.day} {value:%b %Y}"


def day(value: date) -> Html:
    return tag("time", day_text(value), datetime=value.isoformat())


def due(value: date, today: date) -> Html:
    late = (today - value).days
    if late > 0:
        return tag("strong", plural(late, "day"), " late", class_="late")
    return tag("span", "today") if late == 0 else day(value)


def due_in_words(value: date, today: date) -> Child:
    return (None if value < today else "due ", due(value, today))


def rating(value: Decimal | None) -> str:
    return "–" if value is None else f"{value:.2f}"


def link(path: str, words: str, **query: str) -> Html:
    given = {name: value for name, value in query.items() if value}
    return tag("a", words, href=path + (f"?{urlencode(given)}" if given else ""))


def book_link(row: Row) -> Html:
    return link(f"/books/{row['book_id']}", row["title"])


def table(
    headings: Iterable[Child], rows: Iterable[Iterable[Child]], *, kinds: str = ""
) -> Html:
    """kinds has a letter for each column: n for numbers, on the right, and - for
    the rest. In N and W, the same two, a narrow screen leaves the column out."""
    classes = {"n": "n", "N": "n wide", "-": None, "W": "wide"}

    def cells(name: str, row: Iterable[Child], **more: str) -> Html:
        every = zip(row, kinds.ljust(20, "-"), strict=False)
        shown = (tag(name, cell, class_=classes[kind], **more) for cell, kind in every)
        return tag("tr", shown)

    head = tag("thead", cells("th", headings, scope="col"))
    body = tag("tbody", (cells("td", row) for row in rows))
    return tag("div", tag("table", head, body), class_="scroll")


def action(request: Request, path: str, label: str, *fields: Child) -> Html:
    """A form that changes something, then comes back to this page."""
    back = tag("input", type="hidden", name="back", value=request.path)
    button = tag("button", label)
    return tag("form", back, fields, button, method="post", action=path)


def field(label: str, control: Html) -> Html:
    return tag("label", tag("span", label), control)


def tick(name: str, label: str, *, ticked: bool = False) -> Html:
    box = tag("input", type="checkbox", name=name, value="yes", checked=ticked)
    return tag("label", box, tag("span", label), class_="tick")
