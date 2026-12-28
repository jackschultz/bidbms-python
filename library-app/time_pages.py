"""Time every page on a library many times the sample's size.

PYTHONPATH=.. python3 time_pages.py [times the sample, 10 unless given]"""

import csv
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from statistics import median
from typing import Any
from wsgiref.util import setup_testing_defaults

from library.app import Library
from library.tables import TABLES, create_tables

from bidbms import BIDBMS

HERE = Path(__file__).parent
RUNS = 5
PAGES = (
    ("Shelf", "/"),
    ("Search", "/?q=love"),
    ("One book", "/books/1"),
    ("Authors", "/authors"),
    ("One author", "/authors/3"),
    ("Yours", "/me"),
    ("Desk", "/desk"),
    ("People", "/users"),
    ("Numbers", "/numbers"),
)


def copies_of_the_sample(times: int, folder: Path) -> Iterator[Path]:
    """Each table's sample rows written over and over, so its shape stays the
    same. Copy 2 of a book points at copy 2 of its author."""
    rows = {}
    for table in TABLES:
        with open(HERE / f"{table}.csv", newline="", encoding="utf-8") as file:
            rows[table] = list(csv.reader(file, quoting=csv.QUOTE_NOTNULL))
    points_at = {f"{table[:-1]}_id": table for table in TABLES}
    points_at["copy_id"] = "copies"
    for table in TABLES:
        head, *sample = rows[table]
        path = folder / f"{table}.csv"
        with open(path, "w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file, quoting=csv.QUOTE_NOTNULL)
            writer.writerow(head)
            for time_over in range(times):
                for row in sample:
                    writer.writerow(_moved(head, row, time_over, points_at, rows))
        yield path


def _moved(
    head: list[str],
    row: list[str],
    time_over: int,
    points_at: dict[str, str],
    rows: dict[str, list[list[str]]],
) -> list[Any]:
    moved: list[Any] = []
    for column, cell in zip(head, row, strict=True):
        if column in points_at:
            sample_size = len(rows[points_at[column]]) - 1
            moved.append(int(cell) + time_over * sample_size)
        elif column == "name" and time_over:
            moved.append(f"{cell} {time_over + 1}")
        else:
            moved.append(cell)
    return moved


def seconds(app: Library, path: str) -> float:
    path, _, query = path.partition("?")
    environ: dict[str, Any] = {"PATH_INFO": path, "QUERY_STRING": query}
    environ["HTTP_COOKIE"] = "user=1"
    setup_testing_defaults(environ)
    answered: list[str] = []
    started = time.perf_counter()
    app(environ, lambda status, _headers, _error=None: answered.append(status))
    took = time.perf_counter() - started
    if answered != ["200 OK"]:
        raise RuntimeError(f"{path} answered {answered}")
    return took


def main() -> None:
    times = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    with tempfile.TemporaryDirectory() as scratch:
        db = BIDBMS(Path(scratch) / "data")
        create_tables(db)
        for path in copies_of_the_sample(times, Path(scratch)):
            print(f"{path.stem:>9} {db.table(path.stem).copy_from_csv(path):>8,} rows")
        app = Library(db.data_dir)
        print()
        for name, path in PAGES:
            took = median(seconds(app, path) for _ in range(RUNS))
            print(f"{name:>11} {took * 1000:>10,.1f} ms")


if __name__ == "__main__":
    main()
