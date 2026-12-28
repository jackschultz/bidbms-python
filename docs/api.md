# The bidbms API

What a program can rely on. It stays the same when the engine under it changes. How the engine does it today, on CSV files, is in [engine.md](engine.md).

The answers are PostgreSQL's. [conformance/](../conformance/README.md) checks that, and [DIFFERENCES.md](../conformance/DIFFERENCES.md) lists each place they differ and why.

The tests run every example here, in order, against an empty folder.

- [Tables](#tables), [columns and types](#columns-and-types), [keys](#keys), [sequences](#sequences)
- [Writing rows](#writing-rows)
- [Reading rows](#reading-rows), [conditions](#conditions), [NULL](#null), [joins](#joins), [groups](#groups), [functions](#functions), [arithmetic](#arithmetic), [window functions](#window-functions), [order and limit](#order-and-limit)
- [A query inside a query](#a-query-inside-a-query)
- [Seeing the SQL and the plan](#seeing-the-sql-and-the-plan)
- [Errors](#errors), [what bidbms leaves out](#what-bidbms-leaves-out)

## Tables

```python
>>> from datetime import date
>>> from decimal import Decimal
>>> from bidbms import BIDBMS, Column, all_of, any_of, col, fn

>>> db = BIDBMS("library")
>>> author_ids = db.create_sequence("author_ids")
>>> db.create_table(
...     "authors",
...     {"id": Column("int", default=author_ids), "name": "text"},
...     primary_key="id",
...     unique=["name"],
... )
>>> db.create_table(
...     "books",
...     {
...         "id": "int",
...         "title": "text",
...         "author_id": "int",
...         "pages": "int",
...         "rating": Column("decimal", nullable=True, default=None),
...     },
...     primary_key="id",
...     foreign_keys={"author_id": ("authors", "id")},
... )
>>> db.create_table(
...     "loans",
...     {
...         "id": "int",
...         "book_id": "int",
...         "person": "text",
...         "lent_at": "date",
...         "returned_at": Column("date", nullable=True, default=None),
...     },
...     primary_key="id",
...     unique=[("book_id", "person", "lent_at")],
...     foreign_keys={"book_id": ("books", "id")},
... )
```

| Call | What it does |
|---|---|
| `BIDBMS(data_dir)` | Opens a database, which is a folder. It reads nothing until a call needs it |
| `db.create_table(name, columns, *, primary_key, unique=None, foreign_keys=None)` | Makes an empty table. `columns` maps each name to a type, or to a `Column` |
| `db.create_sequence(name, *, start=1)` | Makes a counter, and returns it as a `Sequence` |
| `db.sequence(name)` | A counter that already exists |
| `db.table(name)` | A `Query` on a table, which every read and write starts from |

Table and column names are lowercase letters, digits and underscores, starting with a letter, and can't be Python keywords.

## Columns and types

`Column(type, *, nullable=False, default=...)` describes a column. The type's name alone, such as `"text"`, is short for `Column("text")`.

| Type | Python value | Holds |
|---|---|---|
| `int` | `int` | Whole numbers from -2^63 to 2^63 - 1 |
| `text` | `str` | Text of any length. Case matters, and it sorts by code point |
| `bool` | `bool` | `True` or `False` |
| `float` | `float` | A 64-bit float, but not `NaN` or `Infinity` |
| `decimal` | `Decimal` | Exact, to 28 digits. `4.50` stays `4.50`, and equals `4.5` |
| `date` | `date` | A day |
| `instant` | `datetime` | A moment, which needs a time zone. It comes back in UTC |

A value of another type is refused and never converted, so `"5"`, `5.0` and `True` are all refused for an `int`.

A column holds no `None` unless it is `nullable`. A column with no `default` must be given a value on every insert, even when that value is `None`. A default is a value of the column's type, `None`, or a sequence.

## Keys

| Key | Rule |
|---|---|
| `primary_key="id"` | Required, on one column or several. No two rows share it, and it is never `None` |
| `unique=["name", ("book_id", "person", "lent_at")]` | No two rows share these. A key with a `None` in it is never a repeat |
| `foreign_keys={"book_id": ("books", "id")}` | The value is the primary key of a row in the other table, or `None` |

A primary key filled from a sequence never repeats, even when the same book is added twice. So a table with one must also have a `unique` key that says what makes a row different.

A foreign key is one column, and points at the whole primary key of a table that already exists, so not at its own table. While a row points at another, the other can't be deleted and its key can't change. bidbms never deletes or empties the rows that point at it for you.

## Sequences

| Call | What it does |
|---|---|
| `seq.next()` | Moves the counter on, and returns its number |
| `seq.current()` | The last number it gave, and an error if it has given none |
| `seq.set(value)` | Sets the last number, so the next is `value + 1` |

A column that defaults to a sequence takes the next number the column doesn't already hold. A number you give yourself doesn't move the counter. A refused write uses no numbers, but a crash can leave a gap.

## Writing rows

```python
>>> authors, books, loans = db.table("authors"), db.table("books"), db.table("loans")
>>> authors.insert(name="Larry McMurtry")
{'id': 1, 'name': 'Larry McMurtry'}
>>> authors.insert_many([{"name": "Haruki Murakami"}, {"name": "Karl Ove Knausgård"}])
2
>>> books.insert_many(
...     [
...         {"id": 1, "title": "Lonesome Dove", "author_id": 1, "pages": 843,
...          "rating": Decimal("4.85")},
...         {"id": 2, "title": "The Last Picture Show", "author_id": 1, "pages": 279},
...         {"id": 3, "title": "Kafka on the Shore", "author_id": 2, "pages": 467,
...          "rating": Decimal("4.5")},
...         {"id": 4, "title": "The Morning Star", "author_id": 3, "pages": 666},
...     ]
... )
4
>>> loans.insert_many(
...     [
...         {"id": 1, "book_id": 1, "person": "Lucy", "lent_at": date(2026, 8, 5),
...          "returned_at": date(2026, 8, 29)},
...         {"id": 2, "book_id": 3, "person": "Sara", "lent_at": date(2026, 11, 28)},
...         {"id": 3, "book_id": 1, "person": "Mike", "lent_at": date(2026, 12, 2)},
...     ]
... )
3
>>> books.where("id", "=", 2).update(rating=Decimal("3.5"), pages=col("pages") + 1)
1
```

| Call | What it does | Returns |
|---|---|---|
| `q.insert(**values)` | Adds a row | The row, with its defaults filled in |
| `q.insert_many(rows)` | Adds every row, or none | How many |
| `q.copy_from_csv(path)` | Adds the rows of a CSV file, or none. Its header can leave out columns with a default. An empty cell is `NULL`, and `""` is empty text, as in PostgreSQL's `COPY` | How many |
| `q.upsert(key, **values)` | Changes the row with this key, or adds it when there is none | The row |
| `q.update(**values)` | Changes the rows that match | How many |
| `q.update_all(**values)` | Changes every row | How many |
| `q.delete()` | Deletes the rows that match | How many |
| `q.delete_all()` | Deletes every row | How many |

An update can work a value out from the row, with [arithmetic](#arithmetic) or a [function](#functions). It reads the row as it was, so `update(a=col("b"), b=col("a"))` swaps the two. Its type has to be the column's own.

`update` and `delete` need a `where`, and `update_all` and `delete_all` refuse one. Every row is checked before anything is written, so a refused write changes nothing:

```python
>>> loans.insert(id=4, book_id=99, person="Amy", lent_at=date(2026, 12, 3))
Traceback (most recent call last):
    ...
bidbms.types.IntegrityError: Foreign key constraint failed: loans.book_id=99 has no row in books
>>> books.where("id", "=", 1).delete()
Traceback (most recent call last):
    ...
bidbms.types.IntegrityError: Foreign key constraint failed: loans.book_id=1 still points at a row in books
>>> books.delete()
Traceback (most recent call last):
    ...
ValueError: delete() requires at least one .where(...); use .delete_all() to delete every row
```

`upsert` takes the name of the primary key or a `unique` key, or a tuple of names for a key of several columns. Run it twice and there is still one row:

```python
>>> authors.upsert("name", name="Kazuo Ishiguro")
{'id': 4, 'name': 'Kazuo Ishiguro'}
>>> authors.upsert("name", name="Kazuo Ishiguro")
{'id': 4, 'name': 'Kazuo Ishiguro'}
>>> books.upsert("id", id=2, title="The Last Picture Show", author_id=1, pages=280,
...              rating=Decimal("4.0"))["rating"]
Decimal('4.0')
```

It needs every column that `insert` would. A column left out keeps what the row has, or takes its default in a new row. Each column of the key needs a value, since `NULL` never equals another `NULL` and each call would add a row.

## Reading rows

A query is a list of steps. Each one takes effect where it is written, on the rows that the steps before it left:

```python
>>> books.order_by("pages", "desc").limit(3).where("author_id", "=", 1).select("title").all()
[{'title': 'Lonesome Dove'}]
>>> books.where("author_id", "=", 1).order_by("pages", "desc").limit(3).select("title").all()
[{'title': 'Lonesome Dove'}, {'title': 'The Last Picture Show'}]
```

The first takes the three longest books, and one of them is by author 1. The second takes the three longest by author 1, who has two.

A step returns a new `Query` and leaves the old one as it was, so a query can be kept and built on. No file is read, and no table or column is looked up, until a call at the end runs it.

```python
>>> long_books = books.where("pages", ">", 400).order_by("pages", "desc")
>>> long_books.select("title", "pages").all()
[{'title': 'Lonesome Dove', 'pages': 843},
 {'title': 'The Morning Star', 'pages': 666},
 {'title': 'Kafka on the Shore', 'pages': 467}]
>>> long_books.select("title").first()
{'title': 'Lonesome Dove'}
>>> books.where("pages", ">", 400).count()
3
```

| Step | What it does |
|---|---|
| `q.join(table, *, on=(a, b))`, `q.left_join(...)`, `q.full_join(...)` | Adds a table. See [joins](#joins) |
| `q.where(column, op, value)` | Keeps the rows that match. After `aggregate` the rows are groups, and after `select` it can test the names given there, so it is also SQL's `HAVING` and `QUALIFY` |
| `q.group_by(*columns, **name=function)` | One row for each different value of these columns. See [groups](#groups) |
| `q.aggregate(**name=total)` | Adds totals, each under a name |
| `q.order_by(column, direction="asc", *, nulls="last")` | Sorts. Each one added breaks the ties of those before it |
| `q.limit(n)`, `q.offset(n)` | Keeps the first `n` rows, or skips them. See [order and limit](#order-and-limit) |
| `q.select(*columns, **name=function)` | The columns to return, or `"*"` for all of them, table by table in the order they were joined. `title=col("books.title")` gives a column another name, and [one name can read another](#arithmetic) |

| Call that runs it | Returns |
|---|---|
| `q.all()` | Every row, as a list of dicts |
| `q.first()` | The first row, or `None` |
| `q.count()` | How many rows the steps leave |

A `column` here can also be a [function](#functions) of one, such as `fn.year("lent_at")`, or [arithmetic](#arithmetic), such as `col("pages") + 1`. `all` and `first` need a `select`, unless the query ends in groups.

After a `select`, the steps `where`, `order_by`, `limit(per=...)` and a join can still read a column it left out. Another `select`, `group_by` or `aggregate` reads only what the last one gave:

```python
>>> books.select("title").where("pages", ">", 700).all()
[{'title': 'Lonesome Dove'}]
>>> books.select("title").select("pages").all()
Traceback (most recent call last):
    ...
ValueError: select() can't read 'pages': the select() before it left it out
```

## Conditions

| Operator | Matches | Value |
|---|---|---|
| `=`, `!=`, `<`, `<=`, `>`, `>=` | As in SQL | One value of the column's type |
| `in`, `not in` | Any of these, none of these | A list, tuple, set or query |
| `contains`, `icontains` | The text, exactly as typed, anywhere in the column. `icontains` ignores case | Text |
| `like`, `ilike` | A pattern, where `%` is any text and `_` is any one character. `ilike` ignores case | Text |
| `is`, `is not` | `NULL`, or not | `None` |
| `is distinct from`, `is not distinct from` | `!=` and `=`, but `NULL` is a value like any other | A value, or `None` |

`in` an empty list matches nothing, and `not in` one matches every row. `int` and `decimal` compare with each other, and `float` only with `float`. The value can also be a [query](#a-query-inside-a-query), or, for the comparisons and `is distinct from`, another column of the same row, as `col("pages")`, or something worked out from it. A plain string is always text.

`any_of` is how to say `OR`. Each condition in it is a `(column, op, value)` tuple, or another group. `all_of` groups conditions that must match together:

```python
>>> kafka_or_short = any_of(
...     ("title", "icontains", "kafka"),
...     all_of(("pages", "<", 300), ("rating", ">=", 4)),
... )
>>> books.where(kafka_or_short).order_by("id").select("title", "pages", "rating").all()
[{'title': 'The Last Picture Show', 'pages': 280, 'rating': Decimal('4.0')},
 {'title': 'Kafka on the Shore', 'pages': 467, 'rating': Decimal('4.5')}]
```

## NULL

`NULL` is `None` in Python, and means there is no value. As in SQL, comparing with it gives no answer, so the row is dropped, even by `!=`:

```python
>>> books.where("rating", "!=", Decimal("4.5")).count()
2
>>> books.where("rating", "is distinct from", Decimal("4.5")).count()
3
>>> books.where("rating", "is", None).select("title").all()
[{'title': 'The Morning Star'}]
```

There are four books, and *The Morning Star* has no rating, so `!=` leaves it out. `= None` would match nothing in SQL, and is refused here. `NULL` sorts last in both directions unless `nulls="first"`.

## Joins

```python
>>> lent = loans.join("books", on=("loans.book_id", "books.id"))
>>> lent.order_by("loans.id").select("books.title", "loans.person").all()
[{'title': 'Lonesome Dove', 'person': 'Lucy'},
 {'title': 'Kafka on the Shore', 'person': 'Sara'},
 {'title': 'Lonesome Dove', 'person': 'Mike'}]
>>> books.left_join("loans", on=("loans.book_id", "books.id")).order_by(
...     "books.id"
... ).order_by("loans.id").select("books.title", "loans.person").all()
[{'title': 'Lonesome Dove', 'person': 'Lucy'},
 {'title': 'Lonesome Dove', 'person': 'Mike'},
 {'title': 'The Last Picture Show', 'person': None},
 {'title': 'Kafka on the Shore', 'person': 'Sara'},
 {'title': 'The Morning Star', 'person': None}]
```

| Join | Returns |
|---|---|
| `join` | Each pair of rows whose two columns are equal |
| `left_join` | Those, and each row so far that matched nothing, with `None` for the new table |
| `full_join` | Those, and each row of the new table that matched nothing |

In a join a query names each column as `table.column`, and the rows it returns have the column's name alone. After a `select` or a `group_by`, the next steps can use either. Two columns with one name need another for one of them:

```python
>>> lent.select("loans.id", "books.id").all()
Traceback (most recent call last):
    ...
ValueError: select() has two columns named 'id', loans.id and books.id. Give one another name, as in books_id=col("books.id")
>>> lent.select("loans.id", book=col("books.id")).order_by("id").first()
{'id': 1, 'book': 1}
```

`on` is one column of the new table and one of a table already there, in either order, and of the same type. `NULL` equals nothing, so it never joins.

A `where` before a join filters the rows that go into it, and one after it filters the pairs. To keep every book and join only the loans still out, filter the loans first, as [a query used as a table](#a-query-inside-a-query).

There is no `right_join`: start from the other table and use `left_join`. A table joins itself as a named query.

## Groups

```python
>>> books.group_by("author_id").aggregate(
...     books=fn.count(), pages=fn.sum("pages"), rating=fn.avg("rating")
... ).where("pages", ">", 500).order_by("pages", "desc").all()
[{'author_id': 1, 'books': 2, 'pages': Decimal('1123'), 'rating': Decimal('4.4250000000000000')},
 {'author_id': 3, 'books': 1, 'pages': Decimal('666'), 'rating': None}]
```

| Function | Gives | On no values |
|---|---|---|
| `fn.count()` | How many rows | 0 |
| `fn.count(column)` | How many that aren't `NULL` | 0 |
| `fn.count_distinct(column)` | How many different values | 0 |
| `fn.sum(column)`, `fn.avg(column)` | A `decimal` for `int` and `decimal`, and a `float` for `float` | `None` |
| `fn.min(column)`, `fn.max(column)` | The column's type. Any type but `bool` | `None` |
| `fn.median(column)` | The middle value, or halfway between the middle two. A `decimal` or a `float`, as `sum` gives | `None` |
| `fn.percentile(column, fraction)` | The value this far along from the smallest at 0 to the largest at 1, as in PostgreSQL's `percentile_cont` | `None` |

`aggregate` takes each total by name, as SQL does with `AS`. All but `fn.count()` skip `NULL`. A `decimal` sum keeps every digit, a `float` sum too large for a float is an error, and an `avg` rounds as PostgreSQL does. The steps after it can name only the grouped columns and the totals, since any other column can hold many values in one group.

With no `group_by`, all the rows are one group, so an empty table still gives one row of totals. `group_by` with no `aggregate` gives each different value once, and all the `NULL`s are one group. The two are one step, so a `where` between them filters the rows.

Groups are rows, and can be totalled or grouped again. This is how many authors have each number of books:

```python
>>> per_author = books.group_by("author_id").aggregate(books=fn.count())
>>> per_author.group_by("books").aggregate(authors=fn.count()).order_by("books").all()
[{'books': 1, 'authors': 2}, {'books': 2, 'authors': 1}]
```

## Functions

These read one row, where a total reads many. They go anywhere a column does, except a join's `on`:

```python
>>> loans.where(fn.month("lent_at"), "=", 12).select("person", year=fn.year("lent_at")).all()
[{'person': 'Mike', 'year': 2026}]
>>> loans.group_by(month=fn.date_trunc("lent_at", "month")).aggregate(
...     loans=fn.count()
... ).order_by("month").all()
[{'month': datetime.date(2026, 8, 1), 'loans': 1},
 {'month': datetime.date(2026, 11, 1), 'loans': 1},
 {'month': datetime.date(2026, 12, 1), 'loans': 1}]
```

| Function | Gives |
|---|---|
| `fn.year(column)`, `fn.month(column)` | The year or the month of a `date`, as an `int`. August is 8 in every year |
| `fn.date_trunc(column, unit)` | The first day of the `"year"`, `"quarter"`, `"month"` or `"week"` that a `date` is in, so August of one year stays apart from August of the next. A week starts on Monday |

- **In `select` and `group_by`** a function needs a name, as `year=` above, and comes after the columns. The steps after can use the name, and it comes before a column with the same name.
- **In a condition** it can be on either side: `where("books.year", "=", fn.year("reads.finished_at"))`.
- **Inside another function** it takes the place of the column, as in `fn.count_distinct(fn.year("lent_at"))`. A total can't go inside one. Name it in `aggregate`, and then use the name, as in `where(fn.year("last"), "=", 2026)`.
- **The answer to `NULL` is `NULL`.** An `instant` is refused, since its date depends on the time zone.

## Arithmetic

`col` names a column where a plain string would be text, and takes `+`, `-`, `*` and `/`. What they give goes anywhere a function does:

```python
>>> books.order_by("id").select("title", more=col("pages") + 1, half=col("pages") / 2).first()
{'title': 'Lonesome Dove', 'more': 844, 'half': Decimal('421.5000000000000000')}
>>> loans.where("returned_at", "is not", None).select(
...     "person", days=col("returned_at") - col("lent_at")
... ).order_by("days").all()
[{'person': 'Lucy', 'days': 24}]
```

| Types | Signs | Gives |
|---|---|---|
| `int` and `int` | `+` `-` `*` | `int` |
| `int` and `int` | `/` | `decimal`, so 843 / 2 is 421.5. In PostgreSQL it is 421 |
| `decimal` with a `decimal` or an `int` | `+` `-` `*` `/` | `decimal`. Every digit is kept, but for `/`, which rounds as PostgreSQL does |
| `float` and `float` | `+` `-` `*` `/` | `float` |
| `date` and `int` | `+` `-` | The `date` that many days later or earlier |
| `date` and `date` | `-` | How many days are between them, as an `int` |

Any other pair is refused, and so are a division by zero and an answer too large for its type. With `NULL` on either side the answer is `NULL`. Two totals of a group need a name each first, and `select` can then use `col("pages") / col("books")`.

**One name in `select` can read another,** in any order. SQL needs the first one written out again:

```python
>>> loans.where("returned_at", "is not", None).select(
...     "person", days=col("returned_at") - col("lent_at"), late_by=col("days") - 14
... ).all()
[{'person': 'Lucy', 'days': 24, 'late_by': 10}]
```

When a column has that name too, the rest of `select` reads the column. So `select(pages=col("pages") + 1, double=col("pages") * 2)` doubles the pages in the table.

## Window functions

These answer for each row from the rows around it, and every row still comes back. What is in the call says which rows, where SQL says it with `OVER`:

```python
>>> books.select(
...     "title", "pages", average=fn.avg("pages", per="author_id"), so_far=fn.running_sum("pages", order_by="id")
... ).order_by("id").all()
[{'title': 'Lonesome Dove', 'pages': 843, 'average': Decimal('561.5000000000000000'), 'so_far': Decimal('843')},
 {'title': 'The Last Picture Show', 'pages': 280, 'average': Decimal('561.5000000000000000'), 'so_far': Decimal('1123')},
 {'title': 'Kafka on the Shore', 'pages': 467, 'average': Decimal('467.0000000000000000'), 'so_far': Decimal('1590')},
 {'title': 'The Morning Star', 'pages': 666, 'average': Decimal('666.0000000000000000'), 'so_far': Decimal('2256')}]
>>> loans.select(
...     "person", days=col("lent_at") - fn.previous("lent_at", order_by=["lent_at", "id"])
... ).order_by("id").all()
[{'person': 'Lucy', 'days': None}, {'person': 'Sara', 'days': 115}, {'person': 'Mike', 'days': 4}]
```

| Function | Gives | In SQL |
|---|---|---|
| Any [total](#groups) with `per`, such as `fn.avg("pages", per="author_id")` | The total of the rows with the same author | `OVER (PARTITION BY ...)` |
| Any total with `of_all=True` | The total of every row | `OVER ()` |
| `fn.running_sum(column, *, order_by, per=None)`, and the same for the other totals: `fn.running_count(...)`, `fn.running_count_distinct(...)`, `fn.running_avg(...)`, `fn.running_min(...)`, `fn.running_max(...)`, `fn.running_median(...)` and `fn.running_percentile(...)` | The total up to and including this row | `OVER (ORDER BY ...)` |
| `fn.rank(*, order_by, per=None)` | The row's place, as in a race. Two rows tied in 4th are both 4, and the next one is 6 | `RANK()` |
| `fn.previous(column, rows=1, *, order_by, per=None)`, `fn.next(...)` | The column in the row before or after, or this many rows away. `None` if there is no such row | `LAG`, `LEAD` |

- **`per`** takes a column or a list of them, and keeps to the rows with the same values there. It is SQL's `PARTITION BY`. Leave it out of a running total, `rank`, `previous` or `next`, and they read every row.
- **`order_by`** takes a column, a pair such as `("pages", "desc")` or `("pages", "desc", "first")`, or a list of these.
- **A total with neither `per` nor `of_all`** is for `aggregate`, and is refused anywhere else. After a group, `where(fn.count(), ">", 3)` could mean the rows of each group, as in SQL, or how many groups there are.
- **An order that can tie is refused,** except by `rank`, since which row comes first would be chance. End it with the key. `rank` lets ties share a place, and with the key at the end it numbers the rows 1, 2, 3.
- **One can't read the answer of another** in the same `select`. A second `select` can, as in the rank by an average below.

They go in `select`, `order_by` and `where`, and read the rows that are there at that step:

```python
>>> longest_first = fn.rank(per="author_id", order_by=("pages", "desc"))
>>> books.select("title", place=longest_first).where("place", "=", 1).order_by("title").all()
[{'title': 'Kafka on the Shore', 'place': 1}, {'title': 'Lonesome Dove', 'place': 1},
 {'title': 'The Morning Star', 'place': 1}]
>>> books.where("pages", ">", fn.avg("pages", per="author_id")).select("title").all()
[{'title': 'Lonesome Dove'}]
>>> averages = books.select("title", average=fn.avg("pages", per="author_id"))
>>> averages.select("title", place=fn.rank(order_by=("average", "desc"))).where("place", "=", 1).all()
[{'title': 'The Morning Star', 'place': 1}]
```

So a `where` changes what they answer when it comes first, and only chooses which rows come back when it comes after:

```python
>>> part = col("pages") / fn.sum("pages", of_all=True)
>>> books.where("pages", ">", 700).select("title", part=part).all()
[{'title': 'Lonesome Dove', 'part': Decimal('1.00000000000000000000')}]
>>> books.select("title", "pages", part=part).where("pages", ">", 700).all()
[{'title': 'Lonesome Dove', 'pages': 843, 'part': Decimal('0.37367021276595744681')}]
```

The first has one book left to add up, and the second adds up all four.

## Order and limit

Rows have no order unless a query asks for one. The order you happen to see today can change with the next version, so `first`, `limit` and `offset` are refused without `order_by`:

```python
>>> books.limit(2).select("title").all()
Traceback (most recent call last):
    ...
ValueError: limit() on books with no order_by() before it: which rows come back would be chance. Add .order_by("id")
>>> books.order_by("pages", "desc").limit(2).select("title").all()
[{'title': 'Lonesome Dove'}, {'title': 'The Morning Star'}]
```

A query that can match only one row needs no order: totals with no `group_by`, or `=` on a whole primary or `unique` key.

```python
>>> books.where("id", "=", 3).select("title").first()
{'title': 'Kafka on the Shore'}
```

In a join that means one row from every table. An order that leaves ties is allowed, and which tied row comes first is then chance, so end with the key when it matters.

`limit` and `offset` side by side are one page, which skips its rows first whichever is written first. An `order_by` after them sorts the rows of that page, and an `order_by` just before `group_by` or `aggregate` is refused, since groups come in no order.

`per` makes it a limit for each value of a column, or of a tuple of columns. This is the last loan of each book:

```python
>>> loans.order_by("lent_at", "desc").limit(1, per="book_id").select("book_id", "person").all()
[{'book_id': 1, 'person': 'Mike'}, {'book_id': 3, 'person': 'Sara'}]
```

SQL has no short way to write that, so `q.sql()` prints it with `ROW_NUMBER()` in a subquery.

## A query inside a query

**As a value or a list.** Pass a query that selects one column, without running it. `in` and `not in` take all its rows, and any other operator takes one value. More than one row is then an error, and no row is `NULL`:

```python
>>> out_now = loans.where("returned_at", "is", None).select("book_id")
>>> books.where("id", "not in", out_now).order_by("id").select("title").all()
[{'title': 'The Last Picture Show'}, {'title': 'The Morning Star'}]
>>> average = books.aggregate(pages=fn.avg("pages"))
>>> books.where("pages", ">", average).order_by("id").select("title", "pages").all()
[{'title': 'Lonesome Dove', 'pages': 843},
 {'title': 'The Morning Star', 'pages': 666}]
```

It works in any condition, those of an `update` or a `delete` too. The query inside runs once, before the one around it, so it can't use the outer query's columns. `not in` refuses a query whose column can be `NULL`, since one `NULL` in the list would match no rows at all.

**As a table.** `q.as_table(name)` names a query, and it then goes where a table's name does. Its columns are the ones it returns:

```python
>>> per_author = (
...     books.group_by("author_id").aggregate(average=fn.avg("pages")).as_table("per_author")
... )
>>> books.join(per_author, on=("books.author_id", "per_author.author_id")).where(
...     "books.pages", ">", col("per_author.average")
... ).select("books.title").all()
[{'title': 'Lonesome Dove'}]
>>> open_loans = loans.where("returned_at", "is", None).select("*").as_table("open_loans")
>>> books.left_join(open_loans, on=("open_loans.book_id", "books.id")).order_by(
...     "books.id"
... ).select("books.title", "open_loans.person").all()
[{'title': 'Lonesome Dove', 'person': 'Mike'},
 {'title': 'The Last Picture Show', 'person': None},
 {'title': 'Kafka on the Shore', 'person': 'Sara'},
 {'title': 'The Morning Star', 'person': None}]
```

A query can be read this way and never written to.

## Seeing the SQL and the plan

| Call | Returns |
|---|---|
| `q.sql(*, count=False)` | The query as SQL text and its values, to read. Nothing runs it, but the tables have to exist. Names are written as they are, so a column called `order` gives SQL that other databases refuse |
| `q.explain(*, analyze=False, count=False)` | The steps the engine takes, the last one first. `analyze=True` runs it, and adds the rows and time of each |

`count=True` is for the query `count()` runs. SQL runs the clauses of a `SELECT` in one order, so a step written later than its place there reads a subquery:

```python
>>> long_books.limit(2).select("title").sql()
('SELECT title FROM books WHERE pages > ? ORDER BY pages DESC NULLS LAST LIMIT 2', [400])
>>> print(books.order_by("pages", "desc").limit(3).where("author_id", "=", 1).select("title").sql()[0])
SELECT title FROM (SELECT title, author_id, pages FROM books ORDER BY pages DESC NULLS LAST LIMIT 3) AS answered WHERE author_id = ? ORDER BY pages DESC NULLS LAST
```

The text of a plan belongs to the engine, so it changes when the engine does.

## Errors

| Error | When |
|---|---|
| `IntegrityError` | A row breaks `NOT NULL`, a primary key, a `unique` key or a foreign key. It is a kind of `ValueError` |
| `ValueError` | A table or column that doesn't exist, or a query or value that is refused |
| `TypeError` | A value of the wrong type, or a call given the wrong kind of thing |
| `FileNotFoundError` | The folder holds no database yet |

A message says what was refused and, where there is one, the call to write instead:

```python
>>> loans.distinct("person")
Traceback (most recent call last):
    ...
AttributeError: Query has no distinct(). Write .group_by("person").all(), which has one row for each person
>>> books.where(col("pages") > 600)
Traceback (most recent call last):
    ...
TypeError: A condition is a column, an operator and a value. Write .where('pages', '>', 600)
```

bidbms refuses what SQL allows and people rarely mean:

| Refused | Instead |
|---|---|
| A table with no primary key | Name one |
| `update` or `delete` with no `where` | `update_all`, `delete_all` |
| `= None`, `!= None`, or `None` in a list | `is`, `is not`, `is distinct from` |
| Two columns of a join with one name | Another name for one, as in `book=col("books.id")` |
| `first`, `limit` or `offset` with no order | `order_by` |
| A running total, `previous` or `next` in an order that can tie | The key at the end of `order_by` |
| `order_by` just before `group_by` or `aggregate` | `order_by` after `aggregate` |
| `where` on a column left out by a `select` with a window function | The same `where` before that `select`, or the column in it |
| `not in` a query that can hold `NULL` | `.where(column, "is not", None)` in that query |
| A value of nearly the right type | The type itself |

## What bidbms leaves out

| Not here | Use |
|---|---|
| `SELECT DISTINCT` | `group_by`, or `fn.count_distinct` |
| `HAVING`, `QUALIFY` | `where`, after `aggregate` or `select` |
| Most of SQL's functions, such as `LOWER` and `ROUND` | Python, on the rows that come back |
| `ROW_NUMBER` | `fn.rank`, with the key at the end of `order_by` |
| `DENSE_RANK` | `fn.running_count_distinct("pages", order_by=["pages", "id"])` |
| `RIGHT JOIN` | `left_join` from the other table |
| `EXISTS`, and a subquery that uses the outer row | `in` or `not in` a query, or a join to one |
| Joins on more than one pair of columns, or on anything but `=` | For a `join`, put the rest in `where` with `col`. Nothing yet for a `left_join` |
| Changing or dropping a table | Nothing yet |
| A window of some of the rows, such as the last 7 | Nothing yet |
| `SELECT 1 + 1`, with no table | Python |
| Two writes that both happen or neither does | Nothing yet |
| More than one program writing at a time | Nothing yet |

The database's own tables, `_structure`, `_keys` and `_sequences`, can be read with `db.table(...)` like any other, and never written to directly.
