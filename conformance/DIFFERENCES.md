# Where an engine differs from its reference

Written from `conformance/differences.py`. Any other difference fails.

## `nul-character`

Every engine, against `postgresql`. The reference cannot do what the API allows.

- **The engine:** Stores text holding the NUL character (U+0000).
- **The reference:** Refuses it: a PostgreSQL text value cannot hold NUL.
- **Why:** NUL is a character like any other in a Python str and in a CSV file. PostgreSQL's limit comes from its C strings.

## `equals-null`

`bidbms`, against any reference. bidbms does it another way on purpose.

- **The engine:** Refuses a comparison with NULL written as = or != or inside an in list, and points to is and is not.
- **The reference:** Runs it. The comparison is never true, so no row matches.
- **Why:** A query that can never match is a mistake nearly every time. bidbms says so when the query is written.

## `not-in-nullable-subquery`

`bidbms`, against any reference. bidbms does it another way on purpose.

- **The engine:** Refuses not in with a query whose column can hold NULL, and says to filter the NULLs out of that query.
- **The reference:** Runs it. One NULL in the query's answer, and no row matches.
- **Why:** The rows go missing with no error, on the day the first NULL is stored. Filtering NULLs out is what the person meant.

## `upsert-null-key`

`bidbms`, against any reference. bidbms does it another way on purpose.

- **The engine:** Refuses an upsert with NULL in the key it finds the row by.
- **The reference:** Inserts a row every time, since NULL is never equal to NULL.
- **Why:** The person asked for one row and gets another copy on each call. insert says plainly what that does.

## `percentile-digits`

Every engine, against `postgresql`. The reference cannot do what the API allows.

- **The engine:** Keeps every digit of a percentile of ints or decimals.
- **The reference:** Turns the values into floats first, so past about 15 digits the answer is close and not exact.
- **Why:** PERCENTILE_CONT is defined only for floats and intervals there.

## `float-underflow`

Every engine, against `postgresql`. bidbms does it another way on purpose.

- **The engine:** Answers 0 when a float is multiplied to less than any float.
- **The reference:** Refuses it, as it does a float too large.
- **Why:** 0 is the nearest float there is, and what every language answers.

## `any-total-over-a-window`

Every engine, against `postgresql`. The reference cannot do what the API allows.

- **The engine:** Takes any total over a window, such as a median by author.
- **The reference:** Refuses COUNT(DISTINCT) and PERCENTILE_CONT there.
- **Why:** A median beside each row is a fair question, and in PostgreSQL it takes a second query and a join.

## `update-shifts-a-key`

`bidbms`, against any reference. bidbms does it another way on purpose.

- **The engine:** Checks a key once every row has changed, so adding 1 to every id works.
- **The reference:** Checks each row as it changes, and refuses the first one whose new id is still another row's old one.
- **Why:** No two rows share a key at the end, which is what the SQL standard asks. Whether PostgreSQL refuses depends on the order of its rows.

## `offset-with-no-limit`

`bidbms sql()`, against `sqlite`. The reference cannot do what the API allows.

- **The engine:** Prints OFFSET with no LIMIT, which is standard SQL.
- **The reference:** Refuses it: SQLite takes an OFFSET only after a LIMIT.
- **Why:** OFFSET alone runs on PostgreSQL. Printing a LIMIT too large to reach in front of it would run on both, and bidbms does not.

## `ilike-second-lowercase`

Every engine, against `postgresql`. Found by the suite and not decided yet.

- **The engine:** A few capital letters have two lowercase forms: S has s and ſ, and Σ has σ and ς. ilike treats both forms as the same letter, so congress matches Congreſs.
- **The reference:** ILIKE lowercases both sides, and the lowercase of ſ is ſ, so the two forms stay different letters.
- **Why:** Not decided. bidbms's rule is the one Python's regular expressions use, which joins every form of a letter. PostgreSQL's joins a letter only with its own lowercase.

## `like-backslash-in-printed-sql`

`bidbms sql()`, against `postgresql`. Found by the suite and not decided yet.

- **The engine:** Prints LIKE ? with no ESCAPE clause, though in bidbms a backslash in a pattern is a plain character.
- **The reference:** Reads the backslash as an escape, so the printed SQL matches other rows than bidbms did.
- **Why:** Not decided. PostgreSQL reads a backslash as an escape unless the query says ESCAPE '', and SQLite refuses ESCAPE ''.
