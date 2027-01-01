# Review round 3 (enumeration)

## Checklist read

- code-check-python.md: in full
- code-check.md: the prose of all 14 H3s under `## Mechanisms` (table rows and evidence blocks skipped), and "Percent-encode a URL at construction, not at consumption", "A preview flag is only safe if it previews", "Documentation Staleness", "An assertion that matches an interpolated value cannot see the claim around it", "Process Visibility", "Credentials"; the other 19 headings by index line only
- code-check-shell.md: 15 of 79 sections read ("Two bash 3.2 traps under `set -u`", "Quoting", "`cmd dir/*` dies on ARG_MAX at scale", "A value validated with one numeric grammar and consumed with another", "A verification command can be shadowed by a shell function or alias", "A second `trap … EXIT` replaces the first", "`exit` inside a loop condition", "A failed `cd` lets every later command run in the directory you were already in", the two apostrophe rules, "Over Tailscale SSH to a Mac, `ssh` exits 0", "Put cleanup on the EXIT trap, not RETURN", "`a && b || c` runs `c`", "`pipefail` fails `cmd | head -N | grep -q` on SIGPIPE", "An `ssh` inside a remote command whose script arrives on stdin reads that script"); the rest not read
- code-check-r.md: no section read, the diff holds no R

index, diff and changed files read from file

## The mechanism

`register` can take an id from a loose reading (a trimmed line, a link's file name, an API answer), because a later step reads the item's body and refuses one that disagrees, and because an upsert of the wrong thing is repeatable. `remove` reuses those readings with no body behind them, and its write is not repeatable. So each earlier finding was one of two shapes: a reading nothing corroborates, or a sentence (message or doc) that was written for an upsert and is not true of a delete. The two lists below walk both shapes to the end.

## Findings

- **[severity: fragile]** src/stacs/register.py:952-961 (`unread = sorted(published - registered)`), CLAUDE.md:30-31, README.md:162-164, research/pgstac_removal.md:29-32 — this guard was changed in rounds 1 and 2; one case is still open. A still-published item is removed, exit 0, when the id its link reads as is itself served. The guard asks whether the id read from the link is served, and an orphan with that id answers yes.
  - Reproduced with the suite's stubs: published links are `keep.json` and `scene-1_stac.json`, whose body is `scene-1`; the API serves `keep`, `scene-1` and an older `scene-1_stac`. Naming `scene-1` gave rc 0, "DONE: 1 item(s) removed", with the item still linked.
  - It is narrow. It needs a catalogue outside README's "What it assumes" (an id is its file name), which `register` refuses, and a leftover row under the file name, and someone naming the published id. Inside the stated assumption the guard is complete. What is wrong is that the three texts state the refusal with no condition, and the research note gives the served check as the thing that closes the gap.
  - Fix: no code is needed if the limit is written once, in research/pgstac_removal.md and beside the README sentence: the refusal goes by file name, and a link whose file name is another served id is not seen. To close it in code, the linked bodies have to be read, as `register` does.
  - **Rule:** code-check.md "A proxy is not the property"

- **[severity: fragile]** src/stacs/register.py:506-509 (`_send`) — when ssh exits 0 without the success line, a removal says "treat it as failed", though the items may be gone. The branch just above (non-zero exit) was given the sentence that a failure after the commit leaves the items removed; this one was not. "Failed" was safe advice for an upsert. For a delete it reads as "still there".
  - Reproduced: the script ran and committed, its output was lost and ssh returned 0. rc 1, the item gone, stderr only `removal of 1 item(s) on ... exited 0 without confirming it removed from stacdb; treat it as failed`. With the same loss and exit 255 the message was right.
  - Fix: for a removal, end with the sentence the other branch has: the items may be gone, re-running is safe.
  - The other exits after the DELETE that do not say so are 25 and 27 in list 2. Exit 27 is a one-line fix in the same place: `_registered_ids` (line 923) turns only `RuntimeError` and `ValueError` into its message, so a feature with no `id` (`KeyError`) or a null one (`TypeError`) ends in a traceback after the items are gone. It needs an API that answered properly seconds before.
  - **Rule:** code-check.md "A fix lands in one of two callers that share a harness"

- **[severity: fragile]** src/stacs/register.py:14-18 and :85 — two copies of the sentence round 1 had corrected in README are left. The module docstring, which is the site's `stacs.register` page, says "Writes go over ssh to the STAC host, which runs `pypgstac load` there" and "Each load first asks the host's connection which database it reached"; `Transport` says "ssh to `host`, then `pypgstac load` there". A removal is a write, goes through `Transport`, and runs `pypgstac _db query_one`.
  - Fix: the wording README has now.
  - **Rule:** code-check.md "Documentation Staleness"

## List 1: every input that decides which rows are deleted (24)

"Refused" means exit 1 (2 for a config error) with nothing deleted.

| # | input | wrong, stale, empty or hostile | verdict |
|---|---|---|---|
| 1 | `--ids-file` path | missing, a directory, a pipe, zero bytes: refused; the flag is required | sound |
| 2 | ids file, contents | space around an id, or only blank lines: refused. Not UTF-8: refused (exit 2). BOM and CRLF dropped. A comment line or a CR-only file is an unknown id: reported and skipped. Stale list: 7 refuses what is linked again | sound |
| 3 | `--config` | unknown table or key, unreadable: exit 2. Not given: every value must come from a flag | sound |
| 4 | `collection_id` (config, flag) | empty: refused. Wrong: refused by 6. It is in the statement and in every search. One holding a newline makes two lines, and the host refuses the count (run) | sound |
| 5 | `bucket_url` (config, flag) | another catalogue: refused by 6. An old copy of the same catalogue: see 9 | sound |
| 6 | published `collection.json`, its `id` | missing, not JSON, not an object, another id: refused | sound |
| 7 | published `collection.json`, its links | none, a child link, a repeated id, no `.json`, another scheme: refused. A linked name refuses the list. A link that is not an object, or has no `href`, is a traceback before anything is sent (read, not run; `register` does the same) | sound |
| 8 | the rule that an id is the link's file name (`_href_to_id`) | a reading the API does not serve: refused. A reading that is another served id: a still-published item is removed | **wrong, finding 1** |
| 9 | the time between reading 7 and the DELETE, and a cached 7 | an item published again in that window, or missing from a stale cached copy, is removed. `register` reads the same copy, and running it puts the item back | residual, accepted |
| 10 | `api` (config, flag) | does not answer: refused. Another API with this collection: its ids choose what is skipped, never what is added. If it serves the named ids and the database holds them, they go, and the read-back fails with "still served", as 18 | sound |
| 11 | the API's list of ids | short, repeated, no `links`, no token: refused. Unscoped or invented ids: only named ids are kept, and the statement is scoped, so the count fails and rolls back. A named id left out: skipped, and said so | sound |
| 12 | `page_size` | not a positive integer: refused. Too large for the API: refused as an error | sound |
| 13 | the API probe | any failure: refused. It also asks `/queryables` when any are declared, which can only refuse | sound |
| 14 | `--dryrun` | returns before the script is sent, on both branches | sound |
| 15 | `host` | empty or starting with `-`: refused. Another reachable host: see 18 | sound |
| 16 | `db` | an odd name: refused. The connection's `current_database()` must equal it before the statement runs | sound |
| 17 | `env_file`, `workdir`, `path_prepend` | a failure stops the script. PG* are exported after the env file. The file is the caller's code | sound |
| 18 | `pg_host`, `pg_port`, `pg_user`, `password_env` | another server with the same database name, collection and ids: rows go there, and the read-back then fails with "still served" (exit 1). The name check cannot see it, as research/pypgstac_database_query.md states | residual, documented |
| 19 | `pypgstac` launcher | answers another database, or prints anything beside the value: the check before the statement refuses it | sound |
| 20 | the statement and its count (`removal_sql`) | ids are one escaped JSON literal, the collection one quoted literal. Any other count than named divides by zero and rolls back | sound |
| 21 | `_REMOVE_SQL_MAX` | a longer list is refused, never cut, in a dryrun too. The launcher gets the statement as one argument, under Linux's 131,072 bytes | sound |
| 22 | the payload in transit | cut short: 0 lines, refused by the host before the database is asked | sound |
| 23 | the rows at the time of the DELETE | one gone since the lookup: the count fails, nothing removed. The same id in another collection: untouched | sound |
| 24 | settings that must not decide (`[assets]`, `[queryables]`, `chunk`, `fetch_workers`, `require_receipt`) | checked for type only; none reaches the statement | sound |

One row wrong, two residual, 21 sound.

## List 2: every exit of `_remove` and `_send` for a removal (32)

| # | exit | deleted by then | status | the message is true |
|---|---|---|---|---|
| 1 | a setting fails `Target.check` | no | 1 | yes |
| 2 | no transport | no | 1 | yes |
| 3 | a setting fails `Transport.check` | no | 1 (2 from the command line) | yes |
| 4 | ids file missing or empty | no | 1 | yes |
| 5 | ids file not UTF-8 | no | 2; `remove()` itself raises | yes, though it names no file |
| 6 | no ids in it | no | 1 | yes |
| 7 | space around an id | no | 1 | yes |
| 8 | `collection.json` not read, or not an object | no | 1 | yes |
| 9 | collection id mismatch | no | 1 | yes |
| 10 | a link list that is refused | no | 1 | yes |
| 11 | a link that is not an object or has no `href` | no | 1, traceback | no message; nothing was sent (read, not run) |
| 12 | a named id is still linked | no | 1 | yes, "nothing removed" |
| 13 | the API probe fails | no | 1 | yes |
| 14 | the ids cannot be enumerated | no | 1 | yes |
| 15 | a feature with no readable `id`, before the write | no | 1, traceback | no message; nothing was sent |
| 16 | a published link names an id not served | no | 1 | yes, "nothing removed" |
| 17 | the list is too long | no | 1 | yes, "Nothing removed" |
| 18 | temp file cannot be written, or no `ssh` here | no | 2; `remove()` itself raises | yes |
| 19 | the host is not reached | no | 1 | yes |
| 20 | dryrun with something to remove | no | 0 | yes, "nothing sent", no DONE line |
| 21 | the script stops before the statement (cut payload, env file, password, database) | no | 1 | yes: it says all or nothing, and the host's own line names the cause |
| 22 | the statement fails or its count is wrong | no, rolled back | 1 | yes |
| 23 | non-zero exit after the commit (dropped connection, an unexpected answer) | yes | 1 | yes, it says the items may be removed (run) |
| 24 | exit 0 without the success line | either | 1 | **no, finding 2** (run) |
| 25 | interrupted, or this side's output fails, once the script is running | either | 130, or 2 with "Broken pipe" (run) | it does not say; every command that writes shares this, not counted |
| 26 | the read-back is refused or fails | yes | 1 | yes, "the database removed N item(s)" |
| 27 | the read-back has a feature with no readable `id` | yes | 1, traceback | **no message, finding 2** (run, three shapes) |
| 28 | an id is still served afterwards | yes, from the database reached | 1 | yes, "after removing" |
| 29 | none of the ids is served | no | 0 | yes, skipped ids counted; the host is not asked |
| 30 | the same, dryrun, host reached | no | 0 | yes |
| 31 | the same, dryrun, host not reached | no | 1 | yes |
| 32 | removed and checked | yes | 0 | yes |

Two rows wrong (24 and 27). Every exit with rows deleted, other than 32, is non-zero.

## Sentences the diff wrote, checked against the code (63)

| where | checked | wrong |
|---|---|---|
| README.md | 17 | 1, the refusal with no condition (finding 1) |
| NEWS.md | 4 | 0 |
| CLAUDE.md | 2 | 1, the same (finding 1) |
| research/README.md | 1 | 0 |
| research/pgstac_removal.md | 18 | 1, "What counts as still published" (finding 1) |
| register.py docstrings and comments | 17 | 0 of those written; two older ones were left behind (finding 3) |
| cli.py usage line and help | 4 | 0 |

How the less obvious ones were settled:

- "By its SQL, 0.9.12 is the first without those refreshes": `REFRESH MATERIALIZED VIEW` appears 6 times in the 0.9.6 and 0.9.10 SQL, 4 in 0.9.11, none in 0.9.12 and 0.10.0.
- "in autocommit", "passes no arguments": `db.py` at v0.9.6 and v0.10.0 sets `autocommit = True` and executes with no arguments when none are given.
- The lock and time figures for `delete_item`, and "five spellings", match round 2. The new timings in the table were not re-run.
- "One run takes a few thousand ids": about 6,200 ids of 12 characters, 4,150 of 20, 2,250 of 40, 1,550 of 60. Loose for long ids, and the refusal says what to do.
- `removal_sql`'s "pgstac needs `standard_conforming_strings`": pgstac's SQL never names the setting. Its plain literals hold backslashes, which is what would need it, and it is PostgreSQL's default. Not counted as wrong.

## Also run

- The suite's remove tests, test_cli, test_docs, test_no_deployment_defaults and the doctests of register and catalogue pass from a copy.
- Private text in the diff (hosts, paths, addresses, credentials, private links): none found.
