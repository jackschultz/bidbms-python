"""The library app from outside: a request goes in, and a page comes out."""

import io
import os
import re
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

APP = Path(__file__).parent.parent / "library-app"
sys.path.insert(0, str(APP))

import serve  # noqa: E402
from library.app import Library  # noqa: E402
from library.tables import TABLES, create_tables  # noqa: E402

from tests.reversed_rows import reverse_rows  # noqa: E402

setUpModule = reverse_rows

JACK, SARA, LUCY, MIKE, AMY = 1, 2, 3, 4, 5  # Jack is the librarian
TODAY = date(2026, 12, 21)
LONESOME_DOVE, WIND_UP_BIRD, CATCH_22 = 1, 5, 10


class Browser:
    """Sends requests as one person, and keeps their cookies."""

    def __init__(self, app, user=None):
        self.app = app
        self.cookies = {} if user is None else {"user": str(user)}

    def get(self, path):
        return self._send("GET", path)

    def post(self, path, **form):
        return self._send("POST", path, form)

    def send_from(self, origin, path, **form):
        return self._send("POST", path, form, HTTP_ORIGIN=origin)

    def _send(self, method, path, form=None, **more):
        path, _, query = path.partition("?")
        body = urlencode(form or {}).encode()
        answer = SimpleNamespace(to=None)

        def start_response(status, headers):
            answer.status = int(status[:3])
            for name, value in headers:
                if name == "Set-Cookie":
                    cookie, _, rest = value.partition("=")
                    self.cookies[cookie] = rest.partition(";")[0]
                if name == "Location":
                    answer.to = value

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "HTTP_HOST": "localhost:8000",
            "HTTP_COOKIE": "; ".join(f"{k}={v}" for k, v in self.cookies.items()),
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": io.BytesIO(body),
            **more,
        }
        answer.html = b"".join(self.app(environ, start_response)).decode()
        # what a person reads, without the list of queries under it
        shown = re.sub(r"<details>.*</details>", "", answer.html, flags=re.S)
        answer.text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", shown))
        return answer


class TestLibraryApp(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        noon = datetime(2026, 12, 21, 12, tzinfo=UTC)
        self.app = Library(Path(folder.name) / "data", clock=lambda: noon)
        self.db = self.app.db
        create_tables(self.db)
        for name in TABLES:
            self.db.table(name).copy_from_csv(APP / f"{name}.csv")
        self.visitor = Browser(self.app)
        self.jack, self.sara, self.lucy, self.mike, self.amy = (
            Browser(self.app, user) for user in (JACK, SARA, LUCY, MIKE, AMY)
        )

    def rows(self, table, **equal):
        query = self.db.table(table)
        for column, value in equal.items():
            query = query.where(column, "=", value)
        for column in ("user_id", "book_id") if table == "requests" else ("id",):
            query = query.order_by(column)
        return query.select("*").all()

    def assertSays(self, browser, path, *texts):
        text = browser.get(path).text
        for each in texts:
            self.assertIn(each, text)

    def test_who_can_open_each_page(self):
        everyone = ("/", "/books/1", "/authors", "/authors/3", "/numbers", "/who")
        for browser, own, desk in (
            (self.visitor, 303, 303),
            (self.sara, 200, 403),
            (self.jack, 200, 200),
        ):
            for path in everyone:
                self.assertEqual(browser.get(path).status, 200, path)
            self.assertEqual(browser.get("/me").status, own)
            for path in ("/desk", "/users", "/users/2", "/books/new", "/books/1/edit"):
                self.assertEqual(browser.get(path).status, desk, path)
            for path in ("/books/99", "/authors/99", "/nothing"):
                self.assertEqual(browser.get(path).status, 404, path)

    def test_search_reads_titles_and_authors(self):
        def titles(query):
            shown = self.visitor.get(f"/?{query}").html
            return re.findall(r'<td><a href="/books/\d+">(.*?)</a>', shown)

        self.assertEqual(titles("q=mura+wind"), ["The Wind-Up Bird Chronicle"])
        self.assertEqual(titles("q=%25"), [])
        self.assertEqual(titles("q=KNAUS&sort=longest")[0], "The Morning Star")
        self.assertNotIn("Catch-22", titles("here=yes"))
        self.assertEqual(len(titles("here=yes")), 14)

    def test_pages_of_the_shelf_hold_each_book_once(self):
        books = ({"title": f"Book {n}", "author_id": 1} for n in range(28))
        self.db.table("books").insert_many(
            {**book, "year": 2000, "pages": 100} for book in books
        )
        seen = []
        for page in (1, 2, 3):
            shown = self.visitor.get(f"/?sort=longest&page={page}").html
            seen += re.findall(r'<td><a href="/books/(\d+)"', shown)
        self.assertEqual(sorted(map(int, seen)), list(range(1, 46)))

    def test_more_books_do_not_mean_more_queries(self):
        def queries(path):
            return self.jack.get(path).html.count("<code>")

        paths = ("/", "/desk", "/users", "/authors", "/numbers")
        before = [queries(path) for path in paths]
        for title in ("One", "Two"):
            form = {"title": title, "author": title, "year": 2000, "pages": 10}
            self.jack.post("/books/new", **form)
        self.jack.post("/copies/1/lend", to=MIKE)
        self.assertEqual([queries(path) for path in paths], before)

    def test_a_book_is_asked_for_lent_and_brought_back(self):
        self.mike.post(f"/books/{WIND_UP_BIRD}/ask")
        self.assertSays(self.jack, "/desk", "Mike The Wind-Up Bird Chronicle")

        self.jack.post(f"/books/{WIND_UP_BIRD}/lend", to=MIKE)
        self.assertEqual(self.rows("requests", user_id=MIKE, book_id=WIND_UP_BIRD), [])
        self.assertSays(self.mike, "/me", "Bird Chronicle 21 Dec 2026 20 Jan 2027")
        self.assertSays(self.visitor, "/?q=wind-up", "1 of 2")

        [loan] = self.rows("loans", user_id=MIKE)
        self.jack.post(f"/loans/{loan['id']}/back")
        [loan] = self.rows("loans", user_id=MIKE)
        self.assertEqual(loan["returned_at"], TODAY)
        self.assertSays(self.visitor, "/?q=wind-up", "2 of 2")

    def test_lending_twice_gives_a_person_one_copy(self):
        self.mike.post(f"/books/{WIND_UP_BIRD}/ask")
        for _ in range(2):
            self.jack.post(f"/books/{WIND_UP_BIRD}/lend", to=MIKE)
        self.assertSays(self.jack, "/desk", "They have this book now.")
        self.assertEqual(len(self.rows("loans", user_id=MIKE)), 1)

    def test_a_request_left_behind_by_a_stop_can_be_put_right(self):
        kafka = 6  # one copy, which Sara has
        asked = datetime(2026, 12, 1, tzinfo=UTC)
        self.db.table("requests").insert(user_id=SARA, book_id=kafka, asked_at=asked)
        self.sara.post("/loans/9/renew")
        self.assertEqual(self.rows("loans", id=9)[0]["due_at"], date(2027, 1, 20))
        self.jack.post(f"/books/{kafka}/copies")
        self.jack.post(f"/books/{kafka}/lend", to=SARA)
        self.assertEqual(self.rows("requests", book_id=kafka), [])

    def test_a_copy_lent_back_to_the_same_person_that_day_is_one_loan(self):
        for _ in range(2):
            self.jack.post("/copies/1/lend", to=MIKE)
            [loan] = self.rows("loans", user_id=MIKE)
            self.assertIsNone(loan["returned_at"])
            self.jack.post(f"/loans/{loan['id']}/back")

    def test_a_copy_goes_to_one_person_when_eight_are_lent_it_at_once(self):
        people = [{"name": f"Person {n}"} for n in range(8)]
        self.db.table("users").insert_many(people)
        added = [row["id"] for row in self.rows("users")[-8:]]

        def lend(person):
            Browser(self.app, JACK).post("/copies/1/lend", to=person)

        # switch threads all the time, so that two of them do meet in the middle
        self.addCleanup(sys.setswitchinterval, sys.getswitchinterval())
        sys.setswitchinterval(1e-6)
        with ThreadPoolExecutor(8) as threads:
            list(threads.map(lend, added))
        out = [row for row in self.rows("loans", copy_id=1) if not row["returned_at"]]
        self.assertEqual(len(out), 1)

    def test_one_place_in_line_for_each_person(self):
        self.mike.post(f"/books/{CATCH_22}/ask")
        self.assertSays(self.mike, "/books/10", "already asked", "number 1 in line")
        self.sara.post(f"/books/{CATCH_22}/ask")
        self.assertSays(self.sara, "/", "You have this book now.")
        self.assertEqual(len(self.rows("requests", book_id=CATCH_22)), 2)

    def test_only_a_librarian_lends_and_adds(self):
        before = [self.rows(table) for table in TABLES]
        forms = (
            ("/copies/1/lend", {"to": SARA}),
            ("/books/1/lend", {"to": SARA}),
            ("/loans/7/back", {}),
            ("/users", {"name": "Eve"}),
            ("/books/new", {"title": "T", "author": "A", "year": 1, "pages": 1}),
            ("/books/1/copies", {}),
            ("/books/1/edit", {"title": "T", "author": "A", "year": 1, "pages": 1}),
        )
        for path, form in forms:
            self.assertEqual(self.sara.post(path, **form).status, 403, path)
            self.assertEqual(self.visitor.post(path, **form).to, "/who?next=/", path)
        self.assertEqual([self.rows(table) for table in TABLES], before)

    def test_a_person_changes_only_their_own_reading(self):
        [reading] = self.rows("reads", user_id=SARA, status="reading")
        path = f"/reads/{reading['id']}"
        self.lucy.post(f"{path}/turn", page=300)
        self.lucy.post(f"{path}/stop")
        self.lucy.post(f"{path}/finish")
        self.sara.post(f"{path}/turn", page=454)
        self.assertSays(self.sara, "/me", "Catch-22 has 453 pages.")
        self.assertEqual(self.rows("reads", id=reading["id"]), [reading])

        self.sara.post(f"{path}/turn", page=300)
        self.sara.post(f"{path}/finish")
        [read] = self.rows("reads", id=reading["id"])
        self.assertEqual(
            (read["status"], read["finished_at"], read["pages_read"]),
            ("finished", TODAY, 453),
        )

    def test_a_book_finished_today_stays_finished(self):
        self.mike.post("/books/13/read")
        [read] = self.rows("reads", user_id=MIKE)
        self.mike.post(f"/reads/{read['id']}/stop")
        self.mike.post("/books/13/read")
        self.mike.post(f"/reads/{read['id']}/finish")
        self.mike.post("/books/13/read")
        self.assertSays(self.mike, "/me", "You finished this book today.")
        [read] = self.rows("reads", user_id=MIKE)
        self.assertEqual((read["status"], read["pages_read"]), ("finished", 258))

    def test_a_corrected_length_reaches_the_reads(self):
        form = {"title": "Catch-22", "author": "Joseph Heller", "year": 1961}
        self.jack.post("/books/10/edit", **form, pages=200)
        reads = [(r["status"], r["pages_read"]) for r in self.rows("reads", book_id=10)]
        finished = ("finished", 200)
        self.assertEqual(reads, [finished, finished, ("dnf", 120), ("reading", 200)])

    def test_a_rating_of_zero_and_a_book_with_no_copy_say_so(self):
        self.amy.post("/books/16/review", rating="0")
        self.assertSays(self.visitor, "/books/16", "Rated 0.00 of 5.")
        book = {"title": "New", "author_id": 1, "year": 2000, "pages": 10}
        self.db.table("books").insert(**book)
        self.assertSays(self.visitor, "/?q=new", "No copies")

    def test_a_second_review_that_day_replaces_the_first(self):
        path = f"/books/{LONESOME_DOVE}/review"
        self.amy.post(path, rating="6")
        self.amy.post(path, rating="4.999")
        self.amy.post(path)
        self.assertEqual(self.rows("reviews", user_id=AMY, book_id=1), [])

        self.amy.post(path, rating="4.5", notes="First")
        notes = 'Two lines,\r\n"quoted" <script>alert(1)</script> é'
        self.amy.post(path, rating="4.75", notes=notes)
        [review] = self.rows("reviews", user_id=AMY, book_id=1)
        self.assertEqual((review["rating"], review["notes"]), (Decimal("4.75"), notes))
        shown = self.visitor.get(f"/books/{LONESOME_DOVE}").html
        self.assertIn("&lt;script&gt;", shown)
        self.assertNotIn("<script", shown)

    def test_a_refused_book_keeps_what_was_typed(self):
        form = {"title": "Catch-22", "author": "Joseph Heller", "pages": 453}
        answer = self.jack.post("/books/new", **form, year=1961)
        self.assertIn("Catch-22 by Joseph Heller is already here.", answer.text)
        self.assertIn('value="Joseph Heller"', answer.html)
        answer = self.jack.post("/books/new", **form, year="soon")
        self.assertIn("Year is a whole number.", answer.text)

        form["title"] = "Something Happened"
        answer = self.jack.post("/books/new", **form, year=1974)
        self.assertSays(self.visitor, answer.to, "Something Happened", "On the shelf")
        self.assertEqual(len(self.rows("authors")), 8)

    def test_a_fixed_typo_in_an_author_leaves_no_stray_author(self):
        form = {"title": "The Sellout", "year": 2015, "pages": 289}
        self.jack.post("/books/17/edit", **form, author="Paul Beaty")
        self.jack.post("/books/17/edit", **form, author="Paul Beatty")
        self.assertEqual(len(self.rows("authors")), 8)
        self.assertSays(self.visitor, "/books/17", "Paul Beatty , 2015.")

        form["title"] = "Catch-22"
        answer = self.jack.post("/books/17/edit", **form, author="Joseph Heller")
        self.assertIn("already here", answer.text)
        self.jack.post("/books/9/edit", **form, author="Haruki Murakami")
        self.assertEqual(self.rows("authors", name="Rob Burbea"), [])
        self.assertEqual(len(self.rows("books", author_id=3)), 5)

    def test_a_loan_is_renewed_unless_someone_is_waiting(self):
        kafka, catch_22 = 9, 7  # Sara has both, and two people want Catch-22
        due = [self.rows("loans", id=loan)[0]["due_at"] for loan in (kafka, catch_22)]
        self.lucy.post(f"/loans/{kafka}/renew")
        self.sara.post(f"/loans/{catch_22}/renew")
        self.assertSays(self.sara, "/me", "Someone is waiting for this book.")
        now = [self.rows("loans", id=loan)[0]["due_at"] for loan in (kafka, catch_22)]
        self.assertEqual(now, due)

        self.sara.post(f"/loans/{kafka}/renew")
        self.assertEqual(self.rows("loans", id=kafka)[0]["due_at"], date(2027, 1, 20))

    def test_a_form_from_another_site_changes_nothing(self):
        for origin in ("https://evil.test", "null"):
            answer = self.jack.send_from(origin, "/copies/1/lend", to=MIKE)
            self.assertEqual(answer.status, 403)
        self.assertEqual(self.rows("loans", user_id=MIKE), [])
        self.jack.send_from("http://localhost:8000", "/copies/1/lend", to=MIKE)
        self.assertEqual(len(self.rows("loans", user_id=MIKE)), 1)

    def test_a_site_whose_name_points_at_this_computer_gets_nothing(self):
        there = {"HTTP_HOST": "evil.test:8000", "HTTP_ORIGIN": "http://evil.test:8000"}
        answer = self.jack._send("GET", "/users/2", **there)
        self.assertEqual(answer.status, 421)
        self.assertNotIn("Sara", answer.html)
        self.jack._send("POST", "/users", {"name": "Eve"}, **there)
        self.assertEqual(self.rows("users", name="Eve"), [])

    def test_other_cookies_do_not_hide_who_you_are(self):
        for other in ('theme={"a":1}', "x=\xe9", "x"):
            cookies = f"{other}; user={SARA}"
            answer = self.visitor._send("GET", "/me", HTTP_COOKIE=cookies)
            self.assertEqual(answer.status, 200, other)

    def test_a_slow_form_does_not_hold_up_the_library(self):
        held = []

        def read(_size):
            held.append(self.app.lock.locked())
            return b""

        body = SimpleNamespace(read=read)
        self.jack._send("POST", "/leave", **{"wsgi.input": body})
        self.assertEqual(held, [False])

    def test_two_servers_do_not_open_one_folder(self):
        first = serve.hold(self.db.data_dir)
        self.addCleanup(os.close, first)
        with self.assertRaisesRegex(SystemExit, "already open"):
            serve.hold(self.db.data_dir)

    def test_a_link_cannot_send_you_to_another_site(self):
        for path in ("https://evil.test", "//evil.test", "/\\evil.test", "/a\r\nX: y"):
            self.assertEqual(self.sara.post("/who", user=SARA, next=path).to, "/")
            self.assertEqual(self.sara.post("/books/1/ask", back=path).to, "/")


if __name__ == "__main__":
    unittest.main()
