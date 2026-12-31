# Removing named items from pgstac

**Verified:** 2026-12-31 · **Issues:** #26 · **Produced by:** `register.removal_sql`'s statement, through
`pypgstac _db query_one`, on scratch databases of pgstac 0.9.6 and 0.10.0 (PostgreSQL 17, default
settings), 6,000 items in one collection and the first 20 ids again in another

`stacs remove` sends one `DELETE FROM pgstac.items` over the whole list, which answers how many it
removed and divides by zero on any other number than was named.

| | 0.9.6 | 0.10.0 |
|---|---|---|
| 178 ids, one of them absent | error, nothing removed | error, nothing removed |
| 177 ids | 0.8 s | 0.4 s |
| 3,000 ids | 0.7 s | 0.4 s |
| the other collection's 20 items | untouched | untouched |

**Not `pgstac.delete_item`, one call per id.** It is all or none too, since an absent id raises (`INTO
STRICT`), but it is a DELETE per item. pgstac 0.9.6 refreshes its partition views on every statement
that deletes from `items`, and in one transaction the locks pile up: a review of the first version
measured 1,000 ids at 10.8 s, with a search waiting 7.8 s behind it, and `out of shared memory` from
1,300. 0.10.0 is not affected, at 0.5 s for 3,000. By its SQL, 0.9.12 is the first without those
refreshes. `delete_item` with no collection also removes the id from whichever collection holds it.

- `pypgstac _db query_one` runs the statement on the connection a load uses, which is in autocommit, so
  it is its own transaction. It passes no arguments, so a `%` in an id is not a placeholder.
- The statement is one argument to the host's launcher, and Linux caps an argument at 128 KiB, so stacs
  refuses one over 100,000 characters rather than splitting it, which would lose all or none.

**What counts as still published.** An id is read from its link's file name with only `%20` decoded, and
`remove` reads no body that would show the reading wrong. A second reading per spelling was tried and
review found five spellings it missed. Instead every published link must name an item the API
serves: a link that does not could be a named item spelled another way, and the removal is refused.
What is left is a link whose file name is itself another served id, in a catalogue whose ids are not
its file names, which `register` refuses.
