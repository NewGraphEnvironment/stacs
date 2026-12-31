# Review round 1

## Checklist read

- code-check-python.md: in full
- code-check.md: the prose of all 14 H3s under `## Mechanisms` (table rows skipped); the other headings by index line only
- code-check-shell.md: 13 sections read ("Two bash 3.2 traps under `set -u`", "Quoting", "`cmd dir/*` dies on ARG_MAX at scale", "A value validated with one numeric grammar and consumed with another", "A second `trap … EXIT` replaces the first", "`exit` inside a loop condition", "A failed `cd` lets every later command run in the directory you were already in", the two apostrophe rules, "Over Tailscale SSH to a Mac, `ssh` exits 0", "Put cleanup on the EXIT trap, not RETURN", "`a && b || c` runs `c`", "`pipefail` fails `cmd | head -N | grep -q` on SIGPIPE"); the rest not read
- code-check-r.md: no section read, the diff holds no R

index, diff and changed files read from file

## Findings

- **[severity: bug]** src/stacs/register.py:914 (`linked = sorted(set(ids) & {i for i, _ in links})`) — a still-published item can be removed when its id is percent-encoded in its href. The published ids come from `_href_to_id`, which decodes `%20` and nothing else, so `a(1)` linked as `a%281%29.json` is compared as `a%281%29`, does not match, and is deleted with exit 0. `register` and `verify` are safe against this because they fetch each body and refuse one whose own id differs from its link; `remove` fetches no body, so the assumption that "fails loudly rather than silently" (`_href_to_id` docstring, catalogue.py) fails silently here, in the one command that deletes. Such items can be in the API without stacs' `register` (`stacs load items`, or another loader). It breaks the first refusal issue #26 asks for, and makes README's "`remove` refuses the whole list if the published collection still links one of them" false.
  - Reproduced with the suite's own stubs, the item still linked: ids `a(1)` (`a%281%29`), `é` (`%C3%A9`), `a+b` (`a%2Bb`) and `a:b` (`a%3Ab`) each gave rc 0 and "DONE: 1 item(s) removed"; `a b` (`a%20b`) was refused.
  - Fix: for this refusal, compare against both readings of each link, the current id and `urllib.parse.unquote` of the file name's stem. A wider match can only refuse more, which is the safe side here.
  - **Rule:** code-check.md "A guard that fails toward pass"

- **[severity: fragile]** src/stacs/register.py:894-899 and 921-931 — what is deleted is the key set of the API's answer, not the named ids. `_serving` returns `sorted(bodies_serving(...))` with no check that the keys are a subset of `ids`, and `served` goes straight into `removal_sql`. The still-linked refusal ran on `ids`, so an id that enters through the response is checked by nothing. An endpoint that ignores `ids` (a proxy, or an API that is not the assumed dialect) answers with the collection's items; when the collection holds no more items than the batch asked for, there is no `next` link, so the paging refusal does not fire either.
  - Reproduced by dropping `ids` from the search body: naming `g1`, `g2`, `g3` (none of them exist) against a collection of three published items removed all three, `a0`, `a1`, `a2`, rc 0.
  - Fix: in `_serving`, raise when the answer holds an id that was not asked for. It then covers the read-back too.
  - **Rule:** code-check.md "A guard's scope, escape hatches, and remedies"

- **[severity: fragile]** src/stacs/register.py:520-528 as used at 907 — `_read_ids_file` can turn a line into other ids, and `remove` acts on them. It splits with `str.splitlines()`, which also breaks at U+2028, U+0085, `\x1c` and others, and it strips each line. In `register --mode ids` a mangled id is refused as unknown; in `remove` it is either skipped or, if it happens to be a served id, deleted. Unlikely, but this is the "exactly the ids in the file" guarantee. (`_send` already avoids `splitlines()` for the same reason.)
  - Reproduced: a file holding the one id `a1<U+2028>a2` removed `a1` and `a2` and left the named item; a file holding `a1 ` (trailing space, itself a served id) removed `a1`; a file starting with a UTF-8 byte order mark removed the second id, reported the first as "not served … skipped", and exited 0 with the first still served.
  - Fix: read as `utf-8-sig`, split on `\n` and drop one trailing `\r`; and for `remove`, refuse a line with leading or trailing whitespace instead of stripping it.
  - **Rule:** code-check-python.md "`re.match` with `$` accepts a trailing newline"

- **[severity: fragile]** src/stacs/cli.py:3-8 and README.md:112-113 — two descriptions the change made untrue. The `stacs` usage block (the module docstring, printed by `stacs --help`) lists every command except `remove`. README's configuration section says writes go over ssh to the host, "which runs `pypgstac load --method upsert` there"; a removal is a write too, and runs a delete through `pypgstac _db query_one`.
  - **Rule:** code-check.md "Documentation Staleness"

## Checked and found sound

- `pgstac.delete_item(_id, _collection)` in the pgstac 0.9.6 and 0.10.0 SQL: `RETURNING * INTO STRICT`, so an absent id raises, and it always gets the collection here. The connection is in autocommit, so the statement is one transaction. `query`'s retry decorator wraps a generator function, so it does not re-send the statement. No arguments are passed, so `%` is literal.
- Quoting: `'`, `"`, `$( )`, backticks, `\` and `%` reached the launcher unchanged under `/bin/bash` 3.2 as well as through the suite's ssh stub.
- `_published_links`: the moved body is the same as before, in the same order, and nothing later in `_run` used the names it no longer sets. `tests/test_register.py` and `tests/test_cli.py` pass from a copy (320 passed).
- Failure paths: a wrong database, a truncated payload, a wrong count, a missing success line and an id still served afterwards all exit 1.
- Private text in the diff (hosts, paths, credentials, private links): none found.
