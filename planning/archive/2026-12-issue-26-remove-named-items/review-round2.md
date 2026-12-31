# Review round 2

## Checklist read

- code-check-python.md: in full
- code-check.md: the prose of the H3s under `## Mechanisms` (table rows skipped; the last three H3s, "The probe is broken before the world is" onward, by index line only), and "Percent-encode a URL at construction, not at consumption", "A preview flag is only safe if it previews", "Documentation Staleness", "An assertion that matches an interpolated value cannot see the claim around it", "Process Visibility", "Credentials"; the other headings by index line only
- code-check-shell.md: 13 sections read ("Two bash 3.2 traps under `set -u`", "Quoting", "`cmd dir/*` dies on ARG_MAX at scale", "A value validated with one numeric grammar and consumed with another", "A second `trap … EXIT` replaces the first", "`exit` inside a loop condition", "A failed `cd` lets every later command run in the directory you were already in", the two apostrophe rules, "Over Tailscale SSH to a Mac, `ssh` exits 0", "Put cleanup on the EXIT trap, not RETURN", "`a && b || c` runs `c`", "`pipefail` fails `cmd | head -N | grep -q` on SIGPIPE"); the rest not read
- code-check-r.md: no section read, the diff holds no R

index, diff and changed files read from file

## Findings

- **[severity: bug]** src/stacs/register.py:256-257 (`removal_sql`), :72 (`_REMOVE_SQL_MAX`), README.md:167-168 — on pgstac 0.9.6, which README names as supported, a removal of more than about 1,100 items fails, and a smaller one blocks every search on the API while it runs. `delete_item` is one DELETE per id, and 0.9.6's statement trigger on `items` runs `update_partition_stats` each time, which does `REFRESH MATERIALIZED VIEW` on `partitions` and `partition_steps`. In one transaction those pile up 16 locks an item and hold ACCESS EXCLUSIVE on `partition_steps`, which search reads, until the commit. README's "One run takes a few thousand ids" and the 100,000-character cap only bound the argument length.
  - Measured in a scratch container (PostgreSQL 17.5, default settings, `max_locks_per_transaction` 64, 20,000 items in one partition), the exact statement `removal_sql` builds, rolled back each time. 0.9.6: 200 ids 1.1 s and 3,249 locks; 1,000 ids 10.8 s and 16,049 locks; 1,100 passed; 1,300, 1,500, 2,000 and 3,000 failed with `ERROR: out of shared memory`. A `pgstac.search` started 3 s into the 1,000-id removal waited 7.8 s. pgstac 0.10.0 is not affected: 3,000 ids in 0.5 s, 36 locks.
  - The failure removes nothing, so no data is at risk, and splitting the file gets past it; but the refusal that says to split never fires, and an exhausted lock table is shared with every other session on that server.
  - 0.9.7 to 0.9.10 carry the same number of `REFRESH` statements (counted by grep, not run); 0.9.12 has none.
  - Fix: one set-based DELETE fires the trigger once. `WITH gone AS (DELETE FROM pgstac.items WHERE collection = '<c>' AND id IN (SELECT jsonb_array_elements_text('<ids>'::jsonb)) RETURNING 1) SELECT count(*) / (count(*) = <n>)::int FROM gone` keeps all or none, since a wrong count divides by zero and rolls back (checked on 0.9.6 with one absent id: nothing removed). The DELETE alone took 0.06 s for 3,000 ids on 0.9.6. Otherwise, cap the number of ids and say why.
  - **Rule:** code-check.md "A proxy is not the property"

- **[severity: fragile]** src/stacs/register.py:934-946 (`_linked_ids`) and :961 — round 1 changed this; it holds for the cases it lists and is not complete. The docstring says "Every id a published link could mean", and README.md:162 says `remove` refuses the list "if the published collection still links one of them". A still-linked item is removed with exit 0 when the id is not the raw basename under one of the three readings. `_href_to_id` relies on `register` refusing a body that names another id; `remove` reads no body, so nothing here notices. README's "What it assumes" does state that an id is its file name, with `%20` read as a space, so these catalogues are outside the stated contract, and `register` refuses them; the command that deletes is the one that does not check it.
  - Reproduced with the suite's stubs, the item still linked and served; each gave rc 0 and removed it:

    | id | href |
    |---|---|
    | `a` | `items%2Fa.json` (an encoder that also escapes `/`; decoding happens after the split on `/`) |
    | `a b` | `a+b.json` (space written as `+`) |
    | `a b` | `a%2520b.json` (encoded twice) |
    | `scene-1` | `scene-1_stac.json` |
    | `scene-1` | `scene-1/item.json` |
  - Fix: decode the whole href first and then split, add an `unquote_plus` reading, and count every path segment as a reading, which covers the first, second and last rows. For the rest, either fetch the body of each link whose decoded href contains a named id, or have the docstring and README say the refusal goes by file name.
  - **Rule:** code-check.md "A guard's scope, escape hatches, and remedies"

- **[severity: fragile]** src/stacs/register.py:988 with :919-926 — when the API does not answer the check after the removal, the only error is `could not ask the API which ids it serves: ...`, word for word what the lookup before the write says. The items are already gone. An operator reading stderr sees a refusal made before anything was written; only the `removed  : N item(s)` line on stdout says otherwise. `register` separates the two (`could not read back what was registered`).
  - Reproduced: second lookup failing, rc 1, the item gone, stderr holding only that line.
  - Fix: catch it at the call after `_send` and say the removal was confirmed by the database and only the read-back failed.
  - **Rule:** code-check.md "An assertion that matches an interpolated value cannot see the claim around it"

- **[severity: fragile]** README.md:141-142 — the general `--dryrun` paragraph says a dryrun reaches the host "and for `register` the API too", and "both commands" run `ssh <host> true`. `remove` is a third command with `--dryrun`, and it reaches the API as well, as line 166 says.
  - **Rule:** code-check.md "Documentation Staleness"

## Checked and found sound

- Round 1 fixes: `_serving` refuses an id it did not ask for, before the write and on the read-back; `_read_removal_file` ends an id only at a newline, drops a leading byte order mark and refuses surrounding space; the usage block and the "No setting is a secret" paragraph now cover `remove`.
- What is removed is always a subset of the named ids, in the configured collection: `served` is within `ids`, `delete_item` always gets the collection, and an id absent there raises.
- A file with only `\r` line endings is read as one id, reported as not served and skipped, and exits 0 having removed nothing. That is the documented treatment of an unknown id, so it is not listed above.
- A published collection with no item links at all is refused, so a catalogue cannot withdraw its last item this way. It refuses, and removes nothing.
- pypgstac 0.10.0: `query_one` runs in autocommit, passes no arguments so `%` is literal, and does not re-send the statement (the retry wraps a generator function).
- A truncated payload, a wrong database, a wrong count, a missing success line and an id still served afterwards all exit 1. A failure of the nested `cat` would send an empty statement, not a removal (read, not run).
- 365 tests pass from a copy (test_cli, test_register, test_docs, test_no_deployment_defaults, and the doctests of register and catalogue).
- Private text in the diff (hosts, paths, credentials, private links): none found.
