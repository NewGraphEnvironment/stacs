"""Register a published catalogue into pgstac, and prove it arrived.

Registering is upsert only, collection before items, and deletes nothing. The one thing
here that deletes is `remove`, which takes named items out of one collection (below).
`pgstac.items.collection` is `ON DELETE CASCADE`: dropping a collection row destroys every
item in it, which is how a delete-then-load once took a catalogue offline. A load that
fails here leaves the previous rows serving: an upsert never removes one.

The one exception is pgstac's, not ours: a queryables load replaces every row of the name
that the collection is served, including a global or shared one. It is made only for a
queryable served differently from its declaration, never for one already served as
declared, and another collection's queryable it changed fails the run.

Writes go over ssh to the STAC host, which runs `pypgstac` there: the database
password never leaves the host, and a STAC API without the transaction extension cannot
be written through anyway. Each load first asks the host's connection which database it
reached, and refuses anything but the one named. The host, database, environment file and launcher are all the
caller's (`Transport`); nothing here names a deployment.

Modes:

- `verify`: compare every published body with what the API serves and report missing,
  changed and orphaned items and the collection's state. Writes nothing.
- `drift`: register what the API is missing or serves with a different body. Stateless:
  it asks the API what it has, so a skipped run is picked up by the next one.
- `all`: register every published item.
- `ids`: register exactly the ids in a file.

`remove` is separate from the modes: it takes the items named in a file out of the API,
once the published collection no longer links them. It never removes "whatever is
orphaned", and never a collection row.
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from stacs import receipt
from stacs.catalogue import (_read_url, collection_item_links, fetch_bodies, fetch_key,
                             published_digests, resolve_href)
from stacs.queryables import (QueryablesError, fragment_digest, parse_queryables,
                              queryables_diff, queryables_document)
from stacs.validate import audit_items, parse_asset_keys
from stacs.verify import (PAGE_SIZE, bodies_registered, bodies_serving, collection_state,
                          collections_listed, content_diff, ids_registered,
                          items_serving,
                          queryables_served)

MODES = ("verify", "drift", "all", "ids")

# The remote script's last act: `STACS_LOADED <n> <kind> <db>`. `load` requires this exact
# line on stdout, naming the database the host's connection reached, so a remote shell
# that exits 0 without loading -- whatever the reason -- reads as a failure, and so does
# a load into any database but `Transport.db`.
LOADED_MARK = "STACS_LOADED"

# Asked of the database through the caller's own pypgstac launcher. pypgstac's CLI is a
# `fire` class that keeps its connection as `_db` (0.9.6 to 0.10.0), and fire resolves a
# private member like any other, so this opens the connection the load opens.
_DB_QUERY = "SELECT current_database()"

# The removal statement travels as one argument of the host's launcher, and Linux caps a
# single argument at 128 KiB. Refused here rather than failing there as "Argument list too
# long"; the list is not split, because one statement is what makes it all or nothing.
_REMOVE_SQL_MAX = 100_000

# Interpolated into a remote shell, so restricted rather than quoted alone.
_DB_NAME = re.compile(r"[A-Za-z0-9_]+")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class RegisterError(Exception):
    """A refusal. Raised before anything is written wherever the check allows."""


@dataclass
class Transport:
    """How to reach pgstac: ssh to `host`, then `pypgstac` there.

    Every value is the caller's. `password_env` is the NAME of a variable the host's
    environment (usually `env_file`) defines, never a password: the remote script is
    an ssh argument, and argv is visible in `ps` on both ends.
    """
    host: str
    db: str
    env_file: str | None = None
    workdir: str | None = None
    path_prepend: str | None = None
    pg_host: str | None = None
    pg_port: int | None = None
    pg_user: str | None = None
    password_env: str | None = None
    pypgstac: list[str] = field(default_factory=lambda: ["pypgstac"])

    def check(self) -> None:
        # Types first: a value from a config file can be anything TOML can say.
        for name in ("host", "db"):
            if not isinstance(getattr(self, name), str):
                raise RegisterError(f"{name} must be a string, got {getattr(self, name)!r}")
        for name in ("env_file", "workdir", "path_prepend", "pg_host", "pg_user",
                     "password_env"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise RegisterError(f"{name} must be a non-empty string, got {value!r}")
        if not self.host or self.host.startswith("-"):
            # `-oProxyCommand=...` as a host is option injection.
            raise RegisterError(f"invalid ssh host: {self.host!r}")
        if not self.db or not _DB_NAME.fullmatch(self.db):
            raise RegisterError(f"suspicious database name: {self.db!r}")
        if self.password_env is not None and not _ENV_NAME.fullmatch(self.password_env):
            raise RegisterError(f"password_env must name a variable, got "
                                f"{self.password_env!r}")
        if self.pg_port is not None and not (type(self.pg_port) is int
                                             and 0 < self.pg_port < 65536):
            raise RegisterError(f"invalid pg_port: {self.pg_port!r}")
        if (not isinstance(self.pypgstac, (list, tuple)) or not self.pypgstac
                or not all(isinstance(a, str) and a for a in self.pypgstac)):
            raise RegisterError(f"pypgstac launcher must be a list of words: "
                                f"{self.pypgstac!r}")


@dataclass
class Target:
    """One catalogue: where it is published, where it is served, how it is written,
    and the asset rules and queryables it declares for itself."""
    api: str
    collection_id: str
    bucket_url: str
    transport: Transport | None = None
    require_asset: str | None = None
    forbid_assets: list[str] = field(default_factory=list)
    # Declared here rather than only on the audit call, because `verify` reaches the catalogue
    # through this object alone: without the field it could not tell a catalogue that carries
    # receipts from one that does not, and would have to guess from the items.
    require_receipt: bool = False
    queryables: dict[str, dict] = field(default_factory=dict)
    page_size: int = PAGE_SIZE
    chunk: int = 500
    fetch_workers: int = 20

    def check(self) -> None:
        """The local half of "refuse before writing": types and ranges, so a bad
        `chunk` cannot first fail in the read-back AFTER the upsert. Whether the API
        answers is checked separately, by `_api_probe`, before any write."""
        for name in ("api", "collection_id", "bucket_url"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise RegisterError(f"{name} must be a non-empty string, got {value!r}")
        for name in ("page_size", "chunk", "fetch_workers"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise RegisterError(f"{name} must be a positive integer, got {value!r}")
        if self.require_asset is not None and (not isinstance(self.require_asset, str)
                                               or not self.require_asset.strip()):
            # An empty key would otherwise disable the requirement while reading as set.
            raise RegisterError(f"require_asset must be an asset key or None, got "
                                f"{self.require_asset!r}")
        if not isinstance(self.require_receipt, bool):
            # A string is truthy, so "false" would turn the check on while reading as off.
            raise RegisterError(f"require_receipt must be True or False, got "
                                f"{self.require_receipt!r}")
        try:
            parse_asset_keys(self.forbid_assets)
        except ValueError as e:
            raise RegisterError(f"forbid_assets: {e}") from e
        try:
            # Normalised, so a library caller's None reads as "none declared" below.
            self.queryables = parse_queryables(self.queryables)
        except QueryablesError as e:
            raise RegisterError(f"queryables: {e}") from e


# =============================================================================
# NDJSON and the load over ssh
# =============================================================================

def ndjson_write(paths, out, expect_collection: str | None = None) -> int:
    """Compact one item JSON per line. Returns the number of lines written.

    json.dumps never emits a raw newline, so a record cannot straddle lines however odd
    the source formatting is.

    `expect_collection` is the last checkpoint before pgstac. pgstac routes each item by
    its OWN `collection` field, so an item whose body still names the previous
    collection upserts into the previous collection SUCCESSFULLY, with no error anywhere.

    Examples:
        >>> import json, os, tempfile
        >>> tmp = tempfile.TemporaryDirectory()
        >>> item = os.path.join(tmp.name, "a.json")
        >>> with open(item, "w") as f:
        ...     json.dump({"id": "a", "collection": "old-collection"}, f, indent=2)
        >>> out = os.path.join(tmp.name, "items.ndjson")
        >>> ndjson_write([item], out)
        1
        >>> open(out).read()
        '{"id":"a","collection":"old-collection"}\\n'
        >>> ndjson_write([item], out, expect_collection="my-collection")
        Traceback (most recent call last):
        ...
        stacs.register.RegisterError: ...a.json names collection 'old-collection', expected
        'my-collection'. Loading it would register the item into 'old-collection' without
        erroring.
        >>> tmp.cleanup()
    """
    n = 0
    with open(out, "w", encoding="utf-8") as fh:
        for path in paths:
            path = str(path).rstrip("\n")
            if not path:
                continue
            with open(path, encoding="utf-8") as src:
                doc = json.load(src)
            if expect_collection is not None:
                got = doc.get("collection") if isinstance(doc, dict) else None
                if got != expect_collection:
                    raise RegisterError(
                        f"{path} names collection {got!r}, expected "
                        f"{expect_collection!r}. Loading it would register the item "
                        f"into {got!r} without erroring.")
            fh.write(json.dumps(doc, separators=(",", ":")))
            fh.write("\n")
            n += 1
    return n


def removal_sql(collection_id: str, ids) -> str:
    """One statement that removes exactly these items from one collection, or none.

    It answers how many it removed. Any other number than was named divides by zero, which
    rolls the statement back, so an id that vanished since it was looked up removes nothing.

    A single DELETE rather than `pgstac.delete_item` per id: pgstac before 0.9.12 refreshes
    its partition views on every statement that deletes, and in one transaction those locks
    pile up until it fails, above about 1,100 ids (`research/pgstac_removal.md`).

    The ids travel as a JSON array in one SQL literal: `json.dumps` escapes everything but
    ASCII, and only `'` is left for SQL to misread (pgstac needs
    `standard_conforming_strings`, so a backslash is itself).

    Examples:
        >>> print(removal_sql("my-collection", ["a"]))
        WITH gone AS (DELETE FROM pgstac.items WHERE collection = 'my-collection' AND id IN (SELECT jsonb_array_elements_text('["a"]'::jsonb)) RETURNING 1) SELECT count(*) / (count(*) = 1)::int FROM gone
    """
    ids = sorted(set(ids))
    if not ids:
        raise ValueError("no ids to remove")
    if not isinstance(collection_id, str) or not collection_id.strip():
        raise ValueError(f"invalid collection id: {collection_id!r}")

    def literal(s):
        return "'" + s.replace("'", "''") + "'"
    return (f"WITH gone AS (DELETE FROM pgstac.items WHERE collection = "
            f"{literal(collection_id)} AND id IN (SELECT jsonb_array_elements_text("
            f"{literal(json.dumps(ids))}::jsonb)) RETURNING 1) "
            f"SELECT count(*) / (count(*) = {len(ids)})::int FROM gone")


def remote_script(t: Transport, kind: str, expected: int,
                  collection_id: str | None = None, removing: int | None = None) -> str:
    """The script the host runs, payload on stdin. Every caller value is quoted.

    `kind` is `items`, `collections` or `queryables`. Queryables are loaded with
    `load_queryables` for `collection_id` alone, and never with `--delete_missing`:
    pypgstac replaces every row of a name that overlaps the collections it is given, so
    naming any other collection would narrow or remove that collection's queryable.

    `removal` is the one kind that deletes. Its payload is `removal_sql`'s statement, one
    line, run through the launcher's own connection, and `removing` is the count the
    statement must return.

    The line count is checked on the RECEIVING side: if the sender dies mid-stream the
    remote `cat` sees EOF, and pypgstac would load a syntactically valid short file and
    report success.

    The caller's environment file is the caller's code, so it runs in a SUBSHELL with the
    load, never in the shell that holds this script's state. It cannot turn `-e` off for
    the parent, nor reassign the payload path (`readonly`, and namespaced). The success
    line `STACS_LOADED <n> <kind> <db>` is printed inside that subshell only after
    pypgstac returns 0, so neither an `exit 0` nor `set +e` in the environment file can
    produce it.

    The PG* exports come AFTER the environment file is sourced, so the database
    validated here is the one asked for, whatever the file sets. Before the load, the
    launcher is asked which database its connection reaches (`current_database()`), and
    anything but `t.db` is refused before pypgstac writes: a launcher that does not pass
    `PGDATABASE` on connects elsewhere, and a read-back cannot see it where that database
    already serves the same bodies. The name read is the `<db>` of the success line.

    Atomicity: a collection load is one row. An items load is NOT one transaction --
    pypgstac commits each chunk per partition -- so a failed items load can leave some
    of its items committed. Every load is an upsert, so re-running converges.

    Examples:
        >>> t = Transport(host="user@stac.example.invalid", db="pgstac",
        ...               env_file="/srv/stac/.env")
        >>> script = remote_script(t, "items", 2)
        >>> [line.strip() for line in script.splitlines()
        ...  if line.strip().startswith(("pypgstac", "__stacs_db="))]
        ["__stacs_db=$(pypgstac _db query_one 'SELECT current_database()') || exit 1",
         'pypgstac load items "$__stacs_tmp" --method upsert || exit 1']
        >>> script.splitlines()[-1]
        '__stacs_ok=1'
        >>> import shlex
        >>> script = remote_script(t, "queryables", 1, collection_id="my-collection")
        >>> line = next(l for l in script.splitlines() if "load_queryables" in l)
        >>> shlex.split(line)[1:4]
        ['load_queryables', '$__stacs_tmp', "--collection_ids=['my-collection']"]
    """
    if kind not in ("items", "collections", "queryables", "removal"):
        raise ValueError(f"unknown load kind: {kind!r}")
    if (kind == "removal") != (removing is not None):
        raise ValueError("a count to remove is given with, and only with, a removal")
    if (kind == "queryables") != (collection_id is not None):
        raise ValueError("a collection id is given with, and only with, a queryables load")
    if kind == "queryables" and (not isinstance(collection_id, str)
                                 or not collection_id.strip()):
        raise ValueError(f"invalid collection id: {collection_id!r}")
    q = shlex.quote
    lines = [
        "set -euo pipefail",
        # A success flag, not the exit status: on bash 3.2, once an EXIT trap is armed,
        # an expansion error leaves $? at 0 inside the trap and the shell exits 0. Only
        # reaching the last line sets it.
        "__stacs_ok=0",
        f'__stacs_tmp=$(mktemp "${{TMPDIR:-/tmp}}/stacs_{kind}.XXXXXX")',
        "trap 'rm -f \"$__stacs_tmp\"; [ \"$__stacs_ok\" = 1 ] || exit 1' EXIT",
        'cat > "$__stacs_tmp"',
        "__stacs_n=$(wc -l < \"$__stacs_tmp\" | tr -d ' ')",
        # `! [ -eq ]`, not `[ -ne ]`: a count that is not a number makes `test` fail,
        # which must refuse rather than read as "not unequal".
        f'if ! [ "$__stacs_n" -eq {int(expected)} ] 2>/dev/null; then',
        f'  echo "FATAL: received $__stacs_n line(s), expected {int(expected)}'
        f' -- transfer truncated, nothing loaded" >&2',
        "  exit 1",
        "fi",
        "readonly __stacs_tmp __stacs_n",
        "(",
    ]
    sub = []
    if t.env_file:
        sub.append(f". {q(t.env_file)}")
    # Whatever the environment file did to the shell options, the load runs under these.
    sub.append("set -euo pipefail")
    if t.path_prepend:
        sub.append(f'export PATH={q(t.path_prepend)}:"$PATH"')
    if t.workdir:
        sub.append(f"cd {q(t.workdir)}")
    sub.append(f"export PGDATABASE={q(t.db)}")
    for var, val in (("PGHOST", t.pg_host), ("PGPORT", t.pg_port), ("PGUSER", t.pg_user)):
        if val is not None:
            sub.append(f"export {var}={q(str(val))}")
    if t.password_env:
        # A reference, expanded on the host. No --dsn: a password there is in argv.
        # An explicit exit, not `${VAR:?}`, which bash 3.2 can turn into exit 0.
        sub.append(f'if [ -z "${{{t.password_env}:-}}" ]; then echo '
                   f'"FATAL: {t.password_env} is not set on the host" >&2; exit 1; fi')
        sub.append(f'export PGPASSWORD="${{{t.password_env}}}"')
    launcher = " ".join(q(a) for a in t.pypgstac)
    sub.append(f"__stacs_db=$({launcher} _db query_one {q(_DB_QUERY)}) || exit 1")
    # `%q`, so a name the eye cannot tell from `db` (a `\r` from a launcher with a tty)
    # does not read as "reached stacdb, expected stacdb".
    sub.append(f'if [ "$__stacs_db" != {q(t.db)} ]; then echo "FATAL: pypgstac reached '
               f'database $(printf %q "$__stacs_db"), expected {t.db} -- nothing loaded" '
               f'>&2; exit 1; fi')
    if kind == "queryables":
        # pypgstac is a `fire` CLI, which reads a list argument as a Python literal.
        # The flag and its value are one shell word, so fire cannot take the value for
        # a positional argument.
        ids = q(f"--collection_ids={[collection_id]!r}")
        sub.append(f'{launcher} load_queryables "$__stacs_tmp" {ids} || exit 1')
    elif kind == "removal":
        sub.append(f'__stacs_gone=$({launcher} _db query_one "$(cat "$__stacs_tmp")") '
                   f'|| exit 1')
        sub.append(f'if [ "$__stacs_gone" != {int(removing)} ]; then echo "FATAL: the '
                   f'database reports $(printf %q "$__stacs_gone") item(s) removed, '
                   f'expected {int(removing)}" >&2; exit 1; fi')
    else:
        sub.append(f'{launcher} load {kind} "$__stacs_tmp" --method upsert || exit 1')
    sub.append(f'echo "{LOADED_MARK} $__stacs_n {kind} $__stacs_db"')
    lines += ["  " + l for l in sub]
    # A plain `( ... )`, never `( ... ) || exit 1`: bash suspends `set -e` for every
    # command inside a list whose status is tested, so `||` here would let a failed
    # `cd` or export run pypgstac anyway. Untested, a failing subshell fails the parent
    # under its own -e, and the success flag covers bash 3.2's EXIT-trap status.
    lines += [")", "__stacs_ok=1"]
    return "\n".join(lines) + "\n"


def _ssh(t: Transport, command: str) -> list[str]:
    # BatchMode on every call: a write that stops at a prompt in CI hangs, it does not
    # fail. `--` ends option parsing before the host.
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", t.host, command]


def probe(t: Transport) -> None:
    """Refuse before the expensive stage if the host cannot be reached."""
    t.check()
    r = subprocess.run(_ssh(t, "true"), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RegisterError(f"cannot reach {t.host} over ssh")


def load(t: Transport, kind: str, paths, expect_collection: str | None = None,
         dryrun: bool = False, log=print) -> int:
    """Upsert JSON files into pgstac on the host. Returns the number loaded.

    `paths` is a list, never argv: 102k filenames is ~6 MB against a ~2 MB ARG_MAX.
    The payload is assembled completely to a local file before ssh starts, so a refusal
    half way through (`expect_collection`) sends nothing at all.
    """
    t.check()
    paths = [str(p).rstrip("\n") for p in paths if str(p).strip()]
    if not paths:
        log(f"nothing to register (0 {kind})")
        return 0
    if kind == "collections" and len(paths) != 1:
        raise RegisterError(f"one collection per load, got {len(paths)}")
    with tempfile.TemporaryDirectory(prefix="stacs_load.") as work:
        payload = Path(work) / f"{kind}.ndjson"
        written = ndjson_write(paths, payload, expect_collection)
        if written != len(paths):
            raise RegisterError(f"assembled {written} line(s) from {len(paths)} path(s) "
                                f"-- refusing to load")
        return _send(t, kind, payload, written, dryrun, log)


def load_queryables(t: Transport, collection_id: str, declared: dict,
                    dryrun: bool = False, log=print) -> int:
    """Upsert a catalogue's declared queryables for its own collection. Returns the
    number of properties sent.

    One document, one line, loaded in one transaction by pypgstac. The collection must
    already be registered: pgstac refuses a queryable naming a collection it lacks.

    This is the bare load. pgstac replaces a global or shared row of each name with this
    collection's own, and nothing here checks what that took from other collections:
    `run` does, around this call.
    """
    t.check()
    try:
        declared = parse_queryables(declared)
    except QueryablesError as e:
        raise RegisterError(f"queryables: {e}") from e
    if not declared:
        log("nothing to register (0 queryables)")
        return 0
    with tempfile.TemporaryDirectory(prefix="stacs_load.") as work:
        payload = Path(work) / "queryables.json"
        payload.write_text(json.dumps(queryables_document(declared),
                                      separators=(",", ":")) + "\n", encoding="utf-8")
        log(f"queryables: {', '.join(sorted(declared))} for {collection_id}")
        if not _send(t, "queryables", payload, 1, dryrun, log,
                     collection_id=collection_id):
            return 0
    return len(declared)


def _send(t: Transport, kind: str, payload: Path, lines: int, dryrun: bool, log,
          collection_id: str | None = None, removing: int | None = None) -> int:
    """Run the remote script with `payload` on stdin, and require its success line."""
    what = f"load of {lines} {kind}" if removing is None else f"removal of {removing} item(s)"
    log(f"{kind:<8}: {lines if removing is None else removing}")
    log(f"payload : {payload.stat().st_size} bytes")
    log(f"target  : {t.db} db on {t.host}")
    # The probe is read-only, so a dryrun runs it too; it stops before the remote script.
    probe(t)
    if dryrun:
        log(f"[dryrun] reached {t.host}")
        log("[dryrun] nothing sent")
        return 0
    with open(payload, "rb") as fh:
        r = subprocess.run(_ssh(t, "bash -c " + shlex.quote(
            remote_script(t, kind, lines, collection_id, removing))), stdin=fh,
            stdout=subprocess.PIPE)
    # Split on "\n" alone, never `text=True` or `splitlines()`: universal newlines and
    # splitlines also break at "\r", "\x1c", "\x85" ..., which would cut
    # `STACS_LOADED 1 items stacdb\r` down to a line matching the mark exactly.
    out_lines = r.stdout.decode("utf-8", errors="replace").split("\n")
    if out_lines[-1] == "":
        out_lines.pop()
    for line in out_lines:
        if not line.startswith(LOADED_MARK):
            log(line.rstrip("\r"))
    if r.returncode != 0:
        raise RegisterError(
            f"{what} failed on {t.host} (exit {r.returncode}). "
            + ("Some of these items may have been committed before the failure "
               "(pypgstac commits per chunk); re-running is safe, every load is "
               "an upsert." if kind == "items" else
               "It is one transaction, but a failure reported after its commit (a "
               "dropped connection) leaves it loaded; re-running is safe."
               if kind == "queryables" else
               "It is one transaction, all or nothing, but a failure reported after its "
               "commit (a dropped connection) leaves the items removed; re-running is "
               "safe, an id no longer served is skipped."
               if kind == "removal" else "Nothing was loaded."))
    if f"{LOADED_MARK} {lines} {kind} {t.db}" not in out_lines:
        raise RegisterError(f"{what} on {t.host} exited 0 without confirming it "
                            f"{'loaded into' if removing is None else 'removed from'} "
                            f"{t.db}; treat it as failed"
                            + ("" if removing is None else ", though the items may be "
                               "gone; running this again is safe and says"))
    log(f"loaded   : {lines} {kind}" if removing is None else
        f"removed  : {removing} item(s)")
    log(f"reached  : {t.db}")
    return lines


# =============================================================================
# Orchestration
# =============================================================================

def _write_list(out_dir, name, ids) -> None:
    if out_dir is not None:
        Path(out_dir, name).write_text("".join(f"{i}\n" for i in ids), encoding="utf-8")


def _read_ids_file(path) -> list[str]:
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        raise RegisterError(f"ids file missing or empty: {path}")
    ids = sorted({line.strip() for line in p.read_text(encoding="utf-8").splitlines()
                  if line.strip()})
    if not ids:
        raise RegisterError(f"no ids in {path}")
    return ids


def _read_removal_file(path) -> list[str]:
    """The ids to remove, one a line, exactly as written.

    `_read_ids_file` trims each line and splits as `str.splitlines` does, at U+2028 and
    others. A trimmed or cut id is another id: `register` refuses one it does not know, but
    `remove` would act on it where the API serves it. So only a newline ends a line, and
    space around an id is refused rather than trimmed.
    """
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        raise RegisterError(f"ids file missing or empty: {path}")
    # utf-8-sig: a byte order mark would otherwise be part of the first id.
    text = p.read_bytes().decode("utf-8-sig")
    ids = sorted({line for line in (raw.removesuffix("\r") for raw in text.split("\n"))
                  if line.strip()})
    if not ids:
        raise RegisterError(f"no ids in {path}")
    padded = [i for i in ids if i != i.strip()]
    if padded:
        raise RegisterError(f"{len(padded)} line(s) in {path} have space around the id, "
                            f"e.g. {padded[:3]}")
    return ids


def describe_rules(target: Target) -> str:
    """The asset rules a target applies, as a register run reports them.

    Examples:
        >>> target = Target(api="https://stac.example.invalid",
        ...                 collection_id="my-collection",
        ...                 bucket_url="https://bucket.example.invalid",
        ...                 require_asset="data", forbid_assets=["legacy"])
        >>> describe_rules(target)
        'require=data forbid=legacy'
    """
    forbid = parse_asset_keys(target.forbid_assets)
    if target.require_asset or forbid:
        text = f"require={target.require_asset or '-'} forbid={','.join(forbid) or '-'}"
    else:
        text = "none (no require_asset / forbid_assets declared)"
    return f"{text}, receipts required" if target.require_receipt else text


def run(target: Target, mode: str, ids_file=None, dryrun: bool = False,
        out_dir=None, log=print, warn=None) -> int:
    """Run one mode against one catalogue. Returns the exit status.

    Every refusal is a RegisterError, raised before the first write wherever the check
    allows; it is printed and returns 1. `dryrun` still probes the API and the host
    (both read-only) and stops before the fetch (`all`, `ids`) or the audit (`drift`).
    """
    warn = warn or (lambda m: print(m, file=sys.stderr))
    try:
        return _run(target, mode, ids_file, dryrun, out_dir, log, warn)
    except RegisterError as e:
        warn(f"ERROR: {e}")
        return 1


def _published_links(target: Target, coll_file: Path, log) -> list[tuple[str, str]]:
    """(id, absolute href) of every item the published collection links, with the file
    itself left at `coll_file`. Refuses one that is not the target's collection."""
    coll_url = target.bucket_url.rstrip("/") + "/collection.json"
    log("fetching published collection.json ...")
    try:
        coll_file.write_bytes(_read_url(coll_url, 300))
        coll = json.loads(coll_file.read_bytes())
    except Exception as e:  # noqa: BLE001 -- any way of not reading it is a refusal
        raise RegisterError(f"could not read {coll_url}: {e}") from e
    if not isinstance(coll, dict):
        raise RegisterError(f"{coll_url} is not a JSON object")
    # The configured id and the bucket name two different things, so neither can be
    # checked against the other by name. The id INSIDE the fetched file reconciles
    # them. An API answers an unknown collection with 200 and zero features, so a
    # mismatch would report every item missing and register them under an id the
    # fetch never came from.
    if coll.get("id") != target.collection_id:
        raise RegisterError(
            f"collection id mismatch: expecting {target.collection_id!r}, "
            f"collection.json at {target.bucket_url} is {coll.get('id')!r}. Either "
            f"the published catalogue has not been migrated to the expected id yet "
            f"(publish it; do not change the expected id to make this pass), or "
            f"bucket_url points at a different catalogue.")
    try:
        links = collection_item_links(coll_file)
    except ValueError as e:
        raise RegisterError(str(e)) from e
    # Relative hrefs (normal in a self-contained catalogue) resolve against the
    # collection's own URL. The id is still the basename. Within the collection's
    # scheme family: a file:// link in a collection served over https would have a
    # local file read, and in `all`, `ids` or `drift` upserted and served by the API
    # (#19). Refused before anything is fetched, as a malformed link list is.
    resolved = []
    for i, h in links:
        try:
            resolved.append((i, resolve_href(coll_url, h)))
        except ValueError as e:
            raise RegisterError(f"item link of {i!r} cannot be read: {e}") from e
    return resolved


def _run(target, mode, ids_file, dryrun, out_dir, log, warn) -> int:
    if mode not in MODES:
        raise RegisterError(f"unknown mode {mode!r}; one of {', '.join(MODES)}")
    if mode == "ids" and not ids_file:
        raise RegisterError("mode 'ids' needs an ids file")
    target.check()
    writes = mode != "verify"
    if writes:
        if target.transport is None:
            raise RegisterError(f"mode {mode!r} writes, and no transport is configured")
        target.transport.check()
    if out_dir is not None:
        Path(out_dir).mkdir(parents=True, exist_ok=True)

    log(f"collection : {target.collection_id}")
    log(f"mode       : {mode}")
    log(f"asset audit: {describe_rules(target)}")
    log(f"queryables : {', '.join(sorted(target.queryables)) or 'none declared'}")

    with tempfile.TemporaryDirectory(prefix="stacs.") as work:
        work = Path(work)

        # --- the published set ------------------------------------------------
        coll_file = work / "collection.json"
        links = _published_links(target, coll_file, log)
        log(f"published  : {len(links)}")

        # --- what to fetch ----------------------------------------------------
        by_id = dict(links)
        if mode == "ids":
            todo = _read_ids_file(ids_file)
            unknown = [i for i in todo if i not in by_id]
            if unknown:
                raise RegisterError(f"{len(unknown)} requested id(s) have no item link in "
                                    f"the published collection, e.g. {unknown[:3]}")
            fetch = [(i, by_id[i]) for i in todo]
        else:
            fetch = list(links)
            todo = sorted(by_id) if mode == "all" else None
        hrefs = [h for _, h in fetch]
        if len(set(hrefs)) != len(hrefs):
            raise RegisterError("two item links share one href")

        # Before the expensive stage, in every mode that can write, dryrun included:
        # the host, and the API the write will be verified against. A wrong API URL
        # would otherwise first surface in the read-back, after the upsert, and a dryrun
        # that skipped them would pass as a connectivity check that never ran.
        if writes:
            _api_probe(target)
            probe(target.transport)
            if mode in ("all", "ids") and target.queryables:
                q_missing, q_changed = _queryables_drift(
                    target, _collection_state(coll_file, target) != "missing")
                log(f"queryables : {len(q_missing)} missing, {len(q_changed)} changed")

        if mode in ("all", "ids"):
            log(f"to register: {len(todo)}")
            if dryrun:
                _say_reached(target, log)
                log(f"[dryrun] would fetch {len(todo)} item(s) and upsert them"
                    + (f", and queryables {', '.join(q_missing + q_changed)}"
                       if target.queryables and (q_missing or q_changed) else ""))
                for i in todo[:3]:
                    log(f"  {i}\t{by_id[i]}")
                return 0

        # --- fetch ------------------------------------------------------------
        fetch_dir = work / "items"
        fetch_dir.mkdir()
        log(f"fetching {len(fetch)} item JSON(s) with {target.fetch_workers} workers ...")
        failed = fetch_bodies(hrefs, fetch_dir, workers=target.fetch_workers)
        # A set gate on what is on disk, not the fetcher's report of itself.
        want = {f"{fetch_key(h)}.json" for h in hrefs}
        have = {p.name for p in fetch_dir.glob("*.json")}
        log(f"fetched    : {len(want & have)} of {len(want)} ({len(failed)} failed)")
        if want != have:
            raise RegisterError(
                f"fetched {len(want & have)} of {len(want)} -- nothing sent to the "
                f"database. Re-run; upsert makes this safe to repeat. Failed: "
                f"{failed[:5]}")

        # --- what differs (drift / verify) -----------------------------------
        coll_state = None
        published = None
        if mode in ("drift", "verify"):
            log("comparing every body with the API ...")
            published = _digests(fetch, fetch_dir)
            registered = _registered(target)
            missing, orphaned, changed = content_diff(published, registered)
            for label, ids in (("published", published), ("registered", registered),
                               ("missing", missing), ("orphaned", orphaned),
                               ("changed", changed)):
                log(f"{label:<10} : {len(ids)}")
            coll_state = _collection_state(coll_file, target)
            log(f"collection : {coll_state}")
            q_missing, q_changed = _queryables_drift(target, coll_state != "missing")
            if target.queryables:
                log(f"queryables : {len(q_missing)} missing, {len(q_changed)} changed")
            todo = sorted(set(missing) | set(changed))

        if mode == "verify":
            for name, ids in (("missing.txt", missing), ("orphaned.txt", orphaned),
                              ("changed.txt", changed)):
                _write_list(out_dir, name, ids)
            if target.queryables:
                _write_list(out_dir, "queryables_missing.txt", q_missing)
                _write_list(out_dir, "queryables_changed.txt", q_changed)
            if out_dir is not None:
                Path(out_dir, "collection_state.txt").write_text(coll_state + "\n")

            # The receipt axis. On `changed` only: that is where "rebuilt or changed?" is the
            # question, a `missing` id has no served body to compare with, and an unregistered
            # collection serves nothing -- so there is nothing to be the second side.
            verdicts = {}
            if target.require_receipt:
                if coll_state == "missing":
                    log("receipts   : skipped, the collection is not registered")
                elif not changed:
                    log("receipts   : nothing to compare, no item differs")
                else:
                    verdicts = _receipt_verdicts(target, changed, by_id, fetch_dir, work, log)
                    counted = {v: sum(1 for x in verdicts.values() if x.verdict == v)
                               for v in receipt.ITEM_VERDICTS}
                    log("receipts   : " + ", ".join(f"{n} {v}" for v, n in counted.items()))
            elif mode == "verify":
                log("receipts   : none declared")

            rc = 0
            for ids, what in ((missing, "published item(s) are not registered"),
                              (changed, "registered item(s) differ from the published "
                                        "body"),
                              (orphaned, "registered item(s) are no longer published")):
                if ids:
                    warn(f"DRIFT: {len(ids)} {what}")
                    for i in ids[:5]:
                        warn(f"  {i}")
                    rc = 1
            if coll_state == "changed":
                warn("DRIFT: the registered collection body differs from collection.json")
                rc = 1
            elif coll_state == "missing":
                warn("DRIFT: the collection is not registered")
                rc = 1
            for names, what in ((q_missing, "declared queryable(s) are not served"),
                                (q_changed, "declared queryable(s) are served with a "
                                            "different definition")):
                if names:
                    warn(f"DRIFT: {len(names)} {what}: {', '.join(names)}")
                    rc = 1
            # Through `warn`, and not only to out_dir: `_write_list` is a no-op when there is
            # no out_dir, which is the default, so the verdicts would otherwise go nowhere in
            # the invocation an operator actually types.
            for verdict, what in (
                    ("inconsistent", "item(s) disagree with the receipt they link, so "
                                     "neither side's provenance can be trusted"),
                    ("changed", "item(s) name a different recipe: the data changed"),
                    ("rebuilt", "item(s) were built again from the same recipe"),
                    ("same", "item(s) differ in something the receipt does not describe")):
                hit = sorted(i for i, v in verdicts.items() if v.verdict == verdict)
                _write_list(out_dir, f"receipts_{verdict}.txt", hit)
                if not hit:
                    continue
                warn(f"RECEIPTS: {len(hit)} {what}")
                for item_id in hit[:5]:
                    v = verdicts[item_id]
                    warn(f"  {item_id}\t{'; '.join(v.notes)}"
                         + (f" [{', '.join(v.fields)}]" if v.fields else ""))
                if verdict != "same":
                    rc = 1
            if rc == 0:
                # Absence of drift is an affirmative result and is said out loud.
                log(f"IN SYNC: {len(published)} published, all registered with the "
                    f"published body, no orphans"
                    + (f"; {len(target.queryables)} declared queryable(s) served as "
                       f"declared" if target.queryables else ""))
            return rc

        # Only what is not served as declared. Every pgstac queryables load deletes and
        # reinserts the row, dropping any index an operator set on it, so a load of what
        # is already served is not free.
        load_q = bool(target.queryables) and bool(q_missing or q_changed)
        if mode == "drift":
            log(f"to register: {len(todo)}")
            if dryrun:
                _say_reached(target, log)
                log(f"[dryrun] would upsert {len(todo)} item(s) (collection: "
                    f"{coll_state})"
                    + (f" and queryables {', '.join(q_missing + q_changed)}"
                       if load_q else ""))
                for i in todo[:5]:
                    log(f"  {i}")
                return 0
            if not todo and coll_state == "same" and not load_q:
                log("nothing to register -- already in sync")
                return 0

        # --- audit, then register: collection first, then items ---------------
        todo_links = [(i, by_id[i]) for i in todo]
        # Every body about to be sent: fetched by this run, parseable, and naming the id
        # its link does. A link whose body names another item would upsert over THAT
        # item. Checked here, before the first write, in every mode.
        sent = _digests(todo_links, fetch_dir)
        todo_paths = [str(fetch_dir / f"{fetch_key(h)}.json") for _, h in todo_links]
        if todo_paths:
            audit = audit_items(todo_paths, target.collection_id, target.require_asset,
                                target.forbid_assets, expect_ids=todo,
                                require_receipt=target.require_receipt)
            log(f"audit      : {audit.checked} item(s) against {target.collection_id} "
                f"({audit.rules})")
            if not audit.ok:
                raise RegisterError("audit refused the load -- nothing written: "
                                    + "; ".join(audit.failures))

        # pgstac.items.collection REFERENCES collections(id): items with no collection
        # row fail outright. pgstac refuses a queryable for a collection it lacks too.
        # Queryables come last of all, after the collection and items are verified, so
        # a queryables failure cannot hold the items back.
        load(target.transport, "collections", [coll_file], log=log)
        if todo_paths:
            load(target.transport, "items", todo_paths,
                 expect_collection=target.collection_id, log=log)

        # --- verify -----------------------------------------------------------
        log("verifying by set equality and content ...")
        after = _collection_state(coll_file, target)
        if after != "same":
            raise RegisterError(f"after registering, the collection reads {after!r}, "
                                f"not 'same'")
        log("OK: the collection is served with the published body")

        # pgstac serves items hydrated against their collection, so a collection whose
        # body changed can change how UNTOUCHED items read back. When it may have, and
        # every published body is on disk, re-compare the whole catalogue.
        full = mode == "all" or (mode == "drift" and coll_state != "same")
        if full:
            published = published if published is not None else _digests(fetch, fetch_dir)
            missing, _orphaned, changed = content_diff(published, _registered(target))
            if missing or changed:
                raise RegisterError(
                    f"after registering, {len(missing)} published item(s) are not "
                    f"served and {len(changed)} are served with a different body, e.g. "
                    f"{(missing + changed)[:5]}")
            # Orphans are not this run's failure: only `remove` deletes.
            log("OK: every published item is served with the published body")
        elif todo:
            try:
                got = bodies_serving(todo, target.collection_id, target.api,
                                     chunk=target.chunk)
            except (RuntimeError, ValueError) as e:
                raise RegisterError(f"could not read back what was registered: "
                                    f"{e}") from e
            not_served = sorted(set(todo) - set(got))
            _, _, differ = content_diff(sent, {k: got[k] for k in sent if k in got})
            if not_served or differ:
                raise RegisterError(
                    f"after registering, {len(not_served)} id(s) are not served by "
                    f"{target.collection_id} and {len(differ)} are served with a body "
                    f"that differs from the one sent, e.g. {(not_served + differ)[:5]}")
            log(f"OK: all {len(todo)} registered id(s) are served with the body sent")
        if load_q:
            _register_queryables(target, log)
        if mode == "ids":
            log("note: 'ids' checks only the ids it registered; run 'verify' if "
                "collection.json changed")
        log(f"DONE: {len(todo)} item(s) registered to {target.collection_id}")
        return 0


def remove(target: Target, ids_file, dryrun: bool = False, log=print, warn=None) -> int:
    """Take the items named in `ids_file` out of the API. Returns the exit status.

    For items a catalogue has withdrawn: publish the collection without them and register
    it first, then name them here. An id the published collection still links is refused, whatever the
    file says, because the next `register` would put it back and `verify` would call it
    missing until then. An id the API does not serve is reported and skipped, so running
    this twice is safe. Every refusal comes before the write; `dryrun` stops just short
    of it, having reached the API and the host.
    """
    warn = warn or (lambda m: print(m, file=sys.stderr))
    try:
        return _remove(target, ids_file, dryrun, log)
    except RegisterError as e:
        warn(f"ERROR: {e}")
        return 1


def _registered_ids(target) -> set[str]:
    try:
        return set(ids_registered(target.collection_id, target.api,
                                  page_size=target.page_size))
    except (RuntimeError, ValueError, KeyError, TypeError) as e:
        raise RegisterError(f"could not read the ids the API serves: {e}") from e


def _remove(target, ids_file, dryrun, log) -> int:
    target.check()
    if target.transport is None:
        raise RegisterError("remove writes, and no transport is configured")
    target.transport.check()
    ids = _read_removal_file(ids_file)
    log(f"collection : {target.collection_id}")
    log(f"named      : {len(ids)}")
    with tempfile.TemporaryDirectory(prefix="stacs.") as work:
        work = Path(work)
        links = _published_links(target, work / "collection.json", log)
        log(f"published  : {len(links)}")
        published = {i for i, _ in links}
        linked = sorted(set(ids) & published)
        if linked:
            raise RegisterError(
                f"{len(linked)} of the {len(ids)} id(s) are still linked by the published "
                f"collection, e.g. {linked[:3]}. Publish it without them first; nothing "
                f"removed")
        _api_probe(target)
        registered = _registered_ids(target)
        # An id is read from its link's file name, and nothing here reads a body to see that
        # it is right. So every published link must account for an item the API serves: one
        # that does not may be a named item under another spelling, and removing it would
        # take out an item still published. The one case left is a link whose file name is
        # itself another served id, in a catalogue that breaks README's "an item's id is its
        # file name", which `register` refuses.
        unread = sorted(published - registered)
        if unread:
            raise RegisterError(
                f"{len(unread)} published item link(s) name an id the API does not serve, "
                f"e.g. {unread[:3]}, so a named item may still be published under another "
                f"spelling. Register the collection first; nothing removed")
        served = sorted(set(ids) & registered)
        absent = sorted(set(ids) - registered)
        if absent:
            log(f"not served : {len(absent)}, skipped, e.g. {absent[:3]}")
        log(f"to remove  : {len(served)}")
        if served:
            sql = removal_sql(target.collection_id, served)
            if len(sql) > _REMOVE_SQL_MAX:
                raise RegisterError(
                    f"{len(served)} ids are too many for one removal ({len(sql)} "
                    f"characters, at most {_REMOVE_SQL_MAX}); name them in smaller files. "
                    f"Nothing removed")
            for i in served[:3]:
                log(f"  {i}")
            payload = work / "removal.sql"
            payload.write_text(sql + "\n", encoding="utf-8")
            sent = _send(target.transport, "removal", payload, 1, dryrun, log,
                         removing=len(served))
            if not sent:
                return 0
            try:
                left = sorted(set(served) & _registered_ids(target))
            except RegisterError as e:
                raise RegisterError(f"the database removed {len(served)} item(s), and "
                                    f"checking that afterwards failed: {e}. Run this again "
                                    f"to check") from e
            if left:
                raise RegisterError(f"after removing, {len(left)} id(s) are still served "
                                    f"by {target.collection_id}, e.g. {left[:3]}")
        elif dryrun:
            probe(target.transport)
            log(f"[dryrun] reached {target.transport.host}")
        log(f"DONE: {len(served)} item(s) removed from {target.collection_id}")
        return 0


def _receipt_verdicts(target, ids, by_id, fetch_dir, work, log) -> dict:
    """{id: ItemVerdict} for ids whose published and served bodies differ.

    Run on the `changed` set only, which is where "was it rebuilt or did it change?" is the
    question. A `missing` id has no served body to compare with, and an unregistered
    collection serves nothing at all, so the caller skips those rather than reporting a
    verdict about one side.

    **In batches**, because `changed` is not bounded -- a publisher-wide rebuild makes it the
    whole catalogue. One batch's receipts are fetched, compared and released before the next,
    so neither the fetched bodies nor the served ones are all in memory at once; that is what
    `items_serving`'s own docstring tells its callers.

    **A receipt that cannot be read marks its own item, and does not end the run.** It is
    still never agreement -- the item reads `inconsistent`, which sets a non-zero status --
    but over 10^5 fetches a partial failure is close to certain, and aborting here would throw
    away a drift answer that was already computed. Raising on the first one also discarded the
    stderr summary the operator ran `verify` for (round 1).
    """
    out, batch_n = {}, max(1, int(target.chunk))
    ids = list(ids)
    for start in range(0, len(ids), batch_n):
        batch = ids[start:start + batch_n]
        published, urls, unlinked = {}, {}, {}
        for item_id in batch:
            path = fetch_dir / f"{fetch_key(by_id[item_id])}.json"
            try:
                with open(path, encoding="utf-8") as fh:
                    doc = json.load(fh)
            except (OSError, ValueError) as e:
                # This body is one this run fetched and already digested, so failing to read
                # it now is the run's problem rather than the item's.
                raise RegisterError(f"could not read the published body of {item_id!r}: "
                                    f"{e}") from e
            href = receipt.receipt_href(doc)
            if href is None:
                unlinked[item_id] = (
                    f"links no receipt (an asset with role {receipt.RECEIPT_ROLE!r} and type "
                    f"application/json), and this catalogue declares that it carries receipts")
                continue
            properties = doc.get("properties")
            if not isinstance(properties, dict) or "receipt:recipe_id" not in properties:
                # What the audit says of this item before a write, in the same words: this
                # axis runs only under `require_receipt`, which admits only items that carry a
                # recipe identity, and `item_verdict` alone would call one that agrees with a
                # migrated receipt `same` (#17). Decided before the fetch, which it needs none
                # of. A non-object `properties` is malformed; its sentence is the same answer.
                unlinked[item_id] = receipt.NO_RECIPE_IDENTITY
                continue
            # Against the item's own URL: a receipt href is relative to the item, and
            # resolving it against the collection would read another directory's receipt.
            # `urljoin` raises ValueError on an href no parser reads, which got past `run`'s
            # handler naming no item -- the shape round 1 fixed for asset hrefs in
            # `item_verdict`, in its other caller (round 2). Within the item's scheme
            # family: a file:// receipt for an item served over https would have a local
            # file read, hashed and reported on (#19).
            try:
                urls[item_id] = resolve_href(by_id[item_id], href)
            except ValueError as e:
                unlinked[item_id] = (f"links a receipt whose href {href!r} is not a URL "
                                     f"it may be read from ({e}), so its provenance "
                                     f"cannot be established")
                continue
            published[item_id] = doc

        for item_id, why in unlinked.items():
            out[item_id] = receipt.ItemVerdict("inconsistent", (), (why,))

        if urls:
            # Its OWN directory, per batch: `fetch_bodies` refuses a non-empty one, and the
            # item fetch has already filled its own.
            receipt_dir = work / f"receipts_{start}"
            receipt_dir.mkdir()
            # The DEDUPED count, which is what is actually fetched: logging the item count
            # here was the very number round 2b's finding was about (round 3).
            wanted = sorted(set(urls.values()))
            log(f"fetching {len(wanted)} receipt(s) for {len(urls)} item(s) ...")
            # DEDUPED: two items may legitimately link one receipt, and this is the first
            # call site in the package whose URL list can repeat. Two workers for one URL
            # write the same `.part` path and race the rename, so the loser reports the URL
            # as failed although the body is correctly on disk -- and every item linking it
            # then read `inconsistent`, on good data (round 2b, measured 5/5).
            failed = set(fetch_bodies(wanted, receipt_dir, workers=target.fetch_workers))
            try:
                served = items_serving(list(published), target.collection_id, target.api,
                                       chunk=target.chunk)
            except (RuntimeError, ValueError) as e:
                raise RegisterError(f"could not read the served bodies: {e}") from e

            for item_id in published:
                if urls[item_id] in failed:
                    out[item_id] = receipt.ItemVerdict(
                        "inconsistent", (),
                        (f"its receipt could not be read ({urls[item_id]}), so its provenance "
                         f"cannot be established",))
                    continue
                path = receipt_dir / f"{fetch_key(urls[item_id])}.json"
                try:
                    data = path.read_bytes()
                    doc = receipt.read(path)
                except (OSError, receipt.ReceiptError) as e:
                    out[item_id] = receipt.ItemVerdict(
                        "inconsistent", (),
                        (f"its receipt ({urls[item_id]}) could not be read as a receipt: "
                         f"{e}",))
                    continue
                if item_id not in served:
                    # It was in `changed`, so the API served it moments ago. That is the run's
                    # answer going stale, not this item's provenance.
                    raise RegisterError(f"{item_id!r} differs from the API but the API no "
                                        f"longer serves it; re-run")
                try:
                    # `item_url` as for the receipt href above: an asset names a part by its
                    # href relative to the item, so an absolute href is resolved against the
                    # item's own URL, never the collection's (#17).
                    out[item_id] = receipt.item_verdict(
                        published[item_id], served[item_id], doc,
                        receipt_sha256=hashlib.sha256(data).hexdigest(),
                        item_url=by_id[item_id])
                except receipt.ReceiptError as e:
                    # INSIDE the guard. `item_verdict` raises on input `read` accepts: a
                    # NaN in a mirrored property (json.load takes those). A receipt the
                    # mapping refuses -- a non-hex recipe_id, a context.time that is not an
                    # instant -- no longer raises; it comes back `inconsistent` with the
                    # mapping's code. ReceiptError subclasses ValueError, so it
                    # escaped `run`'s `except RegisterError` to exit 2, naming neither item
                    # nor URL and discarding the drift lists already computed (round 3).
                    out[item_id] = receipt.ItemVerdict(
                        "inconsistent", (),
                        (f"its receipt or body could not be compared: {e}",))
    # Every id gets a verdict, or the counts and the lists under-report without saying so --
    # the same shape as the defects these reviews kept finding, one level up. Worth asserting
    # rather than reading, because an id dropped between batches would simply be absent from
    # a summary that still looks complete.
    missing = sorted(set(ids) - set(out))
    if missing:
        raise RegisterError(f"the receipt axis produced no verdict for {len(missing)} id(s), "
                            f"e.g. {missing[:3]}: a missing verdict would under-report "
                            f"silently")
    return out


def _register_queryables(target, log) -> None:
    """Load the declared queryables that differ, then prove ours and everyone else's.

    A load replaces every row of the name that this collection is served, which may be a
    global or shared row other collections serve too; the API cannot say which. So the
    other collections' definitions of those names are read just before the load, and
    read again on EVERY way out once the load has been attempted. A load can commit and
    still report failure (pypgstac commits, then the connection drops), and the next run
    finds our own row serving the name as declared and checks nothing: a loss not
    reported now is never reported.
    """
    # Asked now that the collection is registered: a global row may already serve a
    # name as declared, and loading it would take that row from every other collection.
    q_missing, q_changed = _queryables_drift(target, True)
    send = {n: target.queryables[n] for n in q_missing + q_changed}
    if not send:
        log("queryables : served as declared once the collection was registered; "
            "nothing to load")
        return
    # A name not served here is in no row that covers this collection, so it cannot
    # touch another; only a name served here with another definition can.
    try:
        others = _others_queryables(target, q_changed) if q_changed else {}
    except (RuntimeError, ValueError) as e:
        raise RegisterError(f"could not read the queryables other collections serve, "
                            f"before loading ours; nothing loaded: {e}") from e
    problems = []
    try:
        load_queryables(target.transport, target.collection_id, send, log=log)
        q_missing, q_changed = _queryables_drift(target, True)
        if q_missing or q_changed:
            problems.append(f"after registering, declared queryable(s) are not served "
                            f"{q_missing} or served with a different definition "
                            f"{q_changed}")
    except Exception as e:  # noqa: BLE001 -- any way out must still report the others
        problems.append(str(e) if isinstance(e, RegisterError)
                        else f"{type(e).__name__}: {e}")
    damage = _others_damage(target, others)
    if damage:
        problems.append(damage)
    if problems:
        raise RegisterError("; ".join(problems))
    log(f"OK: {len(target.queryables)} declared queryable(s) served as declared")


def _say_reached(target, log) -> None:
    log(f"[dryrun] reached {target.api} and {target.transport.host}; the write, and the "
        f"database check before it, did not run")


def _api_probe(target) -> None:
    """One read of each endpoint the post-write verification uses, before any write."""
    import requests

    from stacs.verify import _post
    try:
        _post(requests.Session(), f"{target.api.rstrip('/')}/search",
              {"collections": [target.collection_id], "limit": 1,
               "fields": {"include": ["id"]}})
        root = requests.get(f"{target.api.rstrip('/')}/collections", timeout=60)
        root.raise_for_status()
        if target.queryables:
            # An API without the filter extension could never serve them, so the
            # verification after the load would fail with the write already made.
            # pgstac answers nothing at /queryables while it holds no collection, so a
            # 404 there is the filter extension only when there are collections.
            q = requests.get(f"{target.api.rstrip('/')}/queryables", timeout=60)
            if q.status_code != 404 or collections_listed(target.api):
                q.raise_for_status()
    except (RuntimeError, requests.RequestException) as e:
        raise RegisterError(f"the API at {target.api} does not answer: {e}") from e


def _queryables_drift(target, registered: bool) -> tuple[list[str], list[str]]:
    """(missing, changed) for the declared queryables; nothing read when none are, and
    every one missing when the collection is not registered."""
    if not target.queryables:
        return [], []
    if not registered:
        return sorted(target.queryables), []
    try:
        return queryables_diff(target.queryables,
                               queryables_served(target.collection_id, target.api))
    except (RuntimeError, ValueError) as e:
        raise RegisterError(f"could not compare the served queryables: {e}") from e


def _others_queryables(target, names) -> dict[str, dict[str, str]]:
    """{collection: {name: digest}} of these names as every OTHER collection serves
    them. Names a collection does not serve are left out. Raises RuntimeError or
    ValueError on a read that fails; the caller says when it happened."""
    out = {}
    for cid in collections_listed(target.api):
        if cid == target.collection_id:
            continue
        served = queryables_served(cid, target.api)
        out[cid] = {n: fragment_digest(served[n]) for n in names if n in served}
    return out


def _others_damage(target, before: dict[str, dict[str, str]]) -> str | None:
    """What the load took away from, or changed for, another collection, as a message;
    None when nothing. pypgstac replaces a global or shared row of the name with this
    collection's own. Never raises: it runs on the way out of a failure too."""
    names = sorted({n for v in before.values() for n in v})
    if not names:
        return None
    try:
        after = _others_queryables(target, names)
    except (RuntimeError, ValueError) as e:
        return (f"could not re-read the other collections after the queryables load, so "
                f"whether it took {names} from any of {sorted(before)} is unknown; check "
                f"them before the next run, which will not: {e}")
    hit = []
    for cid, names in before.items():
        for name, digest in names.items():
            now = after.get(cid, {}).get(name)
            if now != digest:
                hit.append(f"{cid} ({name} {'lost' if now is None else 'changed'})")
    if hit:
        return (
            f"loading the queryables changed what other collections serve: "
            f"{', '.join(hit)}. A global or shared queryable row of that name was "
            f"replaced by this collection's own. A collection that declares the "
            f"queryable in its own stacs.toml gets it back by re-registering, and its row "
            f"then coexists with this one. A global row cannot come back beside a "
            f"per-collection one: declare the queryable in each catalogue instead.")
    return None


def _digests(links, fetch_dir):
    try:
        return published_digests(links, fetch_dir)
    except (OSError, ValueError) as e:
        raise RegisterError(str(e)) from e


def _registered(target):
    try:
        return bodies_registered(target.collection_id, target.api,
                                 page_size=target.page_size)
    except (RuntimeError, ValueError) as e:
        raise RegisterError(str(e)) from e


def _collection_state(coll_file, target):
    try:
        state = collection_state(coll_file, target.collection_id, target.api)
    except (RuntimeError, ValueError) as e:
        raise RegisterError(f"could not compare the registered collection: {e}") from e
    if state not in ("same", "changed", "missing"):
        raise RegisterError(f"unexpected collection state {state!r}")
    return state
