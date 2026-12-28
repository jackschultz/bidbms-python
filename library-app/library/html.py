"""HTML from Python calls. Text is escaped unless it is already Html."""

from collections.abc import Iterable
from html import escape

VOID = {"input", "link", "meta", "br"}


class Html(str):
    """Text that is already HTML, so it goes in as it is."""

    __slots__ = ()


type Child = str | int | Iterable[Child] | None


def text(child: Child) -> Html:
    if isinstance(child, Html):
        return child
    if child is None:
        return Html()
    if isinstance(child, str | int):
        return Html(escape(str(child)))
    return Html("".join(text(each) for each in child))


def tag(
    name: str, /, *children: Child, **attributes: str | int | bool | None
) -> Html:
    """tag("a", "Catch-22", href="/books/10"). class_ is class, and True is bare."""
    written = ""
    for key, value in attributes.items():
        if value is None or value is False:
            continue
        written += " " + key.rstrip("_").replace("_", "-")
        if value is not True:
            written += f'="{escape(str(value))}"'
    if name in VOID:
        return Html(f"<{name}{written}>")
    return Html(f"<{name}{written}>{text(children)}</{name}>")
