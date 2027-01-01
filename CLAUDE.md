# stacs

Register a STAC catalogue into pgstac and verify it arrived. Python, uv-managed,
`src/stacs/` layout; consumers install it from git, never PyPI (the PyPI name belongs to an
unrelated archived project).

## Repository Context

**Repository:** NewGraphEnvironment/stacs (public)
**Primary Language:** Python (uv; `uv sync`, `uv run pytest`)

## The boundary

**`stacs` works on a catalogue after its items exist.** Reading a source and building
items belongs to the repository that owns the source. Before adding anything, ask whether
it would be identical for every catalogue; if it knows about one source, it does not
belong here.

**No deployment defaults.** This is a public tool, so the STAC host, database, API URL,
bucket and collection are always parameters from the caller. Never default one to a real
host or bucket, including in tests: fixtures use obviously fake values.

## Hazards carried over from the code's origin

These were each learned in production and are the reason the code is being packaged
rather than copied:

- **Never delete-then-load.** `pgstac.items.collection` is `ON DELETE CASCADE`; dropping
  the collection row destroys every item. Registration is upsert-only, and the only thing
  that deletes is `remove`: ids the caller names, from one collection, refused while the
  published collection links one or links an item the API lacks
  (by file name, which is an item's id here). Never make it take "whatever is orphaned".
- **Collection before items**, for the same foreign key.
- **Never verify by count.** Compare id sets in both directions, then compare bodies by
  digest. A `/search` on a list of ids silently omits ids that do not exist, and a
  `/search` with no `limit` returns 10 features.
- **An unread body is an error, never "unchanged".**
- **Secrets through the environment, never argv**, so they do not appear in `ps`.
- **A queryables load can take rows other collections serve.** pypgstac replaces every
  row of the name served on this collection, a global or shared row included. So
  `register` loads queryables last, only for names that differ, and re-reads every other
  collection on every way out after the attempt, failures included: a load can commit
  and still report failure. `research/pgstac_queryables.md` has the source.

## The remote script

`register.remote_script` runs on a host whose shell and env file are the caller's. Two
traps found while porting it, both of which passed a load that never ran:

- On bash 3.2, an expansion error or a failed `.` under an armed `EXIT` trap exits **0**.
  Success is a flag set on the last line and a `STACS_LOADED <n> <kind> <db>` line Python
  requires on stdout -- never the exit status alone.
- `( ... ) || exit 1` suspends `set -e` for everything inside the subshell. The subshell
  that sources the env file runs untested; the parent's `-e` carries its failure.

Change the script only with `tests/test_register.py` running it for real (its ssh stub
executes the script locally against a fake pypgstac).

## Tests

The suite runs offline: the root `conftest.py` refuses every DNS lookup and connection
outside loopback for the whole session. Proxy variables are not enough -- urllib3's
`PoolManager`, which pystac uses for schema fetches, ignores them. A guard added here gets a
mutation check (remove it, watch a test fail); a covered line is not a tested one.

Docstring examples are collected with the tests (`--doctest-modules`, `testpaths` includes
`src`). The guard sits at the root, not in `tests/`, so `pytest src/...` alone is guarded
too; `tests/test_harness.py` pins both.

## The documentation site

`mkdocs.yml` builds the site from `docs/`; the pages pull their prose from `README.md` by
section marker (`<!-- --8<-- [start:home] -->`) and include `NEWS.md` whole, so the README
stays the one source. Keep the markers when editing it (`tests/test_docs.py` checks each
start has its end: snippets runs an unclosed section to the end of the file, and strict
does not notice), and keep a README link absolute or outside the markers: a relative one
resolves against `docs/`, and the strict build fails on it. Raw HTML (`<img>`, `<a>`) is
never checked, so it stays outside the markers, as the logo does. A snippet can include
any file in the repo (`base_path: ["."]`), so `CLAUDE.md`, `planning/` and `research/`
reach the site only if a page or a docstring names them: don't. Never pass `-q` to a
strict build: it hides the warnings strict counts, so a dead link passes.

## Versioning

`pyproject.toml` `version` and `NEWS.md` move together, and a git tag `vX.Y.Z` marks each
release. Consumers pin by tag in `[tool.uv.sources]`. After the bump run `uv lock`: the
lockfile records this package's version and CI runs `uv sync --locked`. `/gh-pr-merge`
cuts the release itself: its gate reads this repo as a Python package and does the bump,
the `## Unreleased` rename, the `uv lock`, the release commit, the tag and the GitHub
release. Don't do it by hand.

A release whose `NEWS.md` section carries a **Behaviour change** entry is a minor bump:
0.2.0, 0.3.0 and 0.4.0 each did, and no patch release has. `/gh-pr-merge` infers the bump by
counting past releases and read 0.4.0 as a patch, so check its `BUMP:` line against this
before the release commit (owner's choice for 0.4.0, 2026-11-15).

<!-- BEGIN SOUL CONVENTIONS — DO NOT EDIT BELOW THIS LINE -->


# Agent Operating Rules

How an agent session works here: clocks and waiting, subagents, evidence, and when to come
back to the user. Worked commands and background, under the same headings, are in
soul's `conventions/reference/agent-operations.md`, which no `CLAUDE.md` loads.

Citations sit in `<!-- evidence -->` blocks, which a repo's `CLAUDE.md` omits, counting them
in one line at its end; the full text is in `conventions/agent-operations.md`. A new citation goes in its rule's block, and the
remedy stays in the rule (`code-check.md`'s header; `/compact-prep` step 5).

## 1. You Have No Clock Between Tool Calls

**Every duration claim comes from `date`, never from how much waiting felt like
it happened.**

Background `sleep` returns at once, and a count of polls is not elapsed time: two tool calls
15 seconds apart by the clock can feel like ten minutes of waiting.

**How to apply:** before saying *any* duration — "still running after N
minutes", "this has been X a while", "longer than usual" — run `date -u` and
subtract a real start time. `gh run list --json createdAt` gives it for CI. If a
claim about slowness would change what the user does next, it needs a measured
number or it does not get made.

The same rule covers process state: `ps` and task-status listings have both been observed
wrong. Check the artifact (an output file's size, its mtime, the service's own API), not the
wrapper, and the file, not a link to it (`ls -lL`; §2, "Don't trust status").

**Measure in UTC; report clock times to the user in Vancouver time, and write those words.**
An ETA or a "finished at" for the user reads `9:22 AM Vancouver time`, not `16:22Z`, and never
the tz abbreviation, which prints `MST` since BC dropped the clock change; add UTC only when the
exact instant matters. Convert with a tool, never by hand, on a host whose tz database knows BC's
change (`TZ=America/Vancouver date +%z` reads `-0700` in winter; `-0800` means a stale one):
`TZ=America/Vancouver date '+%-I:%M %p Vancouver time'`, or the converter in the reference file for a given instant; keep
an input's trailing `Z`, because a time with no offset is read as machine-local. Durations need
no zone. Stored artifacts stay in UTC: commits, logs, filenames, `research/`, PR and issue bodies.

### The same blind spot picks the wrong waiting tool

Not having a clock also makes a **chain of background sleeps** feel like
waiting when it is not. Pick the instrument by how many answers you need:

| you need | use |
|---|---|
| one notification when a condition becomes true | `Bash(run_in_background)` with an `until` loop that exits, its probe local or the whole loop on the remote host |
| one per state change, ending on its own | `Monitor` with a command that emits and then exits |
| a value you must have before the next step | a **foreground** call, so the blocking is explicit |
| a long job that notifies when it exits | `Bash(run_in_background)` with the command as plain foreground text: no `&`, no `nohup` |

A repeated `sleep N; grep` suits none of them. **Every background loop has a deadline**
(`timeout 6h …`, or a count), never a `pgrep -f` gate. **Tell: if you are about to spawn a
second waiter for the same thing, the first was the wrong shape.**

**An `until` waiter over `ssh` to a Mac exits 0 whatever the remote command did:** gate on
what it prints (`code-check-shell.md`, "Over Tailscale SSH to a Mac, `ssh` exits 0").

**And a waiter's notification is a wrapper's exit too.** Re-read the condition and the job's
own state in a foreground call before reporting it done, against a marker only this run's end
can produce: clear it at launch, or check it is newer than a stamp touched at launch
(`code-check.md`, "A wrapper's exit is not the work"), never a string grepped out of a log.

A `Monitor` filter must match failure states too: silence reads as "still running".

**Never end a backgrounded call's command with a trailing `&`.** Nothing in it waits on the
job, so the call's wrapper exits at once and notifies **exit 0** whatever the job then does. Pick one mechanism from the table, never two.

### Don't edit files a long-running suite is still reading

`devtools::test()` and its equivalents load each test file **when they reach it**, so edits
made mid-run are half-applied and the result describes a tree that never existed. **The tell
is a moving denominator:** 3490 passes, then 3496, then 3500, on "the same" tree.
`Rscript file.R` parses incrementally too, and there the tell is a **syntax error quoting a
line that does not exist**.

Before a long run, commit. While it runs, touch nothing it reads: do issue bodies, PR text,
reading, planning. If an edit cannot wait, kill the run rather than keep a result that has to be re-litigated. When a long run fails, get the `file:line` before forming any theory: a
mid-flight edit and a real regression look identical in a summary line. **A commit is an edit too** where a pre-commit hook stashes unstaged files: stage what the run reads, or hold the commit.

## 2. Subagents Are Evidence, Not Dependencies

**Spawn on your own judgment. Don't block on one. Don't trust its status. Verify its claims in both directions.**

### Spawning is your call, not the user's

Deciding to spawn a subagent is an engineering judgment, like writing a test. **Do not ask
permission for it.** Under **Always Away** the work stalls on an answer that was yours to make.

This does not soften `karpathy.md` §1's asks — *"if uncertain, ask"*. Those are about
**what the user wants**: intent, scope, a tradeoff only they can weigh. Ask about intent;
decide about mechanism.

#### Standing authorization: the harness bars the Agent tool by default on Opus 5

Opus 5 sessions carry a hardcoded CLI instruction, *"Do not call the AgentTool unless the
user requested it"*, which no local setting reaches. **The clause is conditional, so this
convention is the request:** invoking a skill that mandates subagents (`/code-check`'s
rounds, the Plan review in `planning.md`) **is** the user requesting them. Spawn them. This
is a standing user instruction (the owner, 2026-08-29), for the mandated spawns only: the
bounds below hold, and a workflow or deep-research fan-out still needs an explicit ask.

**Spawn without asking** when a skill or convention mandates it, when you want fresh eyes on
your own work, when a sweep will **locate** what matters faster than reading serially (then
read directly whatever you will act on), or when independent items can run concurrently.
**Do it yourself** when one grep answers it, or when the work depends on conversation context
a subagent will not have.

**Bounds you enforce yourself, rather than converting into questions:**

- **Two or three concurrent is the working default, and about five per task.** Bound both.
  Past that total, **say so in your next message.**
- **Do not let a subagent fan out again.** `Explore` and `Plan` cannot spawn;
  `general-purpose` can, so put "do not spawn subagents" in its prompt.
- Unnamed, delivering by file — `planning.md` carries the mechanics.
- **Stop only a run you started**, by its PID or process group, never `pkill` or `killall` on
  a pattern: other sessions run the same suites, and one such kill ended a session's Claude.
- **Report after, not before.** Say what you spawned, and relay what it found — a subagent's
  report never reaches the user on its own.

### Don't block

Spawn a background subagent, then keep working on the lowest-risk part of the task
(scaffolding, data files, tests). Treat findings as a review of landed work, not a
precondition. If a result must precede the next step, wait for its report
before that step (`/code-check` says how).

### When your own queue is empty, wait; a new move starts elsewhere

With nothing of the task left while a review or a long run is in flight, wait or finish without
asking, and name the free moves (`planning/backlog.md`, `umbrella.sh next`) in the report. A
waiting session starts none.

### Don't trust status

**Never report an agent as stalled, or as still working, on status alone.** A subagent's
`tasks/<id>.output` is a symlink that `ls -l` reports as frozen; `ls -lL` follows it.
Never read the transcript itself, it overflows the context; even a growing one shows activity,
not that a report will arrive. Decide nothing on it; wait for the event, against a clock:

- **Note the spawn time with `date -u`** (§1) and wait for the completion notification, not a
  file waiter. Until it arrives, the report is "spawned at T, no notification yet", never
  "stalled". Keep working, outside the diff.
- **Deadline:** 60 minutes from the spawn for a `/code-check` reading round, 120 for an
  enumeration round; none for a background Plan review, checked against `date -u` at each wake.
- A replacement gets its own findings path, and is a spawn, so it counts toward the bound. The
  original may still deliver: read whichever arrives, both if both do.

**Never record a review as "Clean" on an idle notification.** The reviewer **writes its
findings to a file and reports only the path**; a missing or empty file after the
notification or the deadline means the round is re-run.

### Verify claims, in both directions

Subagent output is evidence, not verdict: acting on a wrong finding and dismissing a late
review wholesale both happen. **Cheap probe first, then act.** Reproduce the claim before you fix it
and before you dismiss it: a finding you cannot reproduce is one you do not yet understand.
Probe a quoted source by reading the passage around the quote, not by finding it.

### Fan out inside one process

A workflow that shells out **once per item** costs one permission prompt per item; **inside
one process** it costs one. An unattended run that stops for approval on item 3 of 200 has
gone idle, and the wrapper reports nothing.

- **Prefer one process doing N items over N processes doing one.** Loop inside the
  language runtime; shell out once, for the batch.
- Where a per-item subprocess is genuinely required, allowlist its command **before**
  the run.
- If a run keeps stopping for approval, look at whether the loop sits inside or outside
  the process boundary before adding allowlist entries.

### A subagent that must not know the answer must be a Plan or Explore type

A `general-purpose` subagent carries the project's `CLAUDE.md`; `Plan` and `Explore` do not.
So a blind reader, a blind reviewer or any control that must not see prior results is spawned
as `Plan` or `Explore`. Check it rather than trusting the brief: a canary of each type, given
no tools and asked whether its context mentions the term, settles it in seconds. Neither
type can write, so take its output from the transcript by script, not by retyping, and audit
the transcript's tool calls for reads outside what it was given.

---

## 3. Evidence, Not Impressions

**Measure before you characterise. Presence is not provenance. "Unknowable" is a
claim.**

### Measure before you characterise

When a decision turns on **what something contains**, open it and count. Do not
describe it from its structure, from an issue's claim about it, or from a tag list.
A heading tells you a thing is *present*, never that it is *populated*.

**A measurement carries the time it was taken.** One made earlier in the same session is not
a current one, least of all for anything another session can change underneath it. For
anything git-backed, `git fetch` first: reading a local clone and reporting it as the state of the world is the same error
with a longer fuse. **And before hand-rolling a parser for a probe, check whether the code
already has one**: a bespoke parser silently narrows the population it can see.

**It also carries the artifact it was taken from, so two measurements that contradict are
usually two artifacts rather than one wrong number.** A schema and a migrated database, a
changelog and the code, a freshly built table and the persisted one it writes into: each
answers differently, and a rule written from one is wrong about the other. Name the artifact
each was taken from, and which one the claim is about, before calling either wrong.

**A host that times out from one machine is not blocked until the local link is ruled out**:
ping the gateway, try a second machine.

### A share is not robust to an unresolved definition until you measure the spread

When a result is expressed as a share, a ratio or a ranking and called "unaffected by
whichever definition proves correct", **compute the statistic under each candidate
definition and report the spread beside it.** If the spread is material against the claim
being made, the definition is a blocker, so schedule it first. A share is invariant to a
filter only when the filter is uncorrelated with the thing being measured.

### Presence is not provenance

When something's **presence** is offered as evidence for **how it got there**, find
the fact that actually discriminates. **Consistency is not support.** Before offering
"X shows Y", ask what else would produce X. If anything would, X is not evidence. When the
user pushes back on an inference, re-derive rather than defend.

### Documents that share an ancestor corroborate nothing

Finding the same claim in three places is not triangulation if one was written from
another. **The tell is agreement with no independent derivation.** Ask of each
restatement: what did its author read? Prose repeats; code does not, so the discriminating
check is almost always to read the thing the prose describes.

- **A search engine's summary is not a source:** fetch the document it names and read the
  sentence's passage, or attribute the claim to the snippet.
- **Derive every number in a release note from the artifact it describes**, not the issue.
- **For "you can tell X by looking at Y", check that Y separates X from not-X.**
- **A carve-out is a number too:** run the check over the population before writing it.
- **Read the code behind a stated quantity or scope before repeating it;** when one instance
  is stale, grep for the sentence, not the file.
- **Treat `every`, `each`, `all N`, `nothing else`, `roughly doubles` and `between X and Y`
  as words to check:** walk the per-member evidence before writing the quantifier. When review
  keeps finding them, list every claim the diff wrote or changed and each copy of a fact it changed, with a measured verdict
  (`code-check.md`, "A guard's scope, escape hatches, and remedies").

### "It can only be answered by testing" is a claim with an author

An issue or a colleague saying a question needs a field season, a device or a deploy
is stating a claim, not a property of the problem. Spend the cheap probe first. Then
**bound what the probe closed**: reading a desktop plugin says nothing about the mobile app.
An over-claimed probe is worse than none.

### A real bug is not necessarily the reported bug

A defect found while investigating a symptom is **evidence, not the answer**. Before
offering it as the cause, check that it produces *exactly* the symptom described,
including the details that sound incidental. Write the reported symptom out and ask whether
the proposed cause produces **all** of it, and say which parts are still unexplained: "this
is a real bug and it may not be your bug" is honest and cheap.

### An enumeration is not a checklist

A probe listing what exists — subkeys present, columns found, files listed — answers
"what is here", never "what do we want". Before a probe's output becomes work, grep for
each item and ask whether anything consumes it. When it duplicates something already done
another way, name the comparison.

### A relative descriptor is meaningless without its anchor

"Upstream", "downstream", "above", "below", "before", "after", "parent" — each is
relative to something named **elsewhere in the document**. Resolve the anchor before
drawing any inference from the term; getting it wrong produces a confident and specific
wrong answer. **Where a source describes a sequence — crossings on a stream, releases in a
changelog, stages in a pipeline, commits on a branch — write the order out before
interpreting a single relative term in it.**

### A safeguard whose mechanism is a human reading a diff is not a control

When a design says "the writes are uncommitted, so the diff is the review", check
whether anyone reads diffs. Here nobody does, so gate on **blast radius** instead: a write
that reaches one repo just happens; a write that reaches every repo (a soul convention) may
be appended to within its budget but edited or removed only through an issue. Where a real check is
needed, make it mechanical — a grep for a contradicting rule, an assertion that nothing
above the `CLAUDE.md` marker moved, a guard that resolves every heading against a base SHA.
The user still wants a short, honest account of what was written: a report, not a review.

### Not finding it is not evidence it does not exist

Before building a fetcher, harvester, backup or sourcing routine, **search the sibling
packages for the verb** — enumerate the org's installed packages and grep their exports
(the command is in the reference file), and list the directory it names where
operational drivers live outside any package. **Then read the README ownership table and the
above-marker `CLAUDE.md` of any package plausibly adjacent — exports understate remit.**

**Tell:** you are about to write something whose name is a verb the ecosystem already does
somewhere. Fetch, sync, harvest, backup, source, register, publish. **A function existing
in two places is worse than it existing in neither**, and **check what the *architecture*
says, not just what exists**: an issue that already assigned the boundary settles it.

#### The storage version: one store is not the world

A negative result is only as wide as the store you looked in. **`aws s3` and `s3cmd` address
different clouds and are invisible to each other**, so enumerate the stores before searching
them, and prefer the job that stages data to whatever a bucket happens to hold.
The same holds for **checkouts**: a local `grep` across the local checkouts answers a question
about this disk. Use `gh api -X GET search/code -f q="org:NewGraphEnvironment <term>"`,
which indexes **default branches only**: a file on a feature branch needs
`gh api repos/<owner>/<repo>/contents/<path>?ref=<branch>`. Its index is not complete even
there, so confirm a negative that matters by cloning and grepping the repos it covers. Each
S3 tool lists only its own provider's buckets; the backup script names the rest.

#### The temporal version: what you build against may be about to change

**Before a design depends on a peer repo's artifact** (a guard comparing against its files,
an extractor reading its output, automation keyed to its layout), **search the peer repo's
open issues and PRs for work that changes it**, and read the body of each adjacent hit, not
only its title. Unquoted words match anywhere; a quoted phrase must match exactly and misses
rewordings. An underscore name is not split: search it whole and as its words, and read 0 on one form
alone as unmeasured. A full 100 rows of either type means the list was cut: narrow the words.

```bash
for t in issue pr; do gh api -X GET search/issues -f q="repo:NewGraphEnvironment/<peer> is:$t is:open <artifact words>" -f per_page=100 --jq '.items[] | "\(.number) \(.title)"'; done
```

## 4. Decisions Up Front, Then Run

**Ask at the plan gate. After approval, run to the PR. Before a plan exists, a question wants an answer.**

The first three subsections are one rule on one axis, *when* to come back to the user, and
are only correct as a set. The rest decide what the user is handed when you do.

### After plan approval, run every phase to the PR

Plan approval is the authorization for every mechanical step after it. Run every
phase, commit atomically per phase, archive the PWF, push, open the PR, and report
**once**, at the end. Do not stop between phases to report progress. **The merge is a
separate instruction** — *to the PR* ends at the open PR, and `/gh-pr-merge` runs when the
user invokes it or the instruction says so. One exception: soul's `/coordinator` merges a PR
that passes its every merge gate, and builds a parked plan that passes its plan gate.

- **Inside it:** correcting the plan when a review disproves it (reported in the summary),
  unless the correction is itself a fork of the kind below; filing issues, opening PRs and
  editing bodies in NGE repos; pushing the feature branch. Blockers that cannot be resolved
  are filed as issues and named in the final report rather than held open.
- **Not inside it:** posting outside our repos (below), and anything a convention names as
  its own gate — the merge, a change to the machine (`newgraph.md`), a push into an artifact
  a human is testing on (`code-check.md`).

### Before a plan exists, a question wants an answer

The same terseness that means "go" after approval means "answer me" before it. A turn that
ends in a question mark, with no approved plan, gets an answer and a one-line offer of the
work, not the first commit toward it. To explain something, be short and concrete: a worked
example beats a taxonomy. **The mandate starts at plan approval.**

**When the owner agrees a plan or a scope change about an open issue, write it into #N's body**
as `## Plan` / `## Decisions` (a fold names both issues) and say so in the reply: the next
session reads the body, not this conversation.

### What still interrupts, and where it goes

A decision that permanently shapes stored data — a key, an identifier, a schema
choice, a shim or a hard rename — goes to the user at the
**plan gate**, batched, as two or three concrete options with the recommended one
first and the consequence stated, including a word or field an upstream contract lacks. Found mid-run, still theirs:
ask it the same way, commit, and go on with the phases that do not need it
(`planning.md`, "When Something Keeps Failing": escalating is not stopping).

In plan mode, ask the "this changes what I build" forks together before `ExitPlanMode`.
**Ask only a real fork** (stored data, a post outside our repos, a machine change bar the first-party install `newgraph.md` allows, a merge, scope
and priority); do anything else and report it. A question opens with what is happening (what
started, where, what it does first), a link to catch up from, then the options. A count it
quotes names what it counts.

### Record the owner's answers; promote a class only on the record

A hook (`settings/hooks/answers_log.py`) records each `AskUserQuestion`; record a question
asked in prose with its `--manual` form. `/backlog-sweep` in soul proposes a class after 5
recommended answers in a row; an issue writes an accepted one here. The real forks above,
scope included, are never proposed; work under a promoted class is still reported. The coordinator's gated merge is not a promotion.

**Promoted 2026-11-22: mechanism** (decide it, name it in the report; one reaching upstream
is still asked) **and idle-work** (§2).

### Never post outside our own repos without approval

Never post to a venue outside NGE's own repositories (upstream GitHub issues and PR comments,
mailing lists, forums, third-party trackers) without the user's explicit approval for that
specific post. **Drafting is welcome and expected**: write the
comment, show it, wait. The sending needs the word: an upstream comment is published under
our name, indexed at once, and cannot be unpublished.

- Our own repos are unaffected; filing and editing issues there needs no asking.
- **Reading upstream is unrestricted and worth doing.**
- Offer the draft in the reply, and say plainly that nothing has been posted.

### Upstream, we are guests: fork first, offer an issue, disclose AI

We build on other people's work, with gratitude and humility. Maintainers may read anything
we write about their code: describe what we saw rather than diagnose their design, offer
rather than propose (no imperative, a polite one included), and leave them every road to lead.

- **The finding session captures; a fork session fixes.** The finder files the reprex, versions,
  exact lines and whether it blocks as an `upstream-draft` stub on our fork (in soul if none; the `upstream` track queues them),
  never opens the fork, and files nothing that would not help their other users. The fork
  session fixes, does the homework and drafts: one concern per branch from upstream's default
  branch, no planning files, no `#N` in commits, no whitespace-only hunks (Edit drops trailing
  spaces). Only a blocking defect is fixed the same day, the finder pinning the fork's
  integration branch until upstream holds every fix.
- **Upstream gets a short issue that offers:** thanks, a reprex, the options as we see them,
  and a pull request if it helps; about 200 words besides an inline diff, no SRED line, a design
  change as a question. Send one when asked, or first only where outside pull requests are
  routinely merged. One open item per repo, timed around the maintainers' load. Never say what
  the maintainer is doing or testing. A separate defect gets its own issue, not a comment on a
  related open one.
- **Smallest first, written their way.** When they ask for more, send the smallest fix alone
  and offer the rest one at a time. Match their merged commits; leave their changelog to them
  where their log shows they write it.
- **A fix of a few lines (about 20) goes in the issue as its reviewed diff,** as what we tested, branch and test linked, pull request on offer; only the version that survived `/code-check`. A larger fix is described, linked and offered.
- **Say plainly that Claude Code helped,** from the `upstream-draft` on, and offer an
  `Assisted-by` reword in the pull request unless they have merged a Claude co-authored commit
  (check their log). Where AI help is unwelcome, send no code.
- **Never ping by accident:** in our repos' issues and pull requests an upstream item is
  backticked, never a URL, link or bare `#N`, unless the user wants the ping; commit messages
  name none. In a fork checkout `gh` targets upstream: pass
  `--repo` for our fork.
- **Homework before, notes after:** who contributes, policy, AI use, load, pace, kept in
  soul's `research/upstream-projects.md`, revised after every reply.

### Review and thank outside PRs

Default contributor files: `NewGraphEnvironment/.github`. Review an outside PR as ours, by its
template: first ask, once, when "AI use" is blank or missing, and for `Assisted-by:` where it names
a tool a commit lacks; then close what the guide says we may, with its reason. Thank in `NEWS.md`
where kept, `ctb` if we judge it earned.

### Credit Claude; a session link only on a cloud PR in a private repo

In our repos, commits end with `Co-Authored-By`, PR bodies with "Generated with Claude Code",
and issues carry no Claude line bar an `upstream-draft`'s sentence. A session link has one
home: the PR body a **cloud** session opens in a **private** repo keeps the harness's footer;
commits, local sessions and public repos carry none. The harness's attribution reminder asks
for a `Claude-Session:` trailer and a URL, and defers to a repo's rule: this one.
A cloud session reads no user settings, so in a public repo
only this line guards it. `/gh-pr-merge` step 3b strips a public PR body's link; trailers stay.

### Auto mode refuses a production write whatever the chat says

Auto mode's classifier can refuse a command as a production write (a live store rewritten, a
deploy, a publish), and approval given in chat does not reach it. On the **first** such
refusal, say so once and offer two routes: the user leaves auto mode for that step (Shift+Tab)
and approves the prompt, or runs the bare command themselves (below). Do not retry or suggest a restart.

It names a **category** ("Production Deploy"), not *earlier conversation content*, so it is
not the secret-read clamp (`newgraph.md`), which needs a restart.

**It classifies the command text, so it also fires on a write the file tools can make
safely.** Where what was refused is an edit to a tracked file rather than the publish itself,
take Read and Edit first, as the denial text offers, and say the classification was wrong.
Keep the two routes above for the command that really does publish.

### Hand the user bare commands

When the user must run a command themselves (an interactive login, a sudo-needs-TTY
operation, anything the Bash tool is blocked from running), give the **bare command** in a
fenced block, ready to paste. Never prefix it with `!`: here it does not run, or runs from `$HOME`.

- **Anchor every path**: absolute, or after `cd <repo-root> &&` on the same line.
- Keep it paste-safe, **short enough not to wrap**, and say what the first output line must read (`PUBLISH run`), so a
  dropped flag shows before anything is written.
- **Several commands go on one line.** A multi-line paste can run only its first line, with no
  error: join them with `&&` or a `for` loop over the list, still short enough not to wrap;
  past that, or for a hidden value, hand one per turn.

**A file under `~/Downloads` may be unreadable by the agent process.** Probe with
`ls ~/Downloads >/dev/null 2>&1 && echo readable || echo blocked`; Desktop and Documents are
granted separately, so probe each. If blocked, ask for one copy into the repo, with absolute
paths.

### Read a name for what it sounds like: the user dictates

Messages often arrive by voice, so names come spelled by sound ("maxxam creek" was Maxan
Creek). Resolve a place name against BC Geographic Names or the Freshwater Atlas before it
lands in an issue, code or a query, and read an odd phrase for the word it sounds like
before asking about it.

### Link every issue and PR you name to the user

When a message to the user names an issue or a PR, make the number a link:
`[repo#12](https://github.com/<owner>/<repo>/issues/12)`,
`[repo PR #13](https://github.com/<owner>/<repo>/pull/13)`.

- **Say what each one is** in a few words, unless its sentence already does: a list of bare
  links fails this. A `Stop` hook, `settings/hooks/reply_links-check.py`, holds a reply that
  breaks either half; its no-context check is a heuristic, so a reply it misjudges may stand.
- **Cross-repo references carry the repo** (`other#12`): a bare `#N` is a working link to the
  wrong repo, and naming the collision in prose afterwards does not fix it; re-qualify the link.
- Before sending a report with many numbers, spot-check two or three through `gh`: the ones
  typed from memory or whose type you inferred.
- Scope is messages to the user, and PR and issue bodies read from outside the repo; commit
  messages autolink already. An upstream item in our repos' GitHub text is backticked (§4, pings).

### Surface upstream defects and gaps; do not work around them

When a dependency or an external API misbehaves, or its contract lacks a concept you need,
surface it and ask rather than coding around it: a workaround hides the defect from whoever
could fix it, and most such dependencies are **first-party**, so a local patch leaves the bug
for every other consumer.

**How to apply:** first check an installed package is current (`check_pkg_stale.sh`, then our
package's tag and `main`, a CRAN package's CRAN) and state the versions beside the diagnosis.
Then reproduce it minimally, file an issue in the owning repo with the
repro and the exact lines (a third party's: a fork stub, above), report it, and carry on if it is not blocking: *do not hide it*, not *do not continue*.

**A gap is a change request:** file it with the contract's owner before coining a name, and
bring the choice to the plan gate. Tell: you are explaining why your names are not the contract's.

*499 lines of evidence for the rules above are in `conventions/agent-operations.md`.*

# CI Monitoring
When this repo has GitHub Actions workflows, scan recent runs on session start, so a failed deploy, vignette build or citation update does not linger until someone notices.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/ci-monitoring.md`; read a rule's section there before you act on it.*

## On Session Start
Scan the last 20 runs (the block in this section) and surface each workflow whose run on a branch failed, timed out, never started or awaits approval (`action_required`) with no passing run of it there since, unless the branch's PR has merged or closed.

## A green run does not mean the site is current
Check the deploy commit on `gh-pages` against the last commit that started a run before calling a site current: a green run and published content are two different facts.

## Don't push to the default branch between a merge and its CI settling
Watch a merge's runs to completion before pushing anything else to the default branch: a cancelled run reads like a failed one.

## Don't use `gh run watch` to wait
Poll a run sparingly with `gh run view <id> --json status,conclusion`, never `gh run watch`, which polls hard enough to trip GitHub's *secondary* rate limit, which `gh api /rate_limit` does not report — every primary bucket reads full while calls return 403.

## A setup failure and a build failure look identical in the status column
Read which step failed (`gh run view <id> --log-failed`) before drawing a conclusion from a red run: `gh pr checks` and the Actions UI report one word per job.

## A timed-out run reads `cancelled`
Read a `cancelled` run's annotations before calling it superseded: its job ids from `gh run view <id> --json jobs --jq '.jobs[].databaseId'`, then `gh api repos/<o>/<r>/check-runs/<job id>/annotations`.

## R workflows live in NewGraphEnvironment/flows
Change a runner, timeout or step in flows, fast-forward `v1`, then re-run all jobs, since re-run failed reuses the old copy; a workflow marked at its top as its own is changed in its repo.

## A workflow names an action by its commit
Write `owner/action@<commit> # vX.Y.Z`, a version at least 7 days old; calls to our own `flows` workflows stay on `@v1`.

## A hung setup step holds the concurrency group for six hours
A run `in_progress` long past its usual duration, a newer run `pending` behind, no step moving (`gh run view <id> --json jobs`) and no package compiling (`ℹ Building <pkg>`) is a hang: `gh run cancel <id>`; the lasting fix is `timeout-minutes:`.

## A job-level `concurrency` group must vary with the matrix, or the jobs cancel each other
Put the matrix value in a job-level `concurrency` group's name.

## A push `paths:` filter skips an empty commit, and dispatch and schedule run only from the default branch
Before re-running a branch's workflow, read its trigger: a `push` with a `paths:` filter skips an empty commit silently, so re-run it with `gh run rerun <id>` or a commit touching a filtered path; dispatch and schedule run only from the default branch.

## A commit pushed by the Actions token starts no workflow, so wait on the SHA you pushed
Key a CI waiter on the SHA you pushed, never on the default branch's tip: a bot commit made with `GITHUB_TOKEN` lands on top of yours and, by GitHub's design, starts no run.

## A pending run cancelled by a `concurrency` group runs no steps, so its failure alarm never fires
Count on the next scheduled run, or a dispatch by hand, to pick up a pending run its `concurrency` group cancelled, never on an `if: failure() || cancelled()` step.

## A deploy commit on `gh-pages` is not yet a served page
Before telling anyone a Pages URL is live, fetch it and compare the bytes with the source: the deploy commit lands on `gh-pages` before the `pages-build-deployment` run publishes it, and until that run finishes the URL still answers 404.

## A Quarto website renders every Markdown file unless `project: render:` lists its pages
Set `render:` in `_quarto.yml` (`["*.qmd", "!comms/"]`, or the site's own pages): with none, a Quarto website renders every `.md` in the repo, `CLAUDE.md` and `comms/` included, so one file Quarto cannot read fails every publish and one it can is published.

## `gh run list --commit` needs the full SHA, and `--workflow` cannot name the Pages run
Key a CI waiter on `gh run list --commit "$(git rev-parse <ref>)"` and pick a run by name in `--jq`: a short SHA returns an empty list with exit 0, and `--workflow` cannot name the Pages run.

# Code Check — Python
Traps in Python: the interpreter, pytest, the HTTP stack under pystac, and MkDocs.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/code-check-python.md`; read it before writing or reviewing code in its area. `/code-check` loads it in full.*

### A script named after a stdlib module shadows that module when run by path
Name a script so it cannot collide with the standard library (`enum_sites.py`, not `enum.py`).

### Proxy variables do not take a pystac test offline: block at the socket
To make Python tests network-proof, patch the socket layer to refuse every non-loopback lookup and connection, in `pytest_configure`, and clear the proxy variables with `NO_PROXY=*`.

### A conftest guard covers only the invocations that load it
Put a session-wide guard in the repository's root `conftest.py`, and pin it by behaviour in a child process.

### `mkdocs build --strict -q` passes a dead link
Run `mkdocs build --strict` without `-q`, and set all seven `validation:` keys to `warn` in `mkdocs.yml`.

### `tempfile.mkstemp` then `os.replace` leaves the target at mode 0600
Set the temp file's mode before the rename: the target's own (`os.stat(path).st_mode & 0o7777`) when it exists, `0o666 & ~umask` when it does not.

### A line break inside an f-string's braces parses only on Python 3.12+
Parse or test a script under its declared `requires-python` floor (`uv run --python 3.11 --script …`).

### Drive LibreOffice over UNO as an `soffice` macro, not with its bundled Python
Put the script in the private profile's `user/Scripts/python/` and start it as a macro, since on macOS LibreOffice's bundled interpreter run directly is killed at once.

### `re.match` with `$` accepts a trailing newline
Validate a whole string with `re.fullmatch()`, and write `[0-9]` for an ASCII digit.

### A path recorded on Windows may not exist as written once copied
Resolve it part by part with trailing dots and spaces stripped, and accept a rootless `Users/`.

### `urllib.parse` normalises differently on different routes
Remove dot segments yourself (RFC 3986 §5.2.4) and merge by hand before comparing a path from a URL with a key: `urljoin`, `urlsplit`, `urldefrag` and `posixpath.normpath` each normalise more, on some routes only.

### `Path.glob()` matches hidden files, and `glob.glob()` does not
Skip names that start with a dot when you list inputs with `pathlib.Path.glob()` or `rglob()`: `*.tif` matches `.x.partial.tif` there, while the shell and `glob.glob()` leave it out.

# Code Check — R
Traps in R: the language and base/utils behaviour, package internals (`R CMD build`, `.Rbuildignore`, roxygen, lintr, `data-raw/`, testthat, pak), and the DBI/duckdb/arrow data layer.

*Index only: each rule's heading and first sentence. 52 rules no review has applied are left out; `/code-check` still lists them. The full text is soul's `conventions/code-check-r.md`; read it before writing or reviewing code in its area. `/code-check` loads it in full.*

### Read-back shape must match write-back shape
A script that reads a file and writes it **back to the same path** is idempotent only if the reader accepts what the writer produces.

### Moving prose into a code chunk hides it from tools that scan the document
- Tools that scan an R Markdown document for prose (citations, cross-references, spell-check, word counts) skip code chunks.

### `fs::dir_ls(glob = )` matches the FULL path, so a bare filename pattern matches nothing
Give `fs::dir_ls()` an anchored `regexp =`, never a `glob =`: a glob matches the whole path, with `[...]` classes escaped.

### A replacement function on an `xml_missing` node is a silent no-op
`xml2::xml_find_first()` returns an `xml_missing` object when nothing matches — not `NULL`, not an error.

### A URL handed to a reader goes through R's 60 s connection timeout
Download a large remote file to a `tempfile()` with httr2 or curl and read the copy, never `jsonlite::fromJSON(url)`, `readRDS(url(u))`, `read.csv(u)`.

### A raw-accept `gh::gh()` result is bytes, and a GraphQL failure arrives with HTTP 200
Read a raw-accept `gh::gh()` result with `rawToChar(unclass(x))`, and stop on non-NULL `$errors` after `gh::gh_gql()`.

### `on.exit()` at a script's top level never fires
- `on.exit()` registers a handler on the *current frame*.

### A `data-raw/` script must load the source tree, not the installed package
- `requireNamespace("pkg")` succeeds whenever **any** version is installed.

### Regenerated binaries churn git even when nothing changed
- Formats that embed a creation timestamp or other run-varying metadata produce a different file on every rebuild.

### Tests that silently do not run
`expect_snapshot()` **skips on CRAN**, and `testthat` treats a non-interactive run as CRAN by default.

### testthat counts an uncaught error under `error`, not `failed`
Count `r$failed > 0 | r$error` over `r <- as.data.frame(testthat::test_file(f))`, never `failed` alone, and skips from `ProgressReporter`'s `n_skip`.

### A `skip_if_not()` skips only its own `test_that()` block
Before blaming a failure, or its absence, on a skip, find the `test_that()` block the skip sits in.

### pak Behavior
- pak stops on first unresolvable package — all subsequent packages are skipped

### Reproducibility
- Branch pins (`pkg@branch`) are not reproducible — document why used; the fuller pin policy (no suffix by default, never a bare SHA) is under "Two repos pinning the same remote" below

### A duplicate knitr chunk label fails the build, and reading the diff will not find it
Chunk labels must be unique **within a document**.

### `R CMD build` ships every top-level directory not in `.Rbuildignore`
- Internal coordination directories (`comms/`, `research/`, `planning/`, `dev/`) land in the tarball and so in the library of anyone installing from GitHub.

### `R CMD build` ships the `.git` FILE when you build from a worktree
A package built from a `git worktree` ships `.git` (a file holding an absolute path); list `^\.git$` in `.Rbuildignore`.

### Shiny serves a dependency's whole `src`
Give an `htmlDependency` a `src` holding only its files: Shiny ignores `all_files`.

### Base name shadowing in formal args
- Avoid `names`, `length`, `data`, `c`, `t`, `T`, `F`, etc. as formal argument names.

### Cross-function consistency for label/string normalization
- When two functions in a package both decide whether a string is a "system value" (or any normalized form), they MUST use the same comparison.

### `$` on a list partial-matches, so a longer sibling key answers for a missing one
- `x$foo` on a list returns `x$foo_bar` when `foo` is absent and `foo_bar` is the only key with that prefix.

### `modifyList()` can ignore an unnamed or empty list
Set whole named fields, `x[names(val)] <- val`, with every element of `val` named.

### A database driver's value is not a base R type — and it fails twice
A column fetched through DBI does not arrive as the base type its SQL type suggests.

### RPostgres can commit nothing and still return TRUE
Run optional queries under a savepoint.

### A value compared as `::text` in SQL has PostgreSQL's spelling, not R's
Write native types from R and cast once in SQL.

### arrow in R: grouped slice needs the duckdb bridge, and `col_select` is tidy-evaluated
- arrow's dplyr backend errors on grouped `slice_max`/`slice_min` (`arrow_not_supported("Slicing grouped data")`).

### as.POSIXct on a Date pins UTC midnight; on a character it uses the machine zone
Construct instants explicitly, passing `tz =` at parse time.

### as.POSIXct on character infers ONE format for the whole vector
- `as.POSIXct(x)` on a character vector picks one format, the first that parses **every** element, and `strptime` **ignores trailing characters**.

### `nzchar(NA)` is TRUE — non-empty checks silently pass NA
- `nzchar(NA)` returns `TRUE`, so the natural "is this cell filled in" test — `all(nzchar(trimws(x)))` — waves through a column full of `NA`.

### `paste()` with a zero-length argument returns length ONE, not zero
`paste0("x", character(0))` is `"x"`, so a key built per element gains a phantom member for an empty vector; guard that case.

### `strsplit()` drops a trailing empty field, so a trailing separator vanishes
Leading empties survive and trailing ones do not, which is what makes it hard to reason about from memory.

### `identical()` on two reader results tests the reader, not the file
Compare the file itself (`tools::md5sum()`) to show it was not modified, never two reader results.

### Under `R CMD check`, tests run from a temp dir against the INSTALLED package
Three shapes, all green under `devtools::test()` and broken under `R CMD check`, the direction that costs the most time.

### CSV whitespace: `trim_ws` and `strip.white` do not do what the name suggests
- `readr::read_csv()` defaults to **`trim_ws = TRUE`** and silently strips leading and trailing whitespace.

### readr crashes R on a byte its declared encoding does not define
Before a `readr` read with a single-byte `locale(encoding = )`, refuse a file holding a byte it leaves undefined.

### `sort()` and `order()` collate by `LC_COLLATE`, so a canonical form is locale-dependent
Sort with `method = "radix"` wherever the order builds a canonical string.

### A library call that dispatches on a global option is not a pure function
A function whose *units* or *algorithm* a session-wide setting chooses behaves differently by what the caller did before reaching it.

### Two repos pinning the same remote at different tags is an unsolvable install
`Remotes:` pins are per-repo, but resolution is global.

### `file(open = "wb", encoding = )` does not re-encode on write
The `encoding` argument to `file()` governs how bytes coming *in* are interpreted.

### Never name a durable artifact by a hash the library reserves the right to change
`rlang::hash()` carries **no cross-version stability guarantee**, and rlang says so in its own NEWS for 1.3.0:

### Two renders of one Rmd at the same time swap their text, because both write `<name>.knit.md`
Render one Rmd's outputs one at a time, or give each `rmarkdown::render()` its own `intermediates_dir`: runs that overlap share `<name>.knit.md` beside the source, and each page can carry another run's text with exit 0.

### chromote waits on a private event loop, and a throw inside a paged.js hook hangs `chrome_print()`
Serve a page chromote must load from a separate process, and never `throw` inside a paged.js hook.

### `pagedown::chrome_print()` in a test leaves Chrome's scratch directories in `$TMPDIR`
Run it under `withr::with_envvar(c(TMPDIR = tempdir()))`: on Linux R CMD check reports the leftover `com.google.Chrome.*` directories.

### `kable()` with no `format` writes a pipe table, and `kable_styling()` rebuilds it without `table.attr`
Pass `format = "html"` to `knitr::kable()` when its `table.attr` must survive `kableExtra::kable_styling()`, and leave `label` at its default.

### `stats::aggregate()` has three separate silent behaviours, and each fails in a different direction
All three measured on R 4.5, all three met inside one 800-line script (drift#67).

### A design matrix does not hold everything a formula says
Refuse an `offset()` or `|` your design matrix loses (`attr(terms(f), "offset")`, `all.names(f)`), and say what `predict()` re-evaluates.

### `deparse(body(f))` excludes formal defaults, so a body scan cannot see a default
A guard that scans function bodies for a forbidden literal is blind to that literal in a **signature**.

### `deparse()` re-encodes non-ASCII, so it answers about itself rather than the file
Scan R source for non-ASCII with `tools:::.check_package_ASCII_code()`, as `R CMD check` does, never `parse()` and `deparse()`.

### `chk::chk_whole_number()` passes `Inf` and near-whole doubles
Round the value after `chk::chk_whole_number()`, before arithmetic, and refuse non-finite values separately.

### `tryCatch(warning = )` DISCARDS the value the expression produced
A `warning =` handler is not a filter: it replaces the whole expression.

### `match()` treats NA as a matchable VALUE, so two unknowns join to each other
`match(NA, c("1", NA))` is **2**.

### `expect_false(identical(x, y))` cannot fail when the two are different types
`identical()` is type-strict, so it is already `FALSE` for any pair that differs in storage mode.

### `tolerance` in testthat is RELATIVE, so it pins a published figure far more loosely than it looks
`expect_equal(x, 12.529, tolerance = 2e-2)` accepts anything within **two percent**.

### `cli` reads `{.name}` as a STYLE, not a variable, and a fold can swallow an interpolation
A `cli` message can lose a value or run code.

### `[[` on a named ATOMIC vector with an absent key is an error, not `NULL`
A list returns `NULL` for a missing `[[` key.

### `data.frame()` recycles a scalar against a zero-length column
It does not yield a 0-row frame — it raises, because a length-1 column and a length-0 column cannot be recycled together:

### `\<` and `\>` are word boundaries in R's default regex, not escaped `<` and `>`
Leave `<` and `>` unescaped when you build a pattern from data.

### Long non-ASCII text makes base R extraction crawl
Use stringr or stringi, not `gregexpr(perl = TRUE)`, `regmatches()` or `substring()`.

### `tempfile()` lives in the session tempdir, so a path printed in an error names a file R is about to delete
R removes its session `tempdir()` on exit, including after `stop()`.

### testthat's failure snapshots land in `tests/` and ride in on `git add -A`
testthat 3e writes `tests/testthat/_problems/*.R` and `tests/testthat/testthat-problems.rds` when tests fail.

### Postgres row order is never fixed unless the query fixes it, so a pick, a float sum and a presence check can each depend on it
End every `ORDER BY` on a unique key.

### A CTE used once can re-run for every outer row
Time a slow statement's parts alone, and write `AS MATERIALIZED` where they take seconds and the whole takes hours.

### `sprintf("%g", x)` writes `Inf` and `NA` into SQL as bare words, which Postgres reads as column names
A numeric formatter such as `sprintf("%.10g", x)` has no SQL form for non-finite values.

### Verify a float-formatting fix in its consumer, not through `as.numeric()`
Compare where the literal is parsed, or compare IEEE 754 bytes, never through `as.numeric()`.

### An `information_schema` lookup by the literal table name misses what Postgres resolves
`WHERE table_schema = 's' AND table_name = 'T'` compares the text you passed.

### Rscript reads a script as it runs, so never edit a script while a run of it is in flight
Run a copy of the script for anything long-running, or leave the file alone until the run exits.

### A `pkg::` call in a test passes `devtools::test()` and fails `R CMD check` if `pkg` is undeclared
List every package a test reaches with `::` in `DESCRIPTION`.

### `earthdatalogin`'s search and download calls overwrite the netrc when they find no Earthdata entry
Search NASA's CMR and download with `curl` given the netrc, or check `earthdatalogin:::has_edl_netrc()` first.

### `bind_rows()` of all-`NULL` is a 0 x 0 tibble, and a typed template must take its types from the rows' source
Bind per-group results under a zero-row template so an all-dropped result keeps its columns.

### `system2(stdout = TRUE)` warns on a non-zero exit instead of raising, so a `tryCatch(error =)` around it never fires
Read the exit status off the result: `st <- attr(out, "status")`, `NULL` on success (exit 127 raises an error instead).

### `c(name = x)` keeps `x`'s own name, so a value from a named vector becomes `name.X`
Strip the name before you label it: `c(axis = unname(v[1]))` or `c(axis = v[[1]])`.

### `read.delim()` quotes by default, so a `"` in a field silently swallows rows
Read a TSV you wrote unquoted with `quote = "", na.strings = character(), comment.char = "", fill = FALSE`.

### duckdb in R: the query that autoloads `icu` binds unreliably, so `LOAD icu` before it
Run `LOAD icu` on the connection before any query that needs it, or use a function that needs no extension.

### duckdb refuses a parent delete in the transaction that deleted its children
Delete rows a foreign key still points at as separate autocommit statements, children first, never in one `DBI::dbWithTransaction()`.

### `utils::URLencode()` returns its input unchanged once it holds any `%xx`
Encode a URL's raw-unsafe characters with an encoder of your own: `URLencode()` does nothing to a partly encoded string.

### `curl`'s `timeout` handle option drops the fraction of a second
Pass `timeout_ms = round(seconds * 1000)` to `curl::new_handle()`, not `timeout = seconds`, when the limit can be fractional.

### A `function(...)` mock hides arguments the real callee no longer accepts
Assert a `function(...)` mock's argument names against the real callee's `formals()`.

### `load_all()` refuses an installed dependency below the `Imports:` floor, so measure old-against-new from a frozen worktree
Run the old-dependency side of a before/after comparison from a `git worktree` of the pre-bump commit.

### `fs::file_move()` onto an existing directory nests the source inside it
Move a directory into place with `base::file.rename()` and check its return value, FALSE for a non-empty directory, a symlink or a file target.

### `normalizePath()` renames through a symlink and returns a missing path as it was
Make a path absolute with `file.path(normalizePath(dirname(x), mustWork = TRUE), basename(x))`, which keeps its name.

### `cffr::cff_create()` writes a CRAN DOI for any package that shares a name with a CRAN package
Drop the generated DOI (`x$doi <- NULL`) unless it is your own, and supply your own through `keys = list(doi = ...)`.

### `load_all()` runs every `.R` file at the top of a package's `data/` as a data script
Keep helper and ad hoc scripts out of `data/`: `load_all()` sources any `data/*.R` it finds there as package data.

### `ifelse()` with an all-NA test returns a logical vector, whatever `yes` and `no` are
Resolve NA before an `ifelse()` whose result must keep a type (`!is.na(x) & x`), or use `dplyr::if_else(..., missing = )`.

### `officer::body_replace_all_text()` misses a phrase that spans Word runs
Replace whole paragraphs, not phrases inside them.

### Fill an xlsx template through its sheet XML, not openxlsx's `saveWorkbook()`
Write the input cells into the sheet XML with xml2 and re-zip, so only the parts you edit change.

### Copy a live SQLite database with its `-wal`
Keep the pair only if both files' mtime and size held across the copy.

### jsonlite writes an empty name as the element's position
Write a JSON object with an empty key as text, not through `toJSON()`.

### Probing a TMB objective can break `vcov()` on the fit
Compute `vcov()` and `SE()` before probing a TMB objective, or save and restore `env$last.par.best` and `env$value.best`.

### Numeric routines that err at their edge, and `round()`
`besselI(x, nu, expon.scaled = TRUE)` returns 0 with no warning for large `x`.

### knitr and pandoc rewrite a caption: `fig.cap` is evaluated late, and `alt` copies it
Set `fig.alt` from a call, not from the caption's value.

### A test from n random resamples cannot report a p below 1/n, so a 0 is not "< 0.001"
Print a resampling p of 0 from n draws as `< 1/n`, or compute it as `(r + 1) / (n + 1)`, where r counts the draws at least as extreme as the data.

### `lme4::glmer()`'s default likelihood can be badly wrong when groups differ a lot and hold few rows
Refit a mixed count or binary model at `nAGQ = 25` before reading its AIC or slopes.

# Code Check — Shell
Tool-level traps in bash, sed, git and `gh`, and in the host toolchain those commands depend on.

*Index only: each rule's heading and first sentence. 30 rules no review has applied are left out; `/code-check` still lists them. The full text is soul's `conventions/code-check-shell.md`; read it before writing or reviewing code in its area. `/code-check` loads it in full.*

### Reading a file line-by-line drops the last line without a trailing newline
- `while IFS= read -r line; do ...; done < file` skips a final line that has no newline after it.

### Two bash 3.2 traps under `set -u`
Two traps: an empty array, and `BASH_SOURCE` after an imported function.

### Quoting
- Variables in double-quoted strings containing single quotes break if value has `'`

### A heredoc whose body contains its own delimiter ends early, and the rest runs as shell
Give an outer heredoc a delimiter its body cannot contain, or run the script from a file.

### Paths
- Hardcoded absolute paths (`/Users/<name>/...`) break for other users

### Diagnose env/PATH problems in the shell that actually runs, not the ambient one
- Get ground truth **before** forming any theory: `env -i HOME=$HOME TERM=$TERM bash -lc 'echo $PATH | tr ":" "\n" | nl'`.

### Parallel writers sharing one output file interleave mid-record
- `xargs -P N ... >> shared_file` (or any fan-out appending to one path) is safe only while each record fits in one `write()`.

### `mktemp` template needs enough X's, and a failed `mktemp` leaves an empty var
- BSD/macOS `mktemp -d -t <name>` requires the template to contain at least 3 `X`s (`XXXXXX` is the safe default).

### A `curl` in a parallel fan-out needs `--max-time`
- Without it, one hung connection pins a worker slot indefinitely.

### BSD vs GNU sed/grep portability (macOS hits this constantly)
- macOS ships BSD `sed`/`grep`.

### On this Mac `stat` and `date` are GNU, so the same flag letter means something else
Prefer a flavour-free form (`find -newermt`, `python3`), or call the binary by absolute path.

### `gh` CLI
- **`gh pr create` resolves branch from CWD, not `--repo`**.

### A destructive setup and its undo must not share one timeout-able command
Never chain a destructive setup and its undo (`git stash && slow && git stash pop`) in one timeout-able command.

### `git checkout <path>` restores from the index, not from HEAD
After a `git add`, `git checkout <path>` reinstates the broken *staged* copy, so the "fix" reproduces the failure.

### Git plumbing calls whose default answers a different question
Pass the flag that names the question you mean.

### A value validated with one numeric grammar and consumed with another
Normalise a numeric string once (digits only and at most 9 of them, then `x=$((10#$x))`, then a bounded range).

### A `pgrep -f` waiter matches a waiter's command line, so it never exits
Wait on a PID with `while ps -p "$PID" >/dev/null 2>&1; do sleep 30; done`, never `pgrep -f "job"`.

### `timeout` is GNU coreutils — a portable deadline
An assertion around something that might hang can only pass or hang, never fail (`code-check.md`, "Restore the bug and prove the guard fires").

### `aws s3 cp` cannot tell a missing key from a missing bucket
Probe `s3api head-bucket` then `head-object`: only a 404 from a reachable bucket means absent, and a 403 is permissions.

### An S3 multipart ETag depends on the uploader's part size, so try every size that gives its part count
Verify an upload by comparing each object's ETag with its file, trying every part size that gives its part count.

### A verification command can be shadowed by a shell function or alias
- The shell loads the user's profile, so `diff`, `grep`, `ls` and `cat` may be wrappers, not the binary you assume.

### `pwd` keeps typed case; key on `env pwd -P`
Key on `env pwd -P`.

### A second `trap … EXIT` replaces the first
`trap` registers **one** handler per signal.

### A `git filter-repo` seed carries the source repo's tags, and a path sed misses the language's path constructor
Two traps from seeding one repo out of another's history (2026-09-02), both silent.

### `git check-ignore -v` prints the matching pattern, and its exit status is not a per-file verdict
`-v` reports the **last matching pattern**, negations included.

### Assert capabilities, not versions — a tool upgrade can remove one silently
A tool upgrade across the fleet can remove a capability without reporting failure.

### An Excel save driven by AppleScript can report success while the file keeps the old version
Read the saved file back from disk (readxl or openpyxl) before every commit, never the save's return.

### An amd64-only image needs `--platform`, and it works on your machine because it is cached
Pass `--platform` to `docker run` for an amd64-only image.

### `grep -c` prints the count AND exits 1 when it is zero
Write `n=$(grep -c …) || n=0`, never `|| echo 0` inside the substitution.

### A failed `git fetch` leaves the comparison you make next reading stale refs
`git fetch` and the check that follows it are two commands, and nothing links them.

### macOS `/usr/bin/awk` aborts when a regex meets a byte slice that cuts a multibyte character
Test a `substr()` slice with `==`, never with `~`, `match()` or `sub()`.

### macOS `sed` dies on an invalid byte, and GNU sed misparses it
Parse logs with `LC_ALL=C sed`: invalid UTF-8 exits 1 on macOS and misparses silently with GNU sed.

### A variable in a sed replacement is parsed, so its `\` and `&` are not literal
Never interpolate data into the replacement half of `sed "s#…#$var#"`: sed reads `\(` as `(` and `&` as the whole match.

### A failed `cd` lets every later command run in the directory you were already in
Write `cd "$D" || exit 1` (or `cd "$D" && …`), never `cd "$D"; …`.

### A skill's bash blocks run as separate calls, and its `$` + digits are replaced by its arguments
Open every block after the first with guards.

### An apostrophe in a `${VAR:?message}` inside double quotes is an unterminated quote
Keep apostrophes out of the message of a `"${VAR:?…}"` guard.

### An apostrophe in a comment inside a single-quoted program closes the program
Keep apostrophes out of comments inside an `awk '…'`, `sed '…'` or `python3 -c '…'` program in a script.

### A `git push` can land and still report failure, so confirm the ref rather than the exit code
After a rejected push, read the remote ref first: `git fetch -q origin && git merge-base --is-ancestor HEAD origin/<branch>`.

### Over Tailscale SSH to a Mac, `ssh` exits 0 whatever the remote command returned
Test what `ssh <mac-host> cmd` prints over Tailscale SSH, never its exit status.

### awk `==` compares version strings as numbers, so `1.1` matches `1.10`
Compare a field to a version as strings, `($i "") == (v "")`.

### `gh api` prints an HTTP error's body on stdout and exits 1, ignoring `--jq`
Branch on `gh api`'s exit status before reading its output.

### Put cleanup on the EXIT trap, not RETURN: a shell killed by a signal never runs RETURN
Clean up temp files and worktrees in one EXIT handler that reads globals.

### `git worktree prune` deregisters every missing worktree in the repo, not only yours
Remove only your own registration: `git worktree remove --force "$wt"`, and on failure delete only its admin dir.

### `for x in $(cmd | grep … || true)` hides a failing `cmd`
Assign the command on its own line under `set -e` (`out=$(cmd)`), then filter `out` with `|| true`.

### A sed/awk range can run to EOF
Never pipe a `sed`/`awk` range extract into an interpreter.

### `a && b || c` runs `c` when any step before the `||` fails
Give each setup step its own `|| exit 1` and branch with `if`.

### An Actions `run:` step with no `shell:` has no `pipefail`
Set `defaults: run: shell: bash` on the job, since a Linux step with no `shell:` runs `bash -e {0}`.

### `git mv -k` on an untracked file exits 0 and moves nothing
Rename an untracked file with `mv` and a tracked one with `git mv` without `-k`, then check the new path exists.

### `pipefail` fails `cmd | head -N | grep -q` on SIGPIPE
Capture the output first (`out=$(cmd 2>&1)`) and test the variable, or run the probe without `pipefail`.

### A list read page by page repeats an item when the list grows between pages
Drop repeats (`awk '!seen[$1]++'`) before anything counts the list or refuses a repeat.

### An `ssh` inside a remote command whose script arrives on stdin reads that script
Pass `-n` to every `ssh` that runs before `bash -s` in a remote command, or the inner `ssh` takes the piped script.

# Code Check Conventions
Structured checklist for reviewing diffs before commit.

*Index only: each rule's heading and first sentence. 4 rules no review has applied are left out; `/code-check` still lists them. The full text is soul's `conventions/code-check.md`; read it before writing or reviewing code in its area. `/code-check` loads it in full.*

## Mechanisms
Fourteen shapes that keep producing bugs.

### A guard that fails toward pass
A check decides whether to do something consequential — cut a tag, run a migration, report a sweep clean.

### A fixture that cannot reach the failure mode
Hand-picked fixtures test the cases you thought of.

### A proxy is not the property
A condition that stands in for the thing you actually want.

### Verification that reads its own output
A check whose reference was produced by the thing it checks cannot disagree with it.

### A guard's scope, escape hatches, and remedies
Every guard grows the things that silently disable it.

### A fix lands in one of two callers that share a harness
Two entry points over one library, two workflows over one action, two scripts sourcing one shell lib.

### Restore the bug and prove the guard fires
A test that stays green against the code it was written to reject is decoration, and reading it will not tell you.

### A shared working tree, and what generators leave in it
A working tree has one checked-out branch.

### A wrapper's exit is not the work
A wrapper reports its own exit.

### Zero-length, empty, and unset are three different things
`paste0(character(0), "x")` is `"x"` — one phantom row from an empty frame.

### The probe is broken before the world is
When an ad-hoc probe reports that long-shipped code is broken, the prior belongs on the probe.

### Written data outlives the fix
Changing the writer changes nothing already written.

### Serialization loses meaning silently
Set `na=` and `null=` explicitly on every writer.

### One fact derived twice
A count taken from one artifact and the things counted produced from another, with a guard comparing the two.

## Rules that stand alone
General, and not an instance of a mechanism above.

### Do not edit files a long test run is reading
- `devtools::test()` (and most runners) load each test file **when they reach it**, not at launch.

### Test the cold/create path of idempotent code, not just the warm no-op
- Idempotent provisioning has a **cold** path that creates and a **warm** path that finds the artifact present and skips.

### Do not write to an artifact a human is testing on
- Handing someone a deployed thing to test (a synced project, a staging database, a preview build) and then pushing changes into it makes two writers for one artifact.

### Percent-encode a URL at construction, not at consumption
- A URL built by string-concatenation from filenames inherits whatever those filenames contain.

### A preview flag is only safe if it previews
- `--dry-run`, `DRY=1`, `--plan` conventionally mean "show me what would happen".

### Bare `y`, `n`, `on`, `off`, `yes`, `no` are booleans in YAML 1.1
- The YAML 1.1 core schema resolves `y`, `Y`, `n`, `N`, `yes`, `no`, `on`, `off`, `true`, `false` (and their case variants) to **booleans**.

### Documentation Staleness
- Moving/renaming scripts: update CLAUDE.md, READMEs, usage comments

### An ordered dispatch makes severity ordering load-bearing, and nothing enforces it
A `CASE`, an `if/elif` chain, or any first-match dispatch that reports a *verdict* carries an unwritten invariant: every serious arm precedes every advisory one.

### A link to a repo-hosted artifact must be *tracked*, not merely present
When the published site **is** the repository (Pages serving `docs/`, or a `raw.githubusercontent.com` URL), "does this file exist" is the wrong predicate.

### An assertion that matches an interpolated value cannot see the claim around it
`expect_error(f(x), "some_column")` looks like it pins the guard.

### A pluralisation marker takes the quantity of whatever was substituted last
`cli`'s `{?a/b}` reads the most recent quantity in the string, and **any** substitution resets it, even a length-1 one the marker is not about.

## Security

### Process Visibility
- Secrets passed as command-line args are visible in `ps aux`

### Secrets in Committed Files
- `.tfvars` must be gitignored (contains tokens, passwords)

### Firewall Defaults
- `0.0.0.0/0` for SSH is world-open — document if intentional

### Credentials
- Passwords with special chars (`'`, `"`, `$`, `!`) break naive shell quoting

### Gitleaks pre-commit hook
Configuration patterns and false-positive handling for the `gitleaks` pre-commit hook:

### "Public bucket" ≠ listable: GetObject vs ListBucket
- A bucket policy granting only `s3:GetObject` on `bucket/*` makes exact-key fetches public but NOT listing.

## Spreadsheets and PDFs

### A `"<>"` criterion counts a formula's `""` as filled
Over a column of formulas, write "has a value" as `"?*"`, never `"<>"`: LibreOffice counts a formula returning `""` as non-empty under `"<>"`.

### Verify PDF links from the annotations, not the extracted text
`pdftotext` returns anchor text, not the href.

### Extracted PDF text carries corrupted glyphs, and a tolerant parser turns them into wrong numbers
Never strip non-digits to clean a number extracted from PDF text.

### Merge PDFs with `qpdf`, and check the merged file
Merge with `qpdf --empty --pages a.pdf b.pdf -- out.pdf`, not `pdfunite`, and run `qpdf --check` on the result.


# NGE Feature Workflow

For non-trivial issue-driven work, follow this checklist. Each step exists for a reason — skipping leads to rework, broken builds, and avoidable bugs that we've hit repeatedly.

## The Sequence

1. **Start with `/planning-init <N>`** — given an issue number, enters plan mode for codebase exploration, presents a phase breakdown for user approval, then scaffolds branch + PWF baseline with the approved phases. One command replaces the manual issue → explore → plan → branch → scaffold dance.
2. **Write robust tests first** — failing tests that reproduce the issue or document the new behavior. Tests are the contract; they fail until the work makes them pass.
3. **Name with intent** — functions, parameters, internal helpers carry the naming style of the package they live in. Look at existing exports as the guide; consistency over cleverness. For files rather than functions — shell scripts and operational R scripts under `scripts/` or `data-raw/` — the standard is the `noun_verb-detail` pattern in `newgraph.md`, noun first.
4. **Examples that run** — every exported function gets a runnable `@examples` block. Pkgdown renders them; CI executes them. An example that doesn't run is documentation rot.
5. **Code-check before it merges** — `/code-check` on the staged diff before each commit, or `/code-check branch` once over the branch before the PR ("When to Skip" below). Catches what tests miss: edge cases, hard-coded paths, unguarded variables, security issues.
6. **Atomic commits** — each commit bundles code change + checkbox flip in `task_plan.md`. The diff and the progress live in the same commit, a tick or review file with no code riding in the next one; `git log -- planning/` tells the full story.
7. **`/planning-archive` when complete** — moves PWF to `archive/YYYY-MM-issue-N-slug/`, creates a fresh `active/`. Then `/gh-pr-push` opens the PR; `/gh-pr-merge` handles the release bookkeeping.

## Where the checkpoints are not

Step 1's plan approval is the authorization for every step after it. Run steps 2–7
through to the **open PR** without stopping to report between phases — the merge in
step 7 is outside the mandate unless the instruction includes it; put the decisions that
genuinely change what gets built at the plan gate, batched, with a recommendation
first; report once when the PR is open. The rule, its boundary (before a plan
exists, a question wants an answer) and its exceptions are `agent-operations.md` §4.

## Re-read origin before you open the PR, not just before you cut the branch

Verifying local is current with origin (`code-check-shell.md`, "Before you *cut* a
branch") protects the branch point. It
says nothing about the build window, which is where a parallel session lands, and both
sessions' pre-flight checks pass.

Before opening a PR, and again before merging:

```bash
git fetch -q origin
git log --oneline HEAD..origin/main          # what landed while you worked
git diff origin/main -- DESCRIPTION NEWS.md  # a NEWS bullet you did not write
```

**A release you did not make is the tell**, and usually the only one — the tree is
clean, the branch is healthy, and nothing in git hints that someone solved your problem
an hour ago.

On a collision, do not resolve conflicts file by file. The merge conflict hides the
useful question, which is *which body of work survives*. Ask, then re-land the delta on
top of what shipped; two independent attempts at one problem are usually complementary
rather than redundant, and a mechanical resolution keeps whichever half git preferred.

When main only moved under you, with other work and no duplicate, bring it in with
`git merge origin/main`, not a rebase: `progress.md` and the archive README cite the
branch's commit SHAs, and a rebase rewrites every one they name (2026-10-12).

When a merge replaces an earlier, unpushed one that you resolved by hand, compare every file,
not only the conflicted ones: read `git diff <old resolution> <new merge>` beside
`git diff <old base> <new base>`, since a change only in the first can be a hand fix the new
merge lost.

## Re-read the issue body before the baseline

Re-fetch it and diff against the copy you planned from. An edit made during plan mode
is invisible to a plan built on the first read: in stac_airphoto_bc#47 the body gained
two requirements that way, caught only by the plan review after three phases had landed.

## An issue number you did not file yet is somebody else's

GitHub allocates one sequence across issues **and** PRs, on creation. So a number
written down before the issue exists — a branch name, a code comment, a config header,
a commit trailer — is a reservation nobody honours, and in an active repo it will
eventually name a real issue about something else entirely.

That is the expensive direction. A number pointing at *nothing* is obvious; a number
pointing at a **stranger's issue** resolves, renders as a link, and reads as provenance.
Nothing downstream checks that the issue it names has anything to do with the code
beside it.

- **Cite an issue only after it exists.** If the work has no issue and does not warrant
  one, write no number: a comment that explains itself is better than a wrong pointer.
- **Before merging, resolve every issue number the branch introduces** and check the
  title is about this work — one call, and it is the only thing that separates a good
  citation from a plausible one:

  ```bash
  git diff --stat origin/main...HEAD >/dev/null   # three-dot: the branch's own changes
  git diff origin/main...HEAD | grep -oE '(^\+.*)(rtj|rfp|gq|soul|link)#[0-9]+' \
    | grep -oE '[a-z_]+#[0-9]+' | sort -u
  # then, per hit:
  gh issue view <N> --repo NewGraphEnvironment/<repo> --json title -q .title
  ```

- **Name the branch for the work when there is no issue** (`<client>-<area>-<year>`), and
  rename it once one exists — `git branch -m` before the first push costs nothing.

Sibling of the section above: both are parallel sessions moving underneath work that
looked settled when it started.

## The version lives in one place

Do not restate the current version in `README.md` or `CLAUDE.md` prose. A version
string typed into prose drifts from the moment it is written — the release step
maintains `DESCRIPTION` and `NEWS.md`, and one report repo's
`CLAUDE.md` was found eight minor versions behind, its `README.md` one behind, with both
canonical files correct. Link to `NEWS.md` instead. Where a claim genuinely must stay in
prose, `/gh-pr-merge` step 7 greps for the previous version string outside the two
canonical files and updates the prose restatements it finds, reporting each.

## When to Skip

The skip covers the **workflow**, never the **review**. Two questions, answered separately:

- **PWF, branch, archive: decided by size.** For one-line fixes, version-bump-only PRs, or
  small documentation edits, the scaffolding is overhead. Use judgment. The threshold is
  roughly: **multi-step issue, multi-file change, or anything that requires scoping** →
  use the workflow.
- **`/code-check`: not decided by size.** Every change to something that runs or is
  loaded as instructions (code, a script, a skill, a convention, config) is reviewed
  before it merges, however short it is. For a lone commit that means before the commit.
  On a PWF branch it means once over the branch's diff (`/code-check branch`), with the
  same three-round floor. Size does not predict whether a review finds something; where
  the change lands does, and a one-line edit to something every repo loads is still a
  one-line edit to something every repo loads.

Three things are exempt, each for a stated reason:

- **Whitespace, and spelling inside a single word.** Changing a word changes what a rule
  says, and one batch's wrong claims each read correctly on their own.
- **Commits a skill writes itself and gates mechanically**: `/gh-pr-merge`'s release
  bookkeeping, CLAUDE.md syncs, `CITATION.cff` refreshes.
- **Unattended skills' capture commits**: `/compact-prep` step 2's, which can carry code,
  and `/claude-memory-audit`'s `CLAUDE.md` and `research/` writes. Not covered, as each
  reaches one repo; a soul `skills/` commit on `main` is the open exception. Convention
  appends get one reviewer instead, held on a finding.

The review is the cheap half. Scaffolding costs a plan, a branch and an archive; a review
costs a few reviewer agents, and its three-round floor stays, because small edits are
exactly where its findings have come from.

## Skills That Slot In

- `/planning-init <N>` — start
- `/planning-update` — sync checkboxes mid-session
- `/code-check` — before each commit, or once over the branch (`/code-check branch`)
- `/planning-archive` — when issue closes
- `/gh-pr-push` — open the PR
- `/gh-pr-merge` — merge with release bookkeeping

## Issue bodies get edited, not appended

When work changes what an issue should say, **edit the body**. Don't add a
comment that corrects it, and retitle when the scope moves.

**Why:** an issue is read as a spec by whoever picks it up. A body saying one
thing with a comment three screens down saying the opposite costs the reader the
reconciliation, every time.

**How to apply:** `gh issue view N --json body -q .body` into a file, revise,
`gh issue edit N --body-file`. Name what changed and why when the correction is
load-bearing — the goal is a body that reads correctly top to bottom, not an
erasure of history (a public scrub names neither, below). Comments are for genuine commentary: a merge notice, a
cross-repo pointer, a question. Applies to PR bodies too. Commit messages are
immutable history and are never rewritten this way.

**The failure mode that keeps recurring: research findings feel like
commentary.** They are not — they are the spec. If a finding changes what
someone would *build*, it belongs in the body, with the durable version in
`research/` and the body linking to it. What `research/` holds, how a file is
named and what its header carries is `planning.md`, "`research/` — what is
known, outliving the issue that found it".

**Bodies drift at the moment work finishes, not while it is in flight.** Four
instances in a single day of rfp work, all of the same shape — the code learned
something and the issue did not:

| drift | what a reader saw |
|---|---|
| premise disproved by measurement | an issue arguing for a fix that was no longer needed |
| a conclusion asserted in the body but never landed in code | body and tree contradicting each other |
| the shape of the work moved during exploration | a spec describing a design nobody built |
| a decision made and shipped, body still listing options A–D | "decision needed" on a decision a year old |

Vigilance does not catch this, because the drift happens exactly when attention
moves to the merge. `/gh-pr-merge` reconciles at that moment — see its step 3b.

## Work owed between two open issues stays in both bodies

A task whichever PR merges second must do stays in both issue bodies until it is done, and
the merge that does it ticks both copies. Never write "moved to #M": a move bets on a merge
order nobody has decided. `/gh-pr-merge` 3b re-reads the other issue before writing a pointer to it.

## Public-repo text describes the package, and points nowhere private

In a public repo, issues, PRs, comments, commit messages, NEWS and roxygen describe
behaviour **in terms of the package's own inputs and conditions**. Our machines, tunnels,
ports, local env files and private repos stay out, with the two exceptions below. Check
where the text lands before you draft it, naming the destination: with no argument, `gh`
reports the repo the session stands in, which reads private when you file from a private
repo into a public one. A `pre-public` repo (`.claude/visibility`) is held to it from its
first commit.

```bash
gh repo view <owner>/<repo> --json nameWithOwner,visibility --jq '"\(.nameWithOwner): \(.visibility)"'
```

**Why:** a public package is a tool for anyone who installs it. "On our dev box the
tunnel on port N is down" tells an outside reader nothing about the package, and it
publishes our setup. A link to a private repo 404s outside the organisation, and names
internal work.

**How to apply:**

- **Restate an infrastructure-only repro as its general condition.** "Credentials are
  set and the server is unreachable, so the test errors instead of skipping" is the bug.
  Which host it happened on is not. Propose a general mechanism, such as gating on a
  reachable connection, not a workaround for one setup.
- **Host names, tunnels, ports and local env files** (`~/.Renviron` and its like) stay in
  private repos or machine-local notes. A public repo's `planning/` is committed, so it
  is public too. One exception: where the machine is the subject of a measurement, such
  as a benchmark between hosts or a run log named for the host that produced it, its
  label stays. The setup around it still goes.
- **No links to private repos, and no `owner/private-repo#N`, not even as provenance.**
  Describe the dependency in words, or leave it out. `soul` and `logic` may be named bare in
  prose (the owner, 2026-12-16).
- **One exception: the R&D tracking cross-reference.** `/gh-pr-push` writes it into PR
  bodies, resolved from the tracking issues' titles. It stays: it is deliberate claim
  tagging, and the only private pointer this rule allows.
- **Say what is built and where it goes, never why work is kept private or when it opens:**
  licence questions about others' data, those reasons and plans to open it stay in private records.
- **Name the work, not a campaign** ("habitat map", not "publish").
- **Write about another project's work as its maintainer would read it:** what we do with it,
  never a review of their licence or choices.
- **A scrub's public trace is neutral:** its commit, PR, issue, NEWS and `planning/` describe
  the change ("tighten descriptions"), never what was removed or why.
- **A scrub covers the surfaces you were editing; re-grep the others before merging.** The
  issue body is drafted at plan time and the code later, so scrubbing the tree and the PR
  body leaves the body untouched. `/gh-pr-merge` step 3b is the moment to grep it, then
  read it for the bare names a grep misses. It also refuses a branch whose diff adds a
  private repo's URL, `name#N` or, for the names on its bare list, the bare name to tracked
  files (`private_refs.sh`).
- **A leaked body is recreated, not edited: GitHub shows its edit history to anyone.** A fresh
  issue with no discussion is deleted (`gh issue delete`, admin) and refiled clean, the private
  side in a private-repo issue. Where the number must stay, edit it, then delete each older
  revision in the web UI (the "edited" menu); the API cannot. GraphQL `userContentEdits` lists
  the revisions. A leaked title stays in its `RenamedTitleEvent`, so only deleting the issue
  removes it. A private repo flipping public meets this for every body at once, before the flip.
- **A public repo's `CLAUDE.md` is contributor text, and it is still public.** Package-level
  setup, such as which env vars the connection helper reads and how live tests skip, stays.
  Our host topology does not: which machine runs what, cross-host ssh recipes, tunnel ports.
  Write those as a generic example, or keep them in machine-local memory. The
  conventions synced below the marker are generated, so fix a private reference in them
  at their source, never in place; soul's `check_public_render.sh` fails on one there.

This is the public-repo half of the rule that keeps project and client identifiers out of
public text. Both apply wherever the destination is public, whichever repo the session is
running in.

*52 lines of evidence for the rules above are in `conventions/feature-workflow.md`.*


# LLM Behavioral Guidelines

<!-- Source: https://github.com/forrestchang/andrej-karpathy-skills/main/CLAUDE.md -->
<!-- Last synced: 2026-02-06 -->
<!-- These principles are hardcoded locally. We do not curl at deploy time. -->
<!-- Periodically check the source for meaningful updates. -->
<!-- Only the upstream guidelines live here. NGE's own operating rules, once sections 5-8 of this file, are in agent-operations.md. -->

Behavioral guidelines to reduce common LLM coding mistakes. Merge with project-specific instructions as needed.

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.

# Planning Conventions
How Claude manages structured planning for complex tasks using planning-with-files (PWF).

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/planning.md`; read a rule's section there before you act on it.*

## When to Plan
Use PWF when a task has multiple phases, requires research, or involves more than ~5 tool calls.

## The Workflow
Explore read-only, write the plan into `planning/active/` as `task_plan.md`, `findings.md` and `progress.md`, spawn a `Plan` agent to review it without waiting on it, commit the baseline, then work in atomic commits, `/code-check` before each lands, and `/planning-archive` at the end.

## The archive README is the measurement record
Where the work produced measurements, give the archive README a `## Measurement` section (numbers with units, and what changed because of them) and an `## Evidence` section (a log prefix, never a file list), and keep the wrong turns.

## `research/` — what is known, outliving the issue that found it
Put what is now known, a settled finding that outlives its issue, in `research/<topic>.md`.

### One topic file, revised in place — git is the version record
`research/<topic>.md`, noun-first, **no date in the filename**.

### The header is the provenance, in prose
Give a research file one provenance line under its H1, in prose: when it was last verified, what produced it, and which issues it came from and spawned.

### The directory carries a README
An index: one row per file, what it covers — rfp's is the model.

### R packages and public repos
`research/` is top-level and excluded from the tarball: `^research$` in `.Rbuildignore` (`code-check-r.md`, "`R CMD build` ships every top-level directory not in `.Rbuildignore`").

## Atomic Commits (Critical)
A commit that completes a planned task carries its code and its checkbox flip in `task_plan.md`, so `git log -- planning/` tells the full story.

## File Formats

### task_plan.md
Phases with checkboxes.

### findings.md
Append-only research log.

### progress.md
One entry per phase, with commit references.

## The Reboot Test
Before a long wait, a compaction or a machine switch, check that the planning files alone say where you are, where you are going, the goal, what you learned and what you did, and commit them.

## Directory Structure
Keep `planning/active/` tracked, never gitignored (`git check-ignore -v planning/active/task_plan.md` prints nothing), with completed work under `planning/archive/YYYY-MM-issue-N-slug/`.

## When Something Keeps Failing
Before a second attempt, name the failure class: re-run unchanged only a transient failure, change the inputs or the approach for a deterministic one, and escalate a clamped session or a rate limit at once.

### Log the errors that cost a retry
An error that took more than one attempt to get past goes in `findings.md`, so one task does not hit the same wall twice:

## Skills

# Provenance
How an output says what made it and what came out, and how a rebuild is judged against it.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/provenance.md`; read a rule's section there before you act on it.*

### One receipt per output, in one shape: output, recipe, result, context
Once the receipt writer for its language ships (rule 4), write one `receipt.json` per output, replacing a `manifest.json` or `provenance.json` when the writer is next touched; until then, write the repo's current format and map its names (rule 10).

### Keep what changes on every rebuild out of the output's bytes
Write time, host and run id beside an output, never inside it, and pin what a format would stamp (GeoPackage `last_change`, layer order), so one recipe writes the same bytes: in new outputs, and in a writer when it is next touched.

### A recipe identity and a result identity; the machine is context
Hash code, config, seed and each input's **recipe** identity into one recipe hash (a receipt's `recipe_id`); never fold an input's result into it, and never let the host or toolchain into either identity, nor the host into a record that is published.

### crate holds the contract; each language implements it once against its test vectors
Write receipts through crate's contract (schema, RFC 8785 `recipe_id`, table fingerprint, test vectors): R packages call `crt_receipt_write()`, Python `stacs.receipt`, and any other writer passes the same vectors.

### Compare two records to one of three verdicts, and name the side that differed
Compare a rebuild with its reference copy and report `identical` (same recipe, same result), `equivalent` (same recipe, result within the declared tolerance) or `different` (another recipe, or past the tolerance), naming which of recipe or result differed and where.

### Declare tolerances per output, beside the code that writes it
State each output's tolerance where its writer lives: exact for a table of counts, a rounding for a floating sum, a declared spread or an invariant ("the same pick and region") for a model fitted with random draws.

### A published output keeps its result and record as the reference copy
Keep what is published, its bytes and its record, as the reference copy in the bucket; anything not published is rebuilt from its recipe and compared to that copy, never assumed equal.

### Read a record to report a difference; refuse only on integrity or same-operation parity
Read a provenance record to **report** what differs; refuse on one only when bytes received differ from what the sender listed, two parties in one operation must hold the same bytes now, or the record is older than its input.

### A per-field register says what a difference in each field does
Keep a register, one row per record field, saying whether a difference refuses, warns or is recorded, make it the comparison's input rather than a description of it, and test it with two records that differ in one field each.

### Map existing names to the shared keys and to STAC's; converge forward-only
Map each existing field name to its key in the receipt and, on a catalogue, to STAC's own (`file:checksum`, `file:size`, `processing:software`, `processing:datetime`), and rename only when the writer moves to a receipt (rule 1).

# Python Conventions
How New Graph Environment repos declare and run Python, the sibling of `r-packages.md`.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/python.md`; read a rule's section there before you act on it.*

### Declare dependencies in `pyproject.toml` and commit `uv.lock`
A repo whose Python is a package, or whose scripts import a shared module of the repo's own, declares its dependencies in `pyproject.toml`, commits the `uv.lock` that `uv lock` writes, runs through `uv run`, and adds no `environment.yml`.

### A loose script carries its dependencies inline
A standalone script that imports no module of the repo's own declares its third-party imports in PEP 723 inline metadata and runs with `uv run --script`; one that imports only the standard library needs none.

### A script run unattended, or holding a credential, commits its lock
A script that names a third-party package, and that a schedule or workflow runs or that reads a key or token itself, commits the `<script>.lock` that `uv lock --script <script>` writes.

### Two exceptions, each named in the repo's `CLAUDE.md`
Conda stays where a conda-forge binary that has no wheel is load-bearing, and PyQGIS scripts declare nothing, because QGIS's own interpreter runs them.

### Never `conda run -n` an environment the repo does not declare
A script that runs `conda run -n <env>` against an environment declared in no file of its own repo cannot run from a fresh clone, so declare the dependencies here instead.

# Writing a README
A README tells a stranger what a package is, why it is worth their time, and how to try it, in that order and in the fewest words that stay true.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/readme.md`; read a rule's section there before you act on it.*

### Open with what the package is and why it is valuable, not with a list of features
Open with one to three sentences on what the package is, what data it works on, and why that is valuable, naming the conservation or restoration decision it informs where there is one.

### Write the tagline, the description field, the GitHub About and the opening together
Change the README tagline, the DESCRIPTION `Title` (or pyproject `description`) and the GitHub About text together so they say the same thing, and keep the `Description` field and the README opening in step.

### Show a little code and its real output, a figure of real output, or both
Show the package working instead of listing what it can do: a figure of real output where it is spatial or visual, a short example with its real printed output, or both.

### Describe nothing that is not fully built
Leave out every capability that has not shipped, including partly built ones and those framed as a target, a next iteration or a roadmap; add each one when it ships.

### Check each claim against the code path a run takes
Before publishing a README sentence, find the code path a real run takes for it, and check that each "every", "each", "both" or plural holds for every member of its set.

### Sections run in a fixed order
Order a README as: name, hex sticker, a lifecycle badge while unstable, and tagline; the opening; the figure; Installation; the example; Learn more; Ecosystem; Data and methods it builds on; Citation, License and NOTICE.

### State development status with a lifecycle badge, not a warning in the prose
Mark an unstable installable package with a lifecycle badge under the title, and after the install command say that functions change between releases, link NEWS, and show how to pin one.

### A README figure of output is made by committed code
Make every README figure of the package's output from a committed script that runs on real data, check it at its published width, give it alt text and a short caption saying what it shows, and style a map through gq.

### Leave out what another file already keeps
Leave out roadmaps, changelogs, function tables, version strings in prose, counts of published things, and internal hosts or private repos, because each is kept elsewhere and goes stale in a README.

# Writing for the Reader
Anything an outside reader sees answers their questions in their order and carries nothing that served only its authors.

*Index only: each rule's heading and first sentence. The full text is soul's `conventions/writing.md`; read a rule's section there before you act on it.*

### Headings are the reader's questions, in the order they ask them
Make each heading a question the reader brings, in their order, within any sections a report template fixes; in a data product's article, limits and validation go last.

### Open with the answer
State the finding, with its numbers, in a sentence or two before any method, so a reader who stops there has the right answer.

### Orient the reader in one sentence per place
Place each site by the river it joins and the nearest town with a compass direction, checked against the Freshwater Atlas, on regional maps with keymaps.

### Write each article to stand alone
Describe each method, bar and comparison on its own terms, never by a sibling article, and carry the sentence the reader needs rather than the sibling's figure or paragraph.

### Organize several articles as hubs and spokes
When a package has more than one article, answer each question briefly in a hub, link it to the spoke with the full story, and link the spoke back.

### A number says what it is of, in the sentence that carries it
Write a difference of two shares in percentage points, and a transformed value as what it means.

### Each section, bullet and caption reads alone
Restate in a few words what a passage depends on, since a reader arrives from a link.

### Define a term in its own place, before it is used
Give a term the article depends on its own short section before its first use, with its rule, why it exists, and how many cases fall each way.

### Prefer a plain phrase to a term
Name a quantity by what it does for the reader ("the score; lower is better"), and keep a term only if the article reuses it, giving it its own place.

### Species common names in lower case
Write chinook salmon, coho and steelhead in lower case in prose and captions: it is our house style.

### Choose the form that lands with the reader
Pick a sentence, table, figure or map by which tells the reader the story fastest, judged by its effect on the reader, not a preference for prose.

### A sentence beside a table says what it shows, never what it holds
Say the pattern beside a figure or table and leave its values to it: a restated value is read twice, and one the table lacks has no source on the page.

### A caption names every mark the figure draws
When a figure gains a mark, its caption gains a phrase, or the new mark reads as one the caption already names.

### Define, read and cite every statistic you name
At the table that carries a statistic, say what it compares, how to read its values and its source, with a published rating scale where one exists.

### Cut what serves the authors
Remove what the authors needed and the reader does not: parity with superseded products, paths to internal research, and how a decision was reached.

### State a weakness as what the product does, not what the reader should do
Describe each weakness in one sentence about what the product does, with no advice on working around it beyond the product's own rule.

### State each claim by the code's definition
Describe a set the code defines by that definition, never by its best-known member or a proxy, or the sentence and its guard cover the proxy, not the set.

### State the version a claim holds from, and link code at its tag
State the version a claim about software holds from ("since link 0.81.0") and the build a result came from, and link code at a release tag, not `main`.

### Check that each guard covers the set its sentence names
Guard each claim over the whole set its sentence names, at the precision written, and re-read the guard whenever the sentence moves or is reworded.

### When explaining a decision, list every check and the way it points
Count the checks from the data, not the conclusion, give each its direction, and call a choice the evidence did not make a decision.

### Name, link and cite the software
Cite each package inline at first mention, ours included, data to its publisher and each claim to its page, from one `.bib` of Zotero entries and `citation()`.

### Measure the simplification
Report word and line counts before and after a rewrite, against the forecast, and name what set the floor.

### Lead with what the product does and why it matters
Open every public piece with what the product does for the reader and why it matters, before anything about how it was made.

### Write shared work as one team, and fence nothing off
Where work is shared outside the organisation, write "we" as everyone doing it, say who does what once, and state needs and offers without assigning any part of the work.

### Let visuals carry the story where they land better
Put the story in a map, figure or table when the reader takes it in faster than from prose, and keep the prose to what the visual cannot say.

### Show one case before the statistic that counts cases
Show an effect in one case, a figure or worked example, before the table counting how often it happens, and say in its lead-in why the count matters.

### Review a rendered article where the reader will read it
Offer the rendered page in a form that opens on a phone, before the merge, without being asked.

### Cut any number or caveat that does not change what the reader understands
Drop a number, a precision or a caveat that leaves the reader's understanding where it was: detail the reader does not need walls them off.
