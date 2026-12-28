# bidbms-python

A database written in Python, to learn how databases work. It's built one video at a time in the databases series on [bigishdata.com](https://bigishdata.com), and every video's code is here as it was in that video.

It needs Python 3.13 or newer, and nothing else. It's for reading and changing, not for storing real data.

## The videos

A tag is the code as a video leaves it, and has the video's number. `git checkout 07-query-execution-pipeline` goes to one, and `git switch main` comes back. To see what a video changed, compare it with the one before: `git diff 06-boring-ids-and-sequences 07-query-execution-pipeline`.

| # | Video | Tag | What it adds |
|---|---|---|---|
| 1 | [Is a CSV file a database?](https://www.youtube.com/watch?v=aVkDcTHqw9k) | `01-what-is-a-database` | Tables as CSV files, a `_structure.csv` that says what each column holds, inserts that check it, and reads that go through every row |
| 2 | [Updates, deletes, and why databases don't use CSVs](https://www.youtube.com/watch?v=9sCSidH9TrI) | `02-updates-and-deletes` | `update` and `delete`, which write the whole file again and swap it in, and a benchmark on a million rows |
| 3 | [How apps talk to databases (drivers, query builders, ORMs & SQL)](https://www.youtube.com/watch?v=gNsodtuk1hg) | No new code | The ways an app can ask for rows, and why ours is a query builder |
| 4 | [Building a Query Builder in Python (Query Objects, Lazy Validation & .sql())](https://www.youtube.com/watch?v=BNIsLAXtxZM) | `04-query-builders` | `Query`, which every read and write starts from. Nothing runs until a call at the end, and `.sql()` prints it as SQL |
| 5 | [Uniqueness and Primary Keys -- How Databases Tell Rows Apart](https://www.youtube.com/watch?v=rNRBXfsFEKg) | `05-what-is-a-primary-key` | A primary key in every table, `unique` keys, and an `IntegrityError` for a row that repeats one |
| 6 | [Why Every Database Table Starts With id = 1, 2, 3 (Sequences Explained)](https://www.youtube.com/watch?v=DORlyRXJVN4) | `06-boring-ids-and-sequences` | `Sequence`, a counter that fills in a column by default |
| 7 | [How a Database Executes a Query](https://www.youtube.com/watch?v=BB13SBSUTt4) | `07-query-execution-pipeline` | A query runs as a tree of nodes that pull 1 row at a time: `Scan`, `Filter`, `Sort`, `Limit` and `Project`. `explain()` shows the tree |
| 8 | [Why Database Data Types Are So Messy](https://www.youtube.com/watch?v=WHWrpGGfU1Q) | `08-data-types` | 7 types, each with what it takes, how it's written to CSV and how it sorts |
| 9 | [How NULL Works in a Database](https://www.youtube.com/watch?v=nm5THnsSIcE) | `09-null-values` | `NULL`, in columns that allow it, in comparisons, in sorting and in CSV files |
| 10 | [What Is a Foreign Key?](https://www.youtube.com/watch?v=jgXEuW6DgpI) | `10-foreign-keys` | A column that has to point at a row of another table, checked from both sides |
| 11 | [How a Database Joins Two Tables](https://www.youtube.com/watch?v=7TuQA2O3kS4) | `11-joins` | `join`, `left_join` and `full_join`, run by a `NestedLoopJoin` node |
| 12 | [How GROUP BY Works Inside a Database](https://www.youtube.com/watch?v=Lw3MNZHe56w) | `12-group-by` | `group_by` and `aggregate`, run by a `HashAggregate` node with an entry for each group, and `having` |
| 13 | [How AND and OR Work Together in SQL](https://www.youtube.com/watch?v=5p3b5KBYrbo) | `13-sql-and-or` | `any_of` and `all_of`, and conditions kept as a tree |
| 14 | [What Are SQL Subqueries, and Do You Need Them?](https://www.youtube.com/watch?v=7mRhJOW6j6I) | `14-subqueries` | A query as a value, as a list, or in place of a table |
| 15 | [SQL Functions, and Where a Database Runs Them](https://www.youtube.com/watch?v=GJQQonfc1UQ) | `15-sql-functions` | Functions and arithmetic wherever a column goes, such as `fn.year("finished_at")` |

The first 11 are also tagged without a number, such as `joins`, since their videos link there.

## Quick start

`library-app/` is a lending library that runs entirely on bidbms, as one process and a folder of CSV files:

```sh
git clone https://github.com/jackschultz/bidbms-python.git
cd bidbms-python/library-app
PYTHONPATH=.. python3 create.py
PYTHONPATH=.. python3 serve.py
```

Then open http://127.0.0.1:8000 and pick who you are. `PYTHONPATH=..` lets Python import `bidbms` from the parent folder without installing a package. The bottom of every page lists the queries it ran, with the rows and the time of each.

| Page | Who sees it | What it does |
|---|---|---|
| `/` | Everyone | Every book, searched by title or author, sorted, 20 at a time |
| `/books/<id>` | Everyone | Its copies and who has them, who is waiting, reviews and reads. Someone who picked a name can ask to borrow it, keep their place in it, and review it |
| `/authors`, `/authors/<id>` | Everyone | Authors with their books, pages and average rating |
| `/numbers` | Everyone | Totals, the most borrowed books, pages read, and books long for their author |
| `/me` | Each user, their own | Loans and when they are due, renewing one, what they asked for, and their reading |
| `/desk` | Librarians | Who is waiting and what is out, the soonest due first, to lend and take back |
| `/users`, `/users/<id>` | Librarians | Everyone and what they borrowed, and adding a person |
| `/books/new`, `/books/<id>/edit` | Librarians | Adding a book with its first copy, and changing one |

### Its tables

`library-app/library/tables.py` makes eight tables. `create.py` fills them from the CSV files in `library-app/`, into `data/` beside it, and raises `ValueError` if they are already there. Delete `data/` to start again, and also when moving to this version from an earlier video's code.

| Table | Holds | Points at |
|---|---|---|
| `authors` | A name, once each | |
| `books` | Title, year and pages | `authors` |
| `copies` | One row for each physical copy | `books` |
| `users` | Everyone who uses the library, and whether they are a librarian | |
| `loans` | A copy lent to a person, with `due_at`, and `returned_at` once it is back | `copies`, `users` |
| `requests` | Who is waiting for a book. A row goes when they get it | `users`, `books` |
| `reads` | A person's attempt at a book, and the page they reached | `users`, `books` |
| `reviews` | A person's rating, words, or both | `users`, `books` |

One database is one library, so no table names its owner. There are no passwords, since the app answers only the computer it runs on, where anyone can open the CSV files. Don't put it on a network.

### Its code

| File in `library-app/library/` | Holds |
|---|---|
| `queries.py` | Every read, as a function that returns a `Query` |
| `changes.py` | Every write, and the library's rules |
| `pages.py`, `forms.py` | What each address shows, and what each form changes |
| `layout.py`, `html.py`, `style.css` | The frame around a page, and HTML that escapes text |
| `web.py`, `app.py` | Requests, routes, and the WSGI app |

A write in bidbms reads a table and then writes it, so the app answers one request at a time. `serve.py` won't open a folder that another `serve.py` has open, but a script that writes, such as `update.py`, is not held back, so stop the server first. bidbms has no rule for "one open loan for each copy" and can't make two writes one, so `changes.py` checks the first and orders the second.

### Its scripts

Run each from `library-app/` with `PYTHONPATH=..`, as above.

| Script | What it does |
|---|---|
| `query.py` | Runs twelve queries: finished reads per author (`WHERE` before the groups, `HAVING` after), distinct books against copies per author across a fan-out join (`count_distinct` against `count`), pages per author, the reading log by status (`count`, `sum`, `avg`, `min`, `max`), loans per person over a `LEFT JOIN` (`COUNT(loans.id)` against `COUNT(*)`), a whole-table aggregate over `reviews` that skips `NULL` ratings, reads per book including unread ones, a search for a word in either the title or the author's name (`any_of`), two subqueries, for the copies on the shelf and the books longer than average, and two queries used as tables, for the books longer than their own author's average and the average number of loans per person. It then prints the first query's `explain(analyze=True)` plan |
| `update.py` | Marks loan `#9` returned, finishes read `#4` (*The Morning Star*), adds a review rated `4.85`, lends copy `#1` to Mike (`user_id=4`), and shows two foreign key refusals: a loan for a missing `copy_id=99`, and deleting Sara (`id=2`) while loans still point at her. Run `query.py` again to see the changes |
| `time_pages.py [n]` | Times every page on a library `n` times the sample's size (10 unless given), in a temporary folder |

## Using bidbms

```python
>>> from bidbms import BIDBMS

>>> db = BIDBMS("data")
>>> db.create_table(
...     "books", {"id": "int", "title": "text", "pages": "int"}, primary_key="id"
... )
>>> books = db.table("books")
>>> books.insert_many(
...     [
...         {"id": 1, "title": "Lonesome Dove", "pages": 843},
...         {"id": 2, "title": "Kafka on the Shore", "pages": 467},
...     ]
... )
2
>>> books.where("pages", ">", 500).order_by("title").select("title").all()
[{'title': 'Lonesome Dove'}]
```

[docs/api.md](docs/api.md) is the whole API: tables, keys, writes, joins, groups, queries inside queries, and what is refused. [docs/engine.md](docs/engine.md) is how it works now, on CSV files.

## Tests

Run the unit test suite from the repository root (all tests run in temporary folders):

```sh
python3 -m unittest discover -s tests
```

`python3 -m conformance` runs the same cases on bidbms, SQLite and PostgreSQL, and reports where bidbms answers differently, with PostgreSQL as the reference. A case is data written against the API, so it can exist before bidbms can run it. [conformance/README.md](conformance/README.md) says what "the same answer" means, and [conformance/DIFFERENCES.md](conformance/DIFFERENCES.md) lists each difference the suite has found and why it is there.

## Benchmarks

`python3 -m bench` times bidbms against SQLite, and PostgreSQL when it's running, from 1,000 to 1,000,000 rows, and checks every answer. [bench/README.md](bench/README.md) says what is measured and how it's kept fair.

## Contributing and license

Pull requests are not accepted for this repository.

[MIT](LICENSE), for every tag here, the older ones too.
