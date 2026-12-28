# How the engine works today

bidbms is Python and CSV files for now, built with plain loops. This page changes when the engine does, and [api.md](api.md) doesn't. Its examples carry on from the ones there.

## Files

A database is a folder. Each table is a CSV file with a header, a row to a line:

```python
>>> from pathlib import Path
>>> print(Path("library/books.csv").read_text())
id,title,author_id,pages,rating
1,Lonesome Dove,1,843,4.85
2,The Last Picture Show,1,280,4.0
3,Kafka on the Shore,2,467,4.5
4,The Morning Star,3,666,
```

A cell is written as PostgreSQL's `COPY ... CSV` writes it. An empty cell is `NULL`, `""` is empty text, and a cell is quoted only when it has to be.

Three more files describe the tables:

| File | Holds |
|---|---|
| `_structure.csv` | A row for each column, with its type, whether it is nullable, and its default. A table's columns are in the order of their rows |
| `_keys.csv` | A row for each column of each key, with its `position` in the key. A foreign key's row says what it points at |
| `_sequences.csv` | A row for each counter, with the last number it gave. `is_called` is `false` until it gives its first |

```python
>>> print(Path("library/_keys.csv").read_text())
table,constraint,kind,position,column,ref_table,ref_column
authors,1,primary,1,id,,
authors,2,unique,1,name,,
books,1,primary,1,id,,
books,2,foreign,1,author_id,authors,id
loans,1,primary,1,id,,
loans,2,unique,1,book_id,,
loans,2,unique,2,person,,
loans,2,unique,3,lent_at,,
loans,3,foreign,1,book_id,books,id
```

## Writes

| Write | What happens |
|---|---|
| `insert`, `insert_many`, `copy_from_csv` | The table is read once, to check every key. The counters are written, and then the rows are added to the end of the file |
| `upsert` | The table is read once to look for the key, and then it is an `update` or an `insert` |
| `update`, `delete` and their `_all` forms | The rows are copied to a new file as they are changed or left out, and the new file then takes the old one's place in one step |

- **Counters are written first**, so a crash between the two leaves a gap in the numbers and never a repeat.
- **Checking a foreign key reads the other table once.** An insert reads each table it points at, and a delete reads each table that points at it.
- **A failed write is undone.** An insert that hits an error, such as a full disk, is cut back off the file, and an update or delete throws its new file away.
- **A killed program** leaves the old file or the new one after an update or delete. After an insert it can leave part of a row. A power cut can also lose a write that had finished, since nothing waits for the disk.
- **One program writes at a time.** Nothing stops two. An `update` in each can overwrite the other's change, and an `insert` in each can add the same key, since both look for it before either has written.

## Reads

A query becomes a tree of nodes. Each has `open()`, `next()` and `close()`, and `next()` asks the node below for one row at a time. `explain` prints the tree, with the last step first:

```python
>>> soonest = lent.where("books.pages", ">", 400).order_by("loans.lent_at").limit(2)
>>> print(soonest.select("books.title").explain(analyze=True))
Project (columns=books.title)  [rows=2, time=0.11 ms]
-> Limit (count=2)  [rows=2, time=0.11 ms]
  -> Sort (by=loans.lent_at ASC NULLS LAST)  [rows=2, buffered=3, time=0.11 ms]
    -> Filter (books.pages > 400)  [rows=3, removed=0, time=0.11 ms]
      -> Nested Loop Join (loans.book_id = books.id)  [rows=3, time=0.10 ms]
        -> Scan (table=loans, columns=book_id, lent_at)  [rows=3, bytes=111, time=0.03 ms]
        -> Scan (table=books, columns=id, title, pages)  [rows=12, loops=3, bytes=450, time=0.06 ms]
```

| Node | What it does |
|---|---|
| `Scan` | Reads a table's file from the start, and keeps only the columns the query needs |
| `Query` | Gives the rows of a query used as a table. It runs once and keeps its rows in memory |
| `Nested Loop Join` | Reads the second table again for every row of the first. `loops` is how many times |
| `Filter` | Drops the rows that don't match. `removed` is how many |
| `Subquery` | Runs a query inside a condition, once, before the first row is read |
| `HashAggregate`, `Aggregate` | Reads every row, and keeps a running total for each group |
| `WindowAgg` | Reads one group of rows at a time, already sorted, and gives each row back with a new cell. `buffered` is the largest group |
| `Sort` | Reads every row into memory, then sorts. `buffered` is how many |
| `Limit` with `per` | Counts the rows it has returned for each value, and drops the rest |
| `Offset`, `Limit` | Skips rows, and stops asking after enough of them |
| `Project` | Keeps the columns in `select` |

A window function needs its rows sorted by `per` and then by its order, so there is a `Sort` under its `WindowAgg`. Functions with the same `per` and order share one. When the query wants the order the rows are already in, there is no second `Sort`:

```python
>>> so_far = books.select("title", so_far=fn.running_sum("pages", order_by="id"))
>>> print(so_far.order_by("id").explain())
Project (columns=title, so_far)
-> WindowAgg (by=id ASC NULLS LAST; SUM(pages) AS so_far)
  -> Sort (by=id ASC NULLS LAST)
    -> Scan (table=books, columns=id, title, pages)
```

A function such as `fn.year` has no node of its own, and neither has arithmetic. `Filter`, `HashAggregate`, `Sort`, `Limit` and `Project` each work it out from the row they were given, so one that is in both `order_by` and `select` runs twice for a row. The same goes for a name in `select` that another one reads, unless it is a window function, whose answer is in the row.

The nodes run in the order the steps are written, so a query with a `where` before its groups and one after has two `Filter`s. Each node passes on only the cells that a later one reads, which is found by going through the steps from the last to the first. Nothing moves a step to a better place, so a `where` after a join waits for every pair, and one before it leaves fewer rows to join.

## Code

| File in `bidbms/` | Holds |
|---|---|
| `engine.py` | `BIDBMS`, `Query`, which is a list of steps, and every write |
| `steps.py` | A class for each step, holding what was written |
| `resolve.py` | Goes through the steps in order, and finds the column behind each name. What can't be read at its place is refused here |
| `keys.py` | Which columns tell the rows apart at each step, for the orders that must not tie |
| `planner.py` | Builds the tree of nodes from what `resolve.py` found |
| `printer.py` | Writes the same thing as SQL |
| `executor.py` | The nodes |
| `conditions.py` | What `where` tests, and how it prints as SQL |
| `fn.py` | The functions a query can use |
| `functions.py` | `col`, the table of functions that read one row, and what works them out |
| `arithmetic.py` | What `+`, `-`, `*` and `/` do with each pair of types |
| `windows.py` | Which rows a window function reads, the table of those that aren't totals, and the order of rows |
| `aggregates.py` | A class for each one, with `step(value)` and `finalize()` |
| `hints.py` | What to write instead, for each wrong name and call that people try |
| `types.py` | The column types, and reading and writing CSV cells |
