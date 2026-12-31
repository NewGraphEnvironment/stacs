# Removing named items from pgstac

**Verified:** 2026-12-31 · **Issues:** #26 · **Produced by:** pypgstac 0.10.0 against a scratch
pgstac 0.10.0 on PostgreSQL 17, two collections holding the same five ids; the SQL of pgstac 0.9.6 and
0.10.0 read beside it

`pgstac.delete_item(_id, _collection DEFAULT NULL)` deletes one item, the same in 0.9.6 and 0.10.0.

- **An id it does not hold raises** (`query returned no rows`): it deletes with `INTO STRICT`. So
  `SELECT count(pgstac.delete_item(id, '<collection>')) FROM jsonb_array_elements_text('<ids>'::jsonb)
  AS t(id)` removes every id or none. With one absent id among two, both collections were unchanged.
- **Without a collection it removes the id from whichever collection holds it.** `removal_sql` always
  names one. The same ids in the other collection stayed.
- **`count()` of it is the number removed**, although it returns `void`: 3 for three ids.
- `pypgstac _db query_one` runs it on the connection a load uses, which is in autocommit, so the one
  statement is its own transaction. It passes no arguments, so a `%` in an id is not a placeholder.

`stacs remove` was then run whole against that database, with a stand-in for ssh and an API answering
from `pgstac.search`: a list holding a still published id was refused, a dryrun changed nothing, three
ids left (one with a space, `'`, `%` and `"`, one outside ASCII), a second run found nothing to do, and
an orphan it was not given stayed.

The statement is one argument to the host's launcher, and Linux caps an argument at 128 KiB, so stacs
refuses one over 100,000 characters rather than splitting it, which would lose all or none.
