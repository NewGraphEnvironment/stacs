"""End-to-end tests for stacs.register, with no network.

Ported from stac_dem_bc's tests/test_catalogue_register.py, run in-process.

How it runs offline:
  - collection.json and every item link are `file://` URLs
  - a stub STAC API on localhost answers POST /search and GET /collections/<id>
  - `ssh` is a stub on PATH. The probe (`... HOST true`) is counted in
    $SSH_CMDS.probes and answers $SSH_PROBE_RC; any other call RUNS the remote
    script locally, as a remote login shell would, so the
    receiving-side line count, the PG* exports and the trap are exercised for real
  - the remote launcher is a fake `pypgstac` that logs `<kind> <lines> db=<PGDATABASE>
    pw=<set|unset>` and exits $FAKE_PYPGSTAC_RC. Asked for `current_database()` it prints
    $FAKE_PYPGSTAC_DB (default $PGDATABASE) and exits $FAKE_PYPGSTAC_DB_RC
  - conftest.py refuses every lookup and connection outside loopback
"""

import ast
import json
import os
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from stacs import receipt
from stacs import register as reg

COLL = "any-collection"
ASSETS = ("data", "thumbnail")

SSH_STUB = r"""#!/bin/bash
last="${@: -1}"
if [ "$last" = "true" ]; then
  echo probe >> "$SSH_CMDS.probes"; exit "${SSH_PROBE_RC:-0}"
fi
echo "$last" >> "$SSH_CMDS"
if [ -n "${SSH_SILENT_SUCCESS:-}" ]; then cat > /dev/null; exit 0; fi
if [ -n "${SSH_TRUNCATE:-}" ]; then
  sed '$d' | /bin/sh -c "$last"
else
  /bin/sh -c "$last"
fi
"""

FAKE_PYPGSTAC = r"""#!/bin/bash
# fake_pypgstac load <kind> <file> --method upsert
# fake_pypgstac load_queryables <file> --collection_ids=<python list literal>
# fake_pypgstac _db query_one 'SELECT current_database()'
# fake_pypgstac _db query_one "WITH gone AS (DELETE ...". The statement is kept in
# $SSH_LOG.removal.sql, which the stub API applies; the answer is how many ids it holds.
if [ "$1" = "_db" ] && [ "${3#WITH gone AS (DELETE FROM pgstac.items }" != "$3" ]; then
  [ "$#" -eq 3 ] && [ "$2" = "query_one" ] || { echo "bad args: $*" >&2; exit 2; }
  echo "removal 1 db=${PGDATABASE:-} pw=${PGPASSWORD:+set}" >> "$SSH_LOG"
  [ "${FAKE_PYPGSTAC_REMOVE_RC:-0}" = 0 ] || exit "$FAKE_PYPGSTAC_REMOVE_RC"
  printf '%s' "$3" > "$SSH_LOG.removal.sql"
  if [ -n "${FAKE_PYPGSTAC_REMOVED+x}" ]; then echo "$FAKE_PYPGSTAC_REMOVED"; exit 0; fi
  python3 -c 'import json,re,sys
print(len(json.loads(re.search(r"\x27(\[.*\])\x27::jsonb", sys.argv[1]).group(1).replace("\x27\x27", "\x27"))))' "$3"
  exit
fi
if [ "$1" = "_db" ]; then
  [ "$#" -eq 3 ] && [ "$2" = "query_one" ] && [ "$3" = "SELECT current_database()" ] \
    || { echo "bad args: $*" >&2; exit 2; }
  echo "db=${PGDATABASE:-}" >> "$SSH_LOG.dbq"
  echo "${FAKE_PYPGSTAC_DB-${PGDATABASE:-}}"
  exit "${FAKE_PYPGSTAC_DB_RC:-0}"
fi
if [ "$1" = "load_queryables" ]; then
  [ "$#" -eq 3 ] && [ "${3#--collection_ids=}" != "$3" ] || { echo "bad args: $*" >&2; exit 2; }
  n=$(wc -l < "$2" | tr -d ' ')
  cp "$2" "$SSH_LOG.queryables.json"
  echo "queryables $n db=${PGDATABASE:-} pw=${PGPASSWORD:+set} ids=${3#--collection_ids=}" >> "$SSH_LOG"
  exit "${FAKE_PYPGSTAC_QUERYABLES_RC:-${FAKE_PYPGSTAC_RC:-0}}"
fi
[ "$1" = "load" ] && [ "$4" = "--method" ] && [ "$5" = "upsert" ] || { echo "bad args: $*" >&2; exit 2; }
n=$(wc -l < "$3" | tr -d ' ')
if [ -n "${FAKE_PYPGSTAC_SAY:-}" ]; then echo "$FAKE_PYPGSTAC_SAY"; fi
head=$(head -c 12 "$3" | tr -d ' \n')
echo "$2 $n db=${PGDATABASE:-} pw=${PGPASSWORD:+set} head=$head" >> "$SSH_LOG"
exit "${FAKE_PYPGSTAC_RC:-0}"
"""


def _item(item_id, collection=COLL, assets=ASSETS):
    return {"type": "Feature", "stac_version": "1.1.0", "id": item_id,
            "collection": collection, "geometry": None, "properties": {},
            "links": [], "assets": {k: {"href": f"https://example.invalid/{k}"}
                                    for k in assets}}


def _collection(collection_id=COLL, links=()):
    return {"type": "Collection", "id": collection_id, "stac_version": "1.1.0",
            "description": "fixture", "license": "proprietary",
            "extent": {}, "links": list(links)}


# =============================================================================
# Harness
# =============================================================================

class _StubAPI:
    def __init__(self):
        self.items = {}
        self.collection = None
        self.searches = []
        self.on_load = None      # fn(api), run once after a collection load is logged
        self.load_log = None
        self.fail = {}           # path -> HTTP status to answer instead
        self.others = []         # ids of other collections /collections lists
        self.collections_page = 100
        self.queryables = {}     # collection id -> {name: fragment}, per-collection rows
        self.global_queryables = {}  # name -> fragment, served for every collection
        self.apply_queryables = True
        self.queryables_applied = 0
        self.filter_off = False  # stac-fastapi-pgstac with its filter extension disabled
        self.gets = []
        self.apply_removal = True
        self.fail_after_removal = False

    def sync(self):
        self._apply_removal()
        if self.on_load and self.load_log and self.load_log.exists() and \
                "collections" in self.load_log.read_text():
            fn, self.on_load = self.on_load, None
            fn(self)
        self._apply_queryables()

    def _apply_removal(self):
        """What pgstac does with the statement: the items named leave the one collection."""
        sql = Path(f"{self.load_log}.removal.sql") if self.load_log else None
        if not (self.apply_removal and sql and sql.exists()):
            return
        coll, ids = _removal(sql.read_text())
        self.items = {k: d for k, d in self.items.items()
                      if not (d["id"] in ids and d["collection"] == coll)}
        if self.fail_after_removal:
            self.fail["/search"] = 503

    def _apply_queryables(self):
        """What pgstac does with a queryables load: the row passed in wins, so a global
        row of each name loaded goes."""
        if not (self.load_log and self.load_log.exists()):
            return
        loads = [l.split() for l in self.load_log.read_text().splitlines()
                 if l.startswith("queryables ")]
        if len(loads) <= self.queryables_applied:
            return
        self.queryables_applied = len(loads)
        if not self.apply_queryables:
            return
        props = json.loads(Path(f"{self.load_log}.queryables.json").read_text())[
            "properties"]
        (cid,) = ast.literal_eval(loads[-1][4][len("ids="):])
        for name in props:
            self.global_queryables.pop(name, None)
        if self.apply_queryables == "take-global-only":
            return
        self.queryables.setdefault(cid, {}).update(json.loads(json.dumps(props)))

    def collection_ids(self):
        own = [self.collection["id"]] if self.collection is not None else []
        return own + list(self.others)

    def served_queryables(self, cid):
        """None for a 404. pgstac's get_queryables is an aggregate, so a collection
        with no rows is served `"properties": null`; stac-fastapi-pgstac 404s only an
        unknown collection, or every collection when its filter extension is off.

        This models research/pgstac_queryables.md, so the tests check stacs against
        that note, not against pgstac itself."""
        if self.filter_off or cid not in self.collection_ids():
            return None
        return {**self.global_queryables, **self.queryables.get(cid, {})}


def _removal(sql):
    """(collection, ids) of a removal statement, read back as Postgres would."""
    m = re.fullmatch(r"WITH gone AS \(DELETE FROM pgstac\.items WHERE collection = "
                     r"'((?:[^']|'')*)' AND id IN \(SELECT jsonb_array_elements_text\("
                     r"'((?:[^']|'')*)'::jsonb\)\) RETURNING 1\) "
                     r"SELECT count\(\*\) / \(count\(\*\) = (\d+)\)::int FROM gone", sql)
    assert m, sql
    ids = json.loads(m[2].replace("''", "'"))
    assert len(ids) == int(m[3]), sql
    return m[1].replace("''", "'"), ids


def _handler(api):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, payload):
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            api.gets.append(self.path)
            api.sync()
            if self.path in api.fail:
                self._send(api.fail[self.path], {"code": "ServerError"})
                return
            path, _, query = self.path.partition("?")
            if path == "/collections":
                ids = api.collection_ids()
                start = int(urllib.parse.parse_qs(query).get("offset", ["0"])[0])
                page = ids[start:start + api.collections_page]
                links = [{"rel": "self", "href": self.path}]
                if start + api.collections_page < len(ids):
                    links.append({"rel": "next", "href":
                                  f"/collections?offset={start + api.collections_page}"})
                self._send(200, {"collections": [{"id": i} for i in page],
                                 "links": links})
                return
            if path == "/queryables":
                # get_queryables(NULL) is NULL while there is no collection: a 404.
                if api.filter_off or not api.collection_ids():
                    self._send(404, {"code": "NotFoundError"})
                else:
                    self._send(200, {"type": "object", "properties": None})
                return
            prefix = "/collections/"
            if path.startswith(prefix) and path.endswith("/queryables"):
                cid = urllib.parse.unquote(path[len(prefix):-len("/queryables")])
                props = api.served_queryables(cid)
                if props is None:
                    self._send(404, {"code": "NotFoundError"})
                else:
                    self._send(200, {"$id": "x", "type": "object",
                                     "properties": props or None})
                return
            prefix = "/collections/"
            if self.path.startswith(prefix) and "/" not in self.path[len(prefix):]:
                c = api.collection
                if c is not None and c["id"] == self.path[len(prefix):]:
                    self._send(200, {**c, "links": [{"rel": "self", "href": "x"}]})
                    return
            self._send(404, {"code": "NotFoundError"})

        def do_POST(self):
            if self.path != "/search":
                self._send(404, {})
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            api.sync()
            if self.path in api.fail:
                self._send(api.fail[self.path], {"code": "ServerError"})
                return
            api.searches.append(body)
            docs = [d for d in api.items.values()
                    if d.get("collection") in body.get("collections", [])]
            if "ids" in body:
                docs = [d for d in docs if d["id"] in set(body["ids"])]
            docs.sort(key=lambda d: d["id"])
            limit = body.get("limit", 10)
            start = int(body.get("token") or 0)
            page = docs[start:start + limit]
            if body.get("fields", {}).get("include") == ["id"]:
                page = [{"id": d["id"]} for d in page]
            else:
                page = [{**d, "links": [{"rel": "self", "href": "x"}]} for d in page]
            links = [{"rel": "self", "href": "x"}]
            if start + limit < len(docs):
                links.append({"rel": "next", "body": {"token": str(start + limit)}})
            self._send(200, {"type": "FeatureCollection", "features": page,
                             "links": links})
    return H


@pytest.fixture
def api():
    a = _StubAPI()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(a))
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    a.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield a
    server.shutdown()
    server.server_close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Stubs on PATH. The network is already loopback-only (conftest.py)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("ssh", SSH_STUB), ("fake_pypgstac", FAKE_PYPGSTAC)):
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SSH_LOG", str(tmp_path / "loads.log"))
    monkeypatch.setenv("SSH_CMDS", str(tmp_path / "ssh_cmds.log"))
    for k in ("SSH_PROBE_RC", "SSH_TRUNCATE", "SSH_SILENT_SUCCESS", "FAKE_PYPGSTAC_RC",
              "FAKE_PYPGSTAC_SAY", "FAKE_PYPGSTAC_QUERYABLES_RC", "FAKE_PYPGSTAC_DB",
              "FAKE_PYPGSTAC_DB_RC", "FAKE_PYPGSTAC_REMOVE_RC", "FAKE_PYPGSTAC_REMOVED"):
        monkeypatch.delenv(k, raising=False)
    # Set for every test, so a test aimed at something else cannot pass because the
    # password check refused first.
    monkeypatch.setenv("STACS_TEST_PW", "not-a-real-password")
    return tmp_path


def _publish(tmp_path, items, collection_id=COLL, before=None):
    bucket = tmp_path / "bucket"
    bucket.mkdir(exist_ok=True)
    links = []
    for doc in items:
        p = bucket / f"{doc['id']}.json"
        p.write_text(json.dumps(doc))
        links.append({"rel": "item", "href": p.as_uri(),
                      "type": "application/json"})
    (bucket / "collection.json").write_text(json.dumps(_collection(collection_id, links)))
    if before is not None:
        before(bucket)
    return bucket


def _transport(**kw):
    t = dict(host="nobody@stub.invalid", db="stacdb", pypgstac=["fake_pypgstac"],
             password_env="STACS_TEST_PW")
    t.update(kw)
    return reg.Transport(**t)


class Run:
    def __init__(self, rc, out, err, tmp_path):
        self.rc, self.out, self.err = rc, out, err
        self.all = out + err
        log = tmp_path / "loads.log"
        self.loads = [] if not log.exists() else [
            tuple(line.split()) for line in log.read_text().splitlines()]
        cmds = tmp_path / "ssh_cmds.log"
        self.writes = 0 if not cmds.exists() else sum(
            1 for line in cmds.read_text().splitlines() if line.startswith("bash -c"))
        probes = tmp_path / "ssh_cmds.log.probes"
        self.probes = 0 if not probes.exists() else len(probes.read_text().splitlines())


def _run(tmp_path, mode, api_url="http://127.0.0.1:9", items=(), collection_id=COLL,
         before=None, transport=True, ids_file=None, dryrun=False, out_dir=None,
         monkeypatch=None, **target):
    bucket = _publish(tmp_path, items, collection_id, before)
    out, err = [], []
    target.setdefault("fetch_workers", 4)
    t = reg.Target(api=api_url, collection_id=target.pop("expect_id", collection_id),
                   bucket_url=target.pop("bucket_url", None) or bucket.as_uri(),
                   transport=_transport() if transport is True else transport,
                   **target)
    rc = reg.run(t, mode, ids_file=ids_file, dryrun=dryrun, out_dir=out_dir,
                 log=lambda m: out.append(str(m)), warn=lambda m: err.append(str(m)))
    return Run(rc, "\n".join(out), "\n".join(err), tmp_path)


def _in_sync(api, items, collection_id=COLL):
    api.collection = _collection(collection_id)
    api.items = {d["id"]: json.loads(json.dumps(d)) for d in items}


def _items(n=3):
    return [_item(f"a{i}") for i in range(n)]


# =============================================================================
# Startup and the published set
# =============================================================================

def test_the_asset_policy_is_said_out_loud_at_startup(env, api):
    """Off is said out loud, or an unaudited run reads as a checked pass."""
    r = _run(env, "all", api.url, items=_items(1), dryrun=True)
    assert r.rc == 0, r.all
    assert "asset audit: none" in r.out
    d = env / "declared"
    d.mkdir()
    r = _run(d, "all", api.url, items=_items(1), dryrun=True, require_asset="data",
             forbid_assets=["legacy"])
    assert "asset audit: require=data forbid=legacy" in r.out


def test_a_collection_id_mismatch_is_refused_before_any_fetch(env):
    r = _run(env, "all", items=_items(2), expect_id="other-collection")
    assert r.rc == 1
    assert "collection id mismatch" in r.err
    assert "fetching 2 item" not in r.out and r.writes == 0


@pytest.mark.parametrize("links, match", [
    ([], "no item links"),
    ([{"rel": "child", "href": "sub/catalog.json"}], "child link"),
])
def test_a_published_collection_that_would_omit_items_is_refused(env, links, match):
    def rewrite(bucket):
        (bucket / "collection.json").write_text(json.dumps(_collection(COLL, links)))
    r = _run(env, "verify", items=[], before=rewrite)
    assert r.rc == 1 and match in r.err, r.all
    assert r.writes == 0


def test_an_unreadable_collection_json_is_refused(env):
    r = _run(env, "verify", items=_items(1),
             before=lambda b: (b / "collection.json").write_text("{trunc"))
    assert r.rc == 1 and "could not read" in r.err


def test_relative_item_hrefs_resolve_against_the_collection(env, api):
    items = _items(2)
    _in_sync(api, items)

    def relative(bucket):
        c = json.loads((bucket / "collection.json").read_text())
        for link in c["links"]:
            link["href"] = "./" + link["href"].rsplit("/", 1)[-1]
        (bucket / "collection.json").write_text(json.dumps(c))

    r = _run(env, "verify", api.url, items, before=relative)
    assert r.rc == 0, r.all
    assert "IN SYNC" in r.out


# =============================================================================
# ids mode input
# =============================================================================

def test_ids_mode_normalises_blank_lines_and_duplicates(env, api):
    ids = env / "ids.txt"
    ids.write_text("a1\n\n  \na1\na0")      # no trailing newline, blank, duplicate
    r = _run(env, "ids", api.url, items=_items(3), ids_file=ids, dryrun=True)
    assert r.rc == 0, r.all
    assert "to register: 2" in r.out


@pytest.mark.parametrize("content", [None, "", "\n \n"])
def test_ids_mode_refuses_a_missing_or_empty_file(env, content):
    ids = env / "ids.txt"
    if content is not None:
        ids.write_text(content)
    r = _run(env, "ids", items=_items(1), ids_file=ids, dryrun=True)
    assert r.rc == 1 and ("missing or empty" in r.err or "no ids" in r.err), r.all


def test_ids_mode_refuses_an_id_with_no_published_link(env):
    ids = env / "ids.txt"
    ids.write_text("a0\nnope\n")
    r = _run(env, "ids", items=_items(1), ids_file=ids)
    assert r.rc == 1 and "no item link" in r.err and "'nope'" in r.err
    assert r.writes == 0


# =============================================================================
# Transport
# =============================================================================

@pytest.mark.parametrize("kw, match", [
    (dict(host="-oProxyCommand=touch /tmp/x"), "invalid ssh host"),
    (dict(host=""), "invalid ssh host"),
    (dict(db="stac; rm -rf /"), "suspicious database name"),
    (dict(password_env="PW=secret"), "must name a variable"),
    (dict(pg_port=0), "invalid pg_port"),
    (dict(pypgstac=[]), "list of words"),
])
def test_a_transport_value_that_could_inject_is_refused_before_anything(env, kw, match):
    r = _run(env, "all", items=_items(1), transport=_transport(**kw))
    assert r.rc == 1 and match in r.err, r.all
    assert "fetching" not in r.out and r.writes == 0


def test_a_writing_mode_needs_a_transport(env):
    r = _run(env, "drift", items=_items(1), transport=None)
    assert r.rc == 1 and "no transport" in r.err


def test_an_unreachable_host_is_refused_before_the_fetch(env, api, monkeypatch):
    monkeypatch.setenv("SSH_PROBE_RC", "255")
    r = _run(env, "all", api.url, items=_items(2))
    assert r.rc == 1 and "cannot reach" in r.err
    assert "fetching 2 item" not in r.out and r.writes == 0


def test_the_remote_script_loads_with_the_validated_db_and_the_password_by_name(env, api):
    """The password reaches pypgstac through PGPASSWORD, expanded on the host from a
    variable NAME; the value itself is in no ssh argument."""
    items = _items(2)
    _in_sync(api, items)
    api.items.clear()
    r = _run(env, "all", api.url, items)
    assert ("collections", "1", "db=stacdb", "pw=set") in [l[:4] for l in r.loads], r.all
    cmds = (env / "ssh_cmds.log").read_text()
    assert "not-a-real-password" not in cmds
    assert "STACS_TEST_PW" in cmds


def test_an_unset_password_variable_fails_on_the_host_and_loads_nothing(env, api, monkeypatch):
    monkeypatch.delenv("STACS_TEST_PW")
    items = _items(1)
    r = _run(env, "all", api.url, items,
             transport=_transport(password_env="STACS_NOT_SET_ANYWHERE"))
    assert r.rc == 1 and "failed on" in r.err
    assert r.loads == []


def test_a_truncated_transfer_is_refused_on_the_receiving_side(env, api, monkeypatch):
    """The sender cannot see a short transfer; only the receiver counts lines."""
    monkeypatch.setenv("SSH_TRUNCATE", "1")
    items = _items(3)
    r = _run(env, "all", api.url, items)
    assert r.rc == 1, r.all
    assert r.loads == [], "pypgstac must not run on a short file"


def test_a_remote_that_exits_0_without_loading_is_a_failure(env, monkeypatch):
    """Whatever made the remote exit 0 -- bash 3.2's EXIT-trap status, a wrapper -- a
    load that did not confirm itself did not happen."""
    monkeypatch.setenv("SSH_SILENT_SUCCESS", "1")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError, match="without confirming"):
        reg.load(_transport(), "collections", [str(p)])


def test_a_launcher_that_reaches_another_database_is_refused_before_it_loads(env, api,
                                                                          monkeypatch,
                                                                          capfd):
    """A launcher that does not pass PGDATABASE on (a container, a wrapper with its own
    DSN) connects somewhere else. The read-back cannot tell when that database already
    serves the same bodies, so the host refuses before pypgstac writes anything."""
    monkeypatch.setenv("FAKE_PYPGSTAC_DB", "otherdb")
    items = _items(2)
    _in_sync(api, items)
    r = _run(env, "all", api.url, items)
    assert r.rc == 1, r.all
    # The host's stderr is the terminal's, as for every remote refusal.
    assert "reached database otherdb, expected stacdb" in capfd.readouterr().err
    assert r.loads == [], "nothing may be loaded into a database that is not `db`"


@pytest.mark.parametrize("got, shown", [("stacdb\r", "$'stacdb\\r'"), ("", "''"),
                                        ("stacdb extra", "stacdb\\ extra")])
def test_a_name_that_only_looks_like_db_is_refused_and_shown_as_it_is(env, monkeypatch,
                                                                      capfd, got, shown):
    """A launcher with a tty ends its line with CRLF. Refused, and the message shows
    the `\r` rather than claiming `stacdb` is not `stacdb`."""
    monkeypatch.setenv("FAKE_PYPGSTAC_DB", got)
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError, match="failed on"):
        reg.load(_transport(), "collections", [str(p)])
    assert f"reached database {shown}, expected stacdb" in capfd.readouterr().err
    assert not (env / "loads.log").exists()


def test_a_database_query_that_fails_loads_nothing(env, api, monkeypatch):
    monkeypatch.setenv("FAKE_PYPGSTAC_DB_RC", "1")
    items = _items(1)
    r = _run(env, "all", api.url, items)
    assert r.rc == 1 and "failed on" in r.err, r.all
    assert r.loads == []


@pytest.mark.parametrize("mark", ["STACS_LOADED 1 collections",
                                  "STACS_LOADED 1 collections otherdb",
                                  "STACS_LOADED 1 collections stacdb extra",
                                  "STACS_LOADED 1 collections stacdb\r",
                                  "STACS_LOADED 1 collections stacdb\x1cother",
                                  "STACS_LOADED 1 collections stacdb\u0085"])
def test_a_mark_that_does_not_name_the_database_is_not_a_load(env, monkeypatch, mark):
    """Python's half of the check, with the host's taken away: the mark must name
    exactly `db`. A line separator Python knows and the shell does not (`\r`, `\x1c`,
    `\x85`) must not cut a longer name down to `db`."""
    monkeypatch.setattr(reg, "remote_script",
                        lambda *a, **k: f"cat > /dev/null; printf '%s\\n' '{mark}'\n")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError, match="without confirming"):
        reg.load(_transport(), "collections", [str(p)])


def test_a_load_says_which_database_it_reached(env):
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    said = []
    assert reg.load(_transport(), "collections", [str(p)], log=said.append) == 1
    assert "reached  : stacdb" in said
    assert (env / "loads.log.dbq").read_text().split() == ["db=stacdb"]


def test_the_real_fire_reaches_the_database_query_and_prints_the_bare_name(capsys):
    """pypgstac's CLI keeps its connection as `_db`, a `PgstacDB`, and fire resolves
    private members. Run fire itself over the words the remote shell would pass, against
    a stub with that shape: the query arrives as one string and the name prints alone."""
    import shlex

    import fire

    asked = []

    class StubDB:
        def query_one(self, query):
            asked.append(query)
            return "stacdb"

    class StubCLI:
        def __init__(self):
            self._db = StubDB()

    script = reg.remote_script(_transport(), "collections", 1)
    line = next(l for l in script.splitlines() if "query_one" in l)
    words = shlex.split(line[line.index("$(") + 2:line.rindex(") || exit 1")])
    assert words[0] == "fake_pypgstac"
    capsys.readouterr()
    fire.Fire(StubCLI, command=words[1:])
    assert asked == ["SELECT current_database()"]
    assert capsys.readouterr().out == "stacdb\n"


@pytest.mark.parametrize("shell", ["/bin/bash", "bash"])
def test_a_missing_env_file_fails_the_load(env, monkeypatch, shell):
    """On bash 3.2 a failed `.` under an EXIT trap exits 0. Run under the system bash
    (3.2 on macOS) and whichever bash is first on PATH."""
    stub = env / "bin" / "ssh"
    stub.write_text(stub.read_text().replace('/bin/sh -c "$last"',
                                             f'{shell} -c "$last"'))
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError):
        reg.load(_transport(env_file=str(env / "no_such.env")), "collections", [str(p)])
    assert not (env / "loads.log").exists(), "pypgstac ran"


def test_the_success_flag_alone_catches_the_bash_3_2_exit(env):
    """The shell layer on its own: with the sentinel check bypassed, the remote still
    exits non-zero on a failed `.` under /bin/bash."""
    import subprocess
    script = reg.remote_script(_transport(env_file=str(env / "no_such.env")),
                               "collections", 1)
    r = subprocess.run(["/bin/bash", "-c", script], input="{}\n", text=True,
                       capture_output=True)
    assert r.returncode != 0 and reg.LOADED_MARK not in r.stdout


def _env_file(env, body):
    p = env / "host.env"
    p.write_text(body)
    return str(p)


@pytest.mark.parametrize("body", ["set +e\n", "set +euo pipefail\n"])
def test_an_env_file_that_turns_errexit_off_cannot_hide_a_failed_load(env, monkeypatch,
                                                                       body):
    """The env file is the caller's code. It runs in the subshell with the load, under
    `set -euo pipefail` reasserted after it, so a failed pypgstac still fails."""
    monkeypatch.setenv("FAKE_PYPGSTAC_RC", "1")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError, match="failed on"):
        reg.load(_transport(env_file=_env_file(env, body)), "collections", [str(p)])


def test_options_are_reasserted_after_the_env_file(env):
    """An env file's `set +e` must not let a failed step before the load (a `cd` into a
    directory that is not there) run pypgstac from the wrong place."""
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError):
        reg.load(_transport(env_file=_env_file(env, "set +e\n"),
                            workdir=str(env / "no_such_dir")), "collections", [str(p)])
    assert not (env / "loads.log").exists()


def test_an_env_file_that_exits_0_cannot_report_a_load(env):
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    with pytest.raises(reg.RegisterError):
        reg.load(_transport(env_file=_env_file(env, "exit 0\n")), "collections", [str(p)])
    assert not (env / "loads.log").exists()


def test_an_env_file_cannot_redirect_the_payload(env):
    """Variables the script keeps are namespaced and readonly: an env file assigning
    them neither loads another file nor deletes it."""
    victim = env / "victim.txt"
    victim.write_text("keep me\n")
    body = (f"t={victim}\nn=1\nok=1\n"
            f"__stacs_tmp={victim} 2>/dev/null || true\n")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    try:
        reg.load(_transport(env_file=_env_file(env, body)), "collections", [str(p)])
    except reg.RegisterError:
        pass
    assert victim.read_text() == "keep me\n"
    log = (env / "loads.log").read_text() if (env / "loads.log").exists() else ""
    # Refused (the readonly assignment fails under -e) or the real payload loaded --
    # never the env file's choice of file.
    assert "head=keepme" not in log, "pypgstac loaded the env file's file"


def test_a_failed_items_load_does_not_claim_nothing_was_committed(env, api, monkeypatch):
    """pypgstac commits items per chunk, so the message must not promise a rollback."""
    items = _items(2)
    calls = {"n": 0}
    real_run = reg.subprocess.run

    def fail_items(cmd, **kw):
        if "load items" in cmd[-1]:
            monkeypatch.setenv("FAKE_PYPGSTAC_RC", "1")
        return real_run(cmd, **kw)

    monkeypatch.setattr(reg.subprocess, "run", fail_items)
    r = _run(env, "all", api.url, items)
    assert r.rc == 1
    assert "may have been committed" in r.err and "re-running is safe" in r.err


def test_a_read_back_failure_returns_1_not_a_traceback(env, api, monkeypatch):
    items = _items(2)

    def boom(*a, **k):
        raise RuntimeError("API request failed after 3 attempts: boom")

    monkeypatch.setattr(reg, "bodies_serving", boom)
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    ids = env / "ids.txt"
    ids.write_text("a0\n")
    r = _run(env, "ids", api.url, items, ids_file=ids)
    assert r.rc == 1 and "could not read back" in r.err


def test_a_failed_load_reports_and_writes_no_items(env, api, monkeypatch):
    monkeypatch.setenv("FAKE_PYPGSTAC_RC", "1")
    r = _run(env, "all", api.url, _items(2))
    assert r.rc == 1 and "failed on" in r.err
    assert [l[0] for l in r.loads] == ["collections"], "items after a failed collection"


def test_remote_script_quotes_every_caller_value():
    t = _transport(env_file="/etc/my env", workdir="/opt/a b", path_prepend="/x y/bin",
                   pg_host="db.example.invalid", pg_port=5433, pg_user="u",
                   pypgstac=["uv", "run", "pypgstac"])
    s = reg.remote_script(t, "items", 3)
    assert ". '/etc/my env'" in s and "cd '/opt/a b'" in s
    assert "export PATH='/x y/bin':\"$PATH\"" in s
    assert "export PGDATABASE=stacdb" in s and "export PGPORT=5433" in s
    assert 'uv run pypgstac load items "$__stacs_tmp" --method upsert || exit 1' in s
    # PG* after the env file, so the validated db is the one loaded.
    assert s.index("export PGDATABASE") > s.index(". '/etc/my env'")


def test_load_with_nothing_to_load_says_so_and_sends_nothing(env):
    msgs = []
    assert reg.load(_transport(), "items", [], log=msgs.append) == 0
    assert "nothing to register" in msgs[0]


# =============================================================================
# Audit before any write; asset rules are declared
# =============================================================================

def test_a_mixed_population_is_refused_before_the_collection_upsert(env, api):
    items = [_item("a0"), _item("a1", collection="some-other-collection")]
    r = _run(env, "all", api.url, items)
    assert r.rc == 1 and "name another collection" in r.err, r.all
    assert r.writes == 0, "refused after a write -- the audit must run first"


@pytest.mark.parametrize("rules, bad_assets, match", [
    (dict(require_asset="thumbnail"), ("data",), "lack asset 'thumbnail'"),
    (dict(forbid_assets=["legacy"]), ("data", "legacy"), "retired asset key"),
])
def test_declared_asset_rules_refuse_before_any_write(env, api, rules, bad_assets, match):
    items = [_item("a0"), _item("a1", assets=bad_assets)]
    r = _run(env, "all", api.url, items, **rules)
    assert r.rc == 1 and match in r.err, r.all
    assert r.writes == 0


def test_a_body_naming_another_id_is_refused_before_any_write(env, api):
    """pgstac upserts by the body's OWN id, so a link a1.json serving a0's body would
    overwrite the registered a0."""
    items = _items(3)
    _in_sync(api, items)

    def swap(bucket):
        (bucket / "a1.json").write_text(json.dumps(items[0]))

    for mode in ("all", "drift"):
        d = env / mode
        d.mkdir()
        r = _run(d, mode, api.url, items, before=swap)
        assert r.rc == 1 and "names id 'a0'" in r.err, (mode, r.all)
        assert r.writes == 0, mode
    ids = env / "ids.txt"
    ids.write_text("a1\n")
    d = env / "ids"
    d.mkdir()
    r = _run(d, "ids", api.url, items, before=swap, ids_file=ids)
    assert r.rc == 1 and "names id 'a0'" in r.err and r.writes == 0


def test_a_duplicated_item_link_is_refused_before_any_fetch(env, api):
    items = _items(2)

    def dup(bucket):
        c = json.loads((bucket / "collection.json").read_text())
        c["links"].append(next(l for l in c["links"] if l["rel"] == "item"))
        (bucket / "collection.json").write_text(json.dumps(c))

    for mode in ("all", "drift", "verify"):
        d = env / mode
        d.mkdir()
        r = _run(d, mode, api.url, items, before=dup)
        assert r.rc == 1 and "more than once" in r.err, (mode, r.all)
        assert "fetching 2" not in r.out and r.writes == 0


# =============================================================================
# verify
# =============================================================================

def test_verify_reports_in_sync_when_bodies_match(env, api):
    """Control: without it, every "changed" assertion could pass on a comparison that
    never matches anything."""
    items = _items()
    _in_sync(api, items)
    r = _run(env, "verify", api.url, items, transport=None)
    assert r.rc == 0, r.all
    assert "IN SYNC: 3 published" in r.out
    assert r.writes == 0


def test_verify_reports_every_direction_and_writes_full_lists(env, api):
    items = _items(4)
    _in_sync(api, items)
    del api.items["a3"]                                   # missing
    api.items["a1"]["properties"] = {"stale": True}       # changed
    api.items["z"] = _item("z")                           # orphaned
    api.collection["description"] = "old"                 # collection changed
    out_dir = env / "report"
    r = _run(env, "verify", api.url, items, transport=None, out_dir=out_dir)
    assert r.rc == 1 and "IN SYNC" not in r.all
    for line in ("1 published item(s) are not registered",
                 "1 registered item(s) differ from the published body",
                 "1 registered item(s) are no longer published",
                 "collection body differs"):
        assert line in r.err, (line, r.all)
    assert (out_dir / "missing.txt").read_text() == "a3\n"
    assert (out_dir / "changed.txt").read_text() == "a1\n"
    assert (out_dir / "orphaned.txt").read_text() == "z\n"
    assert (out_dir / "collection_state.txt").read_text() == "changed\n"


def test_verify_reports_a_collection_that_is_not_registered(env, api):
    items = _items()
    _in_sync(api, items)
    api.collection = None
    r = _run(env, "verify", api.url, items, transport=None)
    assert r.rc == 1 and "collection is not registered" in r.err


def test_verify_fails_when_a_published_body_cannot_be_fetched(env, api, monkeypatch):
    """A body that cannot be read fails the run; it never compares as unchanged."""
    from stacs import catalogue
    monkeypatch.setattr(catalogue.time, "sleep", lambda s: None)
    items = _items()
    _in_sync(api, items)
    r = _run(env, "verify", api.url, items, transport=None,
             before=lambda b: (b / "a2.json").unlink())
    assert r.rc == 1 and "IN SYNC" not in r.all
    assert "fetched 2 of 3" in r.all, r.all


def test_an_id_with_spaces_and_parentheses_round_trips(env, api):
    items = [_item("a (2) b"), _item("plain")]
    _in_sync(api, items)
    api.items["a (2) b"]["properties"] = {"x": 1}

    def encode_spaces_only(bucket):
        c = json.loads((bucket / "collection.json").read_text())
        for link in c["links"]:
            stem = link["href"].rsplit("/", 1)[-1].replace("%28", "(").replace("%29", ")")
            link["href"] = bucket.as_uri() + "/" + stem
        (bucket / "collection.json").write_text(json.dumps(c))

    r = _run(env, "verify", api.url, items, transport=None, before=encode_spaces_only)
    assert r.rc == 1, r.all
    assert "a (2) b" in r.err and "1 registered item(s) differ" in r.err


# =============================================================================
# drift
# =============================================================================

def test_drift_dryrun_lists_a_changed_item_and_writes_nothing(env, api):
    items = _items()
    _in_sync(api, items)
    api.items["a0"]["assets"] = {}
    r = _run(env, "drift", api.url, items, dryrun=True)
    assert r.rc == 0, r.all
    assert "to register: 1" in r.out and "a0" in r.out
    assert r.writes == 0


def test_drift_in_sync_does_nothing(env, api):
    items = _items()
    _in_sync(api, items)
    r = _run(env, "drift", api.url, items)
    assert r.rc == 0 and "already in sync" in r.out, r.all
    assert r.writes == 0


def test_drift_loads_only_the_todo_bodies_and_fails_if_they_do_not_read_back(env, api):
    """drift fetches the WHOLE catalogue to compare it; the loader gets only the to-do
    set. The stub API does not take the load, so the post-register check must fail --
    the guard against a drift that re-registers forever without converging."""
    items = _items(4)
    _in_sync(api, items)
    del api.items["a3"]
    api.items["a0"]["properties"] = {"x": 1}
    r = _run(env, "drift", api.url, items)
    assert [l[:2] for l in r.loads] == [("collections", "1"), ("items", "2")], r.all
    assert r.rc == 1 and "DONE" not in r.out
    assert "not served" in r.err and "differs from the one sent" in r.err, r.all


def test_drift_upserts_a_changed_collection_with_no_item_changes(env, api):
    items = _items()
    _in_sync(api, items)
    api.collection["license"] = "CC-BY-4.0"

    def after(a):
        a.collection = _collection()

    api.load_log, api.on_load = env / "loads.log", after
    r = _run(env, "drift", api.url, items)
    assert "to register: 0" in r.out and "already in sync" not in r.out
    assert [l[:2] for l in r.loads] == [("collections", "1")], r.all
    assert r.rc == 0 and "DONE: 0 item(s)" in r.out


def test_drift_bootstraps_a_collection_the_api_has_never_seen(env, api):
    items = _items(3)

    def after(a):
        _in_sync(a, items)

    api.load_log, api.on_load = env / "loads.log", after
    r = _run(env, "drift", api.url, items)
    assert "to register: 3" in r.out, r.all
    assert [l[:2] for l in r.loads] == [("collections", "1"), ("items", "3")]
    assert r.rc == 0, r.all


def test_drift_rechecks_untouched_items_when_the_collection_changed(env, api):
    """pgstac serves items hydrated against their collection, so a collection upsert
    can change how items NOT in the to-do set read back."""
    items = _items(3)
    _in_sync(api, items)
    api.collection["license"] = "old-license"
    api.items["a0"]["properties"] = {"x": 1}

    def after(a):
        a.collection = _collection()
        a.items["a0"] = json.loads(json.dumps(items[0]))
        a.items["a2"]["properties"] = {"hydrated": "differently"}    # untouched

    api.load_log, api.on_load = env / "loads.log", after
    r = _run(env, "drift", api.url, items)
    assert [l[:2] for l in r.loads] == [("collections", "1"), ("items", "1")], r.all
    assert r.rc == 1 and "DONE" not in r.out
    assert "a2" in r.err


def test_drift_with_a_changed_collection_passes_when_items_read_back_unchanged(env, api):
    """Control for the test above: the full re-check is not merely always red."""
    items = _items(3)
    _in_sync(api, items)
    api.collection["license"] = "old-license"

    def after(a):
        a.collection = _collection()

    api.load_log, api.on_load = env / "loads.log", after
    r = _run(env, "drift", api.url, items)
    assert r.rc == 0, r.all
    assert "OK: every published item is served with the published body" in r.out


# =============================================================================
# all / ids end to end
# =============================================================================

def test_all_succeeds_end_to_end_when_the_api_serves_what_was_sent(env, api):
    """The positive path: writes succeed, the API serves the published bodies."""
    items = _items(3)

    def after(a):
        _in_sync(a, items)

    api.load_log, api.on_load = env / "loads.log", after
    r = _run(env, "all", api.url, items)
    assert r.rc == 0, r.all
    assert [l[:2] for l in r.loads] == [("collections", "1"), ("items", "3")]
    assert "OK: every published item is served with the published body" in r.out
    assert "DONE: 3 item(s)" in r.out


def test_all_dryrun_previews_probes_and_writes_nothing(env, api):
    r = _run(env, "all", api.url, items=_items(4), dryrun=True)
    assert r.rc == 0, r.all
    assert "to register: 4" in r.out and "[dryrun]" in r.out
    assert "fetching 4" not in r.out and r.writes == 0 and r.probes == 1


# A dryrun runs the read-only probes, so a register dryrun that passes says the host and
# the API answered, and a load dryrun the host; one that skipped them would read as a
# connectivity check that never ran (#5).

def _dryrun(env, api_url, mode):
    items = _items(2)
    ids = env / "ids.txt"
    ids.write_text("a1\n")
    return _run(env, mode, api_url, items, dryrun=True,
                ids_file=ids if mode == "ids" else None)


@pytest.mark.parametrize("mode", ["all", "ids", "drift"])
def test_a_dryrun_reaches_the_host_and_the_api_and_says_so(env, api, mode):
    _in_sync(api, _items(2))
    r = _dryrun(env, api.url, mode)
    assert r.rc == 0, r.all
    assert r.probes == 1 and r.writes == 0
    assert "/collections" in api.gets       # `_api_probe` alone: the collection exists
    assert f"[dryrun] reached {api.url} and nobody@stub.invalid" in r.out


@pytest.mark.parametrize("mode", ["all", "ids", "drift"])
def test_a_dryrun_refuses_an_unreachable_host(env, api, monkeypatch, mode):
    _in_sync(api, _items(2))
    monkeypatch.setenv("SSH_PROBE_RC", "255")
    r = _dryrun(env, api.url, mode)
    assert r.rc == 1 and "cannot reach nobody@stub.invalid" in r.err, r.all
    assert "[dryrun] would" not in r.out and r.writes == 0


@pytest.mark.parametrize("mode", ["all", "ids", "drift"])
def test_a_dryrun_refuses_an_api_that_does_not_answer(env, no_retry_sleep, mode):
    r = _dryrun(env, "http://127.0.0.1:9", mode)
    assert r.rc == 1 and "does not answer" in r.err, r.all
    assert "[dryrun] would" not in r.out and r.writes == 0


@pytest.mark.parametrize("kind", ["items", "queryables"])
def test_a_load_dryrun_refuses_an_unreachable_host(env, monkeypatch, kind):
    monkeypatch.setenv("SSH_PROBE_RC", "255")
    said = []
    with pytest.raises(reg.RegisterError, match="cannot reach"):
        if kind == "items":
            p = env / "a0.json"
            p.write_text(json.dumps(_item("a0")))
            reg.load(_transport(), "items", [p], dryrun=True, log=said.append)
        else:
            reg.load_queryables(_transport(), COLL, QUERYABLES, dryrun=True,
                                log=said.append)
    assert "[dryrun] nothing sent" not in said
    assert not (env / "ssh_cmds.log").exists()


def test_ids_registers_exactly_those_and_says_to_verify_after(env, api):
    items = _items(3)

    def after(a):
        _in_sync(a, items)

    api.load_log, api.on_load = env / "loads.log", after
    ids = env / "ids.txt"
    ids.write_text("a2\n")
    r = _run(env, "ids", api.url, items, ids_file=ids)
    assert r.rc == 0, r.all
    assert [l[:2] for l in r.loads] == [("collections", "1"), ("items", "1")]
    assert "run 'verify'" in r.out


# =============================================================================
# The harness itself
# =============================================================================

def test_the_fetcher_cannot_reach_the_network(env):
    """A harness bug that pointed a run at a real bucket must fail the fetch, not fetch
    100k items. Asserted on the reason, because a fake host would fail on DNS whether or
    not the guard were in effect."""
    from stacs.catalogue import fetch_bodies
    out = env / "net"
    out.mkdir()
    failed = fetch_bodies(["https://example.com/collection.json"], out, workers=1,
                          retries=1)
    assert failed == ["https://example.com/collection.json"]
    with pytest.raises(OSError, match="network disabled in tests"):
        import socket
        socket.getaddrinfo("example.com", 443)


@pytest.mark.parametrize("forbid", ["", ",", [""]])
def test_forbid_keys_that_parse_to_nothing_are_refused_before_anything(env, forbid):
    r = _run(env, "all", items=_items(1), forbid_assets=forbid)
    assert r.rc == 1 and "forbid_assets" in r.err
    assert "fetching" not in r.out


def test_an_empty_require_key_is_refused_before_anything(env):
    r = _run(env, "all", items=_items(1), require_asset="")
    assert r.rc == 1 and "require_asset" in r.err
    assert "fetching" not in r.out


# =============================================================================
# The pieces, on their own
# =============================================================================

def _write_item(tmp_path, name, collection=COLL):
    doc = {"id": name, "type": "Feature", "collection": collection,
           "assets": {"data": {"href": f"https://example.invalid/{name}.tif"}}}
    p = tmp_path / f"{name}.json"
    p.write_text(json.dumps(doc, indent=2))          # pretty, to prove compaction
    return p


def test_ndjson_write_one_compact_line_per_item(tmp_path):
    paths = [_write_item(tmp_path, n) for n in ("a", "b", "c")]
    out = tmp_path / "items.ndjson"
    assert reg.ndjson_write([str(p) for p in paths], out) == 3
    lines = out.read_text().splitlines()
    assert len(lines) == 3 and all(json.loads(l)["collection"] == COLL for l in lines)


def test_ndjson_write_skips_blank_lines_and_handles_spaces(tmp_path):
    p = _write_item(tmp_path, "a (2)")
    out = tmp_path / "items.ndjson"
    assert reg.ndjson_write([str(p) + "\n", "", "\n"], out) == 1
    assert json.loads(out.read_text())["id"] == "a (2)"


def test_ndjson_write_raises_on_a_missing_file(tmp_path):
    """A silently-skipped input is a silently-unregistered item."""
    with pytest.raises(FileNotFoundError):
        reg.ndjson_write([str(tmp_path / "nope.json")], tmp_path / "out.ndjson")


def test_ndjson_write_refuses_an_item_from_another_collection(tmp_path):
    """pgstac routes each item by its own `collection` field, so a stale body upserts
    into the PREVIOUS collection successfully, with no error anywhere."""
    paths = [str(_write_item(tmp_path, "good")),
             str(_write_item(tmp_path, "stale", collection="old-collection"))]
    with pytest.raises(reg.RegisterError, match="old-collection"):
        reg.ndjson_write(paths, tmp_path / "out.ndjson", expect_collection=COLL)
    assert reg.ndjson_write(paths, tmp_path / "out2.ndjson") == 2   # opt-in


def test_load_items_refuses_another_collection_before_sending(env):
    p = _write_item(env, "stale", collection="old-collection")
    with pytest.raises(reg.RegisterError, match="old-collection"):
        reg.load(_transport(), "items", [str(p)], expect_collection=COLL)
    assert not (env / "ssh_cmds.log").exists()


def test_load_refuses_more_than_one_collection(env):
    a, b = _write_item(env, "a"), _write_item(env, "b")
    with pytest.raises(reg.RegisterError, match="one collection per load"):
        reg.load(_transport(), "collections", [str(a), str(b)])


def test_load_refuses_when_the_payload_does_not_match_the_paths(env, monkeypatch):
    """Unreachable through ndjson_write today; pinned so a change there cannot make the
    count and the payload disagree silently."""
    p = _write_item(env, "a")
    monkeypatch.setattr(reg, "ndjson_write", lambda paths, out, expect: 0)
    with pytest.raises(reg.RegisterError, match="refusing to load"):
        reg.load(_transport(), "items", [str(p)])
    assert not (env / "ssh_cmds.log").exists()


def test_a_collection_that_does_not_read_back_after_the_write_fails_the_run(env, api):
    """The write succeeded, but the API still serves the old collection body."""
    items = _items(2)
    _in_sync(api, items)
    api.collection["license"] = "old-license"          # and nothing updates it
    r = _run(env, "drift", api.url, items)
    assert [l[:2] for l in r.loads] == [("collections", "1")], r.all
    assert r.rc == 1 and "the collection reads 'changed'" in r.err
    assert "DONE" not in r.out



@pytest.mark.parametrize("kw, match", [
    (dict(chunk=0), "chunk"), (dict(chunk=-1), "chunk"), (dict(chunk="500"), "chunk"),
    (dict(page_size=0), "page_size"), (dict(fetch_workers=True), "fetch_workers"),
])
def test_a_tuning_value_that_would_fail_after_the_write_is_refused_before_it(env, kw,
                                                                            match):
    """`chunk` is first used in the read-back AFTER the upsert, so it is checked first."""
    r = _run(env, "all", items=_items(1), **kw)
    assert r.rc == 1 and match in r.err
    assert "fetching" not in r.out and r.writes == 0



def test_an_api_that_does_not_answer_is_refused_before_any_write(env, monkeypatch):
    """`all` writes before it ever compares, so the API it will verify against is read
    first: a wrong URL would otherwise surface only after the upsert."""
    from stacs import verify
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    r = _run(env, "all", "http://127.0.0.1:9", items=_items(2))
    assert r.rc == 1 and "does not answer" in r.err
    assert r.writes == 0 and "fetching 2" not in r.out



# =============================================================================
# Paths the end-to-end tests above do not reach
# =============================================================================

@pytest.fixture
def no_retry_sleep(monkeypatch):
    from stacs import verify
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)


def test_a_search_that_keeps_failing_is_a_refusal_not_a_traceback(env, api,
                                                                   no_retry_sleep):
    items = _items(2)
    _in_sync(api, items)
    api.fail["/search"] = 503
    r = _run(env, "verify", api.url, items, transport=None)
    assert r.rc == 1 and r.err.startswith("ERROR:") and "failed after" in r.err
    assert "IN SYNC" not in r.out


def test_a_collection_read_that_keeps_failing_is_a_refusal(env, api, no_retry_sleep):
    items = _items(2)
    _in_sync(api, items)
    api.fail["/collections/any-collection"] = 503
    r = _run(env, "verify", api.url, items, transport=None)
    assert r.rc == 1 and "could not compare the registered collection" in r.err


def test_an_unexpected_collection_state_is_refused(env, api, monkeypatch):
    items = _items(1)
    _in_sync(api, items)
    monkeypatch.setattr(reg, "collection_state", lambda *a, **k: "perhaps")
    r = _run(env, "verify", api.url, items, transport=None)
    assert r.rc == 1 and "unexpected collection state 'perhaps'" in r.err


def test_a_collection_json_that_is_not_an_object_is_refused(env):
    r = _run(env, "verify", items=_items(1),
             before=lambda b: (b / "collection.json").write_text("[]"))
    assert r.rc == 1 and "is not a JSON object" in r.err


@pytest.mark.parametrize("kw, match", [
    (dict(api=""), "api must be"),
    (dict(collection_id="  "), "collection_id must be"),
    (dict(bucket_url=None), "bucket_url must be"),
])
def test_target_check_refuses_empty_catalogue_settings(kw, match):
    t = reg.Target(**{**dict(api="http://127.0.0.1:9", collection_id="c",
                             bucket_url="file:///x"), **kw})
    with pytest.raises(reg.RegisterError, match=match):
        t.check()


@pytest.mark.parametrize("mode, ids_file, match", [
    ("bogus", None, "unknown mode 'bogus'"),
    ("ids", None, "needs an ids file"),
])
def test_run_refuses_a_bad_mode_when_called_directly(env, mode, ids_file, match):
    r = _run(env, mode, items=_items(1), ids_file=ids_file)
    assert r.rc == 1 and match in r.err and "fetching" not in r.out


def test_remote_script_refuses_an_unknown_kind():
    with pytest.raises(ValueError, match="unknown load kind"):
        reg.remote_script(_transport(), "catalogs", 1)


def test_the_hosts_own_output_is_relayed_and_the_mark_is_not(env, monkeypatch):
    monkeypatch.setenv("FAKE_PYPGSTAC_SAY", "pypgstac: 1 row upserted")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    said = []
    reg.load(_transport(), "collections", [str(p)], log=said.append)
    assert "pypgstac: 1 row upserted" in said
    assert not any(line.startswith(reg.LOADED_MARK) for line in said)
    assert "loaded   : 1 collections" in said


def test_a_hosts_crlf_output_is_relayed_without_the_cr(env, monkeypatch):
    monkeypatch.setenv("FAKE_PYPGSTAC_SAY", "pypgstac: 1 row upserted\r")
    p = env / "c.json"
    p.write_text(json.dumps(_collection()))
    said = []
    reg.load(_transport(), "collections", [str(p)], log=said.append)
    assert "pypgstac: 1 row upserted" in said


# =============================================================================
# Queryables: the load
# =============================================================================

QUERYABLES = {"lidarbc:delivery": {"type": "string", "title": "LidarBC delivery"}}


def test_queryables_load_for_the_collection_alone_and_never_delete(env):
    said = []
    assert reg.load_queryables(_transport(), COLL, QUERYABLES, log=said.append) == 1
    assert ("queryables", "1", "db=stacdb", "pw=set", f"ids=['{COLL}']") in [
        tuple(line.split()) for line in (env / "loads.log").read_text().splitlines()]
    doc = json.loads((env / "loads.log.queryables.json").read_text())
    assert doc["properties"] == QUERYABLES
    cmds = (env / "ssh_cmds.log").read_text()
    assert "delete_missing" not in cmds and "index_fields" not in cmds
    assert "loaded   : 1 queryables" in said


def test_queryables_dryrun_sends_nothing(env):
    said = []
    assert reg.load_queryables(_transport(), COLL, QUERYABLES, dryrun=True,
                               log=said.append) == 0
    assert "[dryrun] nothing sent" in said
    assert "[dryrun] reached nobody@stub.invalid" in said
    assert not (env / "loads.log").exists() and not (env / "ssh_cmds.log").exists()
    assert (env / "ssh_cmds.log.probes").read_text() == "probe\n"


def test_nothing_declared_sends_nothing(env):
    said = []
    assert reg.load_queryables(_transport(), COLL, {}, log=said.append) == 0
    assert not (env / "ssh_cmds.log").exists()


def test_a_failed_queryables_load_does_not_promise_nothing_was_loaded(env, monkeypatch):
    """One transaction, but a failure reported after the commit leaves it loaded."""
    monkeypatch.setenv("FAKE_PYPGSTAC_RC", "1")
    with pytest.raises(reg.RegisterError, match="after its commit") as e:
        reg.load_queryables(_transport(), COLL, QUERYABLES)
    assert "Nothing was loaded" not in str(e.value)


def test_a_queryables_load_that_does_not_confirm_itself_failed(env, monkeypatch):
    monkeypatch.setenv("SSH_SILENT_SUCCESS", "1")
    with pytest.raises(reg.RegisterError, match="without confirming"):
        reg.load_queryables(_transport(), COLL, QUERYABLES)


def test_a_bad_declaration_is_refused_before_anything_is_sent(env):
    with pytest.raises(reg.RegisterError, match="column"):
        reg.load_queryables(_transport(), COLL, {"datetime": {"type": "string"}})
    assert not (env / "ssh_cmds.log").exists()


@pytest.mark.parametrize("kind, collection_id", [
    ("queryables", None), ("queryables", " "), ("items", COLL), ("collections", COLL)])
def test_a_collection_id_goes_with_a_queryables_load_and_nothing_else(kind,
                                                                      collection_id):
    with pytest.raises(ValueError):
        reg.remote_script(_transport(), kind, 1, collection_id)


@pytest.mark.parametrize("collection_id", [
    COLL, "it's a (test)", 'quo"te', "back\\slash", "café \U0001F600", "[x]", "1"])
def test_the_real_fire_reads_the_collection_ids_as_a_list_of_that_one_id(collection_id):
    """pypgstac is a `fire` CLI. Run fire itself over the words the remote shell would
    pass, after the shell has split them, against a stub with load_queryables'
    signature. A bare word or a number would reach pypgstac as a str or an int."""
    import shlex

    import fire

    class StubCLI:
        def load_queryables(self, file, collection_ids=None, delete_missing=False,
                            index_fields=None):
            return file, collection_ids, delete_missing, index_fields

    script = reg.remote_script(_transport(), "queryables", 1, collection_id)
    line = next(l for l in script.splitlines() if "load_queryables" in l)
    words = shlex.split(line.replace("|| exit 1", ""))
    assert words[0] == "fake_pypgstac"
    got = fire.Fire(StubCLI, command=words[1:])
    assert got == ("$__stacs_tmp", [collection_id], False, None)


# =============================================================================
# Queryables: verify, drift, all, and other collections
# =============================================================================

def _q_in_sync(api, env, items, queryables=QUERYABLES):
    _in_sync(api, items)
    api.queryables[COLL] = json.loads(json.dumps(queryables))
    api.load_log = env / "loads.log"


@pytest.mark.parametrize("mode", ["verify", "drift", "all"])
def test_no_queryables_declared_reads_no_queryables(env, api, mode):
    """A catalogue that declares none runs as it did before queryables existed, even
    on an API that serves none."""
    items = _items(2)
    _in_sync(api, items)
    api.filter_off = True
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    out = env / "report"
    r = _run(env, mode, api.url, items, out_dir=out if mode == "verify" else None)
    assert r.rc == 0, r.all
    assert "queryables : none declared" in r.out
    assert not [g for g in api.gets if "queryables" in g]
    assert "queryables" not in [l[0] for l in r.loads]
    if mode == "verify":
        assert not list(out.glob("queryables_*"))


def test_verify_in_sync_with_a_reordered_enum(env, api):
    q = {"x:kind": {"type": "string", "enum": ["b", "a"]}}
    items = _items(2)
    _q_in_sync(api, env, items, {"x:kind": {"type": "string", "enum": ["a", "b"]}})
    r = _run(env, "verify", api.url, items, queryables=q)
    assert r.rc == 0, r.all
    assert "1 declared queryable(s) served as declared" in r.out


def test_verify_reports_missing_and_changed_queryables(env, api):
    q = {**QUERYABLES, "x:gsd": {"type": "number"}, "x:new": {"type": "string"}}
    items = _items(2)
    _q_in_sync(api, env, items, {**QUERYABLES, "x:gsd": {"type": "integer"}})
    out = env / "report"
    r = _run(env, "verify", api.url, items, queryables=q, out_dir=out)
    assert r.rc == 1
    assert "not served: x:new" in r.err
    assert "different definition: x:gsd" in r.err
    assert (out / "queryables_missing.txt").read_text() == "x:new\n"
    assert (out / "queryables_changed.txt").read_text() == "x:gsd\n"


def test_verify_reads_a_collection_with_no_queryables_as_none_served(env, api):
    items = _items(1)
    _in_sync(api, items)
    r = _run(env, "verify", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "not served: lidarbc:delivery" in r.err


def test_verify_reads_a_404_for_an_existing_collection_as_no_filter_extension(env, api):
    """Read as "none served", it would report every declaration missing, forever."""
    items = _items(1)
    _q_in_sync(api, env, items)
    api.filter_off = True
    r = _run(env, "verify", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "filter extension" in r.err
    assert "DRIFT" not in r.err


def test_verify_of_an_unregistered_collection_reports_its_queryables_missing(env, api):
    items = _items(1)
    r = _run(env, "verify", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "not served: lidarbc:delivery" in r.err
    assert not [g for g in api.gets if "queryables" in g]


def test_verify_refuses_an_unreadable_queryables_document(env, api, no_retry_sleep):
    items = _items(1)
    _q_in_sync(api, env, items)
    api.fail[f"/collections/{COLL}/queryables"] = 500
    r = _run(env, "verify", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "could not compare the served queryables" in r.err


def test_all_loads_collection_then_items_then_queryables_and_verifies(env, api):
    """Queryables last: a queryables load that fails must not hold the items back."""
    items = _items(2)
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    r = _run(env, "all", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert [l[0] for l in r.loads] == ["collections", "items", "queryables"]
    assert "1 declared queryable(s) served as declared" in r.out
    assert api.queryables[COLL] == QUERYABLES


def test_all_does_not_reload_queryables_served_as_declared(env, api):
    """Every pgstac queryables load deletes and reinserts the row, dropping an index an
    operator set on it."""
    items = _items(2)
    _q_in_sync(api, env, items)
    api.on_load = lambda a: _in_sync(a, items)
    r = _run(env, "all", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert [l[0] for l in r.loads] == ["collections", "items"]


def test_all_bootstraps_queryables_into_an_empty_database(env, api):
    """pgstac 404s /queryables while it holds no collection; the probe must not take
    that for a missing filter extension."""
    items = _items(2)
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    r = _run(env, "all", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert "/queryables" in api.gets


def test_queryables_not_served_after_the_load_fail_the_run(env, api):
    items = _items(2)
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    api.apply_queryables = False
    r = _run(env, "all", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "after registering, declared queryable(s)" in r.err


def test_drift_in_sync_with_queryables_writes_nothing(env, api):
    items = _items(2)
    _q_in_sync(api, env, items)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert "already in sync" in r.out and r.writes == 0


def test_drift_loads_queryables_that_are_missing_and_nothing_else(env, api):
    items = _items(2)
    _in_sync(api, items)
    api.load_log = env / "loads.log"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert [l[0] for l in r.loads] == ["collections", "queryables"]


def test_drift_with_queryables_in_sync_does_not_reload_them(env, api):
    items = _items(2)
    _q_in_sync(api, env, items)
    api.items.pop("a1")
    api.on_load = lambda a: _in_sync(a, items)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert [l[0] for l in r.loads] == ["collections", "items"]


def test_drift_dryrun_names_the_queryables_it_would_load(env, api):
    items = _items(1)
    _in_sync(api, items)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES, dryrun=True)
    assert r.rc == 0 and "queryables lidarbc:delivery" in r.out and r.writes == 0


def test_all_dryrun_names_the_queryables(env, api):
    r = _run(env, "all", api.url, items=_items(1), queryables=QUERYABLES, dryrun=True)
    assert r.rc == 0 and "and queryables lidarbc:delivery" in r.out


def test_all_dryrun_does_not_name_queryables_served_as_declared(env, api):
    items = _items(1)
    _in_sync(api, items)
    api.queryables[COLL] = json.loads(json.dumps(QUERYABLES))
    r = _run(env, "all", api.url, items, queryables=QUERYABLES, dryrun=True)
    assert r.rc == 0, r.all
    assert "queryables : 0 missing, 0 changed" in r.out
    assert "and queryables" not in r.out


@pytest.mark.parametrize("mode", ["all", "drift"])
def test_an_api_without_queryables_is_refused_before_any_write(env, api, mode):
    api.others = ["stac-other-a"]
    api.filter_off = True
    r = _run(env, mode, api.url, _items(1), queryables=QUERYABLES)
    assert r.rc == 1 and "does not answer" in r.err and r.writes == 0


def test_a_name_not_served_here_cannot_touch_another_collection_so_none_is_read(
        env, api):
    """pgstac replaces only rows of the name that this collection is served, so a name
    not served here is loaded without reading any other collection."""
    items = _items(1)
    api.others = ["stac-other-a", "stac-other-b"]
    api.queryables["stac-other-b"] = json.loads(json.dumps(QUERYABLES))
    _in_sync(api, items)
    api.load_log = env / "loads.log"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert api.queryables["stac-other-b"] == QUERYABLES
    assert not [g for g in api.gets if "stac-other" in g]


def test_changing_our_own_row_leaves_another_collections_own_row(env, api):
    """Rows for disjoint collections coexist. /collections pages one at a time here, so
    the enumeration has to follow next links to reach the other collections."""
    items = _items(1)
    api.others = ["stac-other-a", "stac-other-b"]
    api.collections_page = 1
    api.queryables["stac-other-b"] = json.loads(json.dumps(QUERYABLES))
    _in_sync(api, items)
    api.queryables[COLL] = {"lidarbc:delivery": {"type": "integer"}}
    api.load_log = env / "loads.log"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert f"/collections/stac-other-b/queryables" in api.gets
    assert api.queryables["stac-other-b"] == QUERYABLES


def test_a_load_that_takes_a_global_queryable_from_others_fails_loudly(env, api):
    """pypgstac replaces a global row of the name with this collection's own, so
    every other collection stops serving it. The API cannot show that before the load;
    after it, the run must not report success."""
    items = _items(1)
    api.others = ["stac-other-a", "stac-other-b"]
    api.collections_page = 1
    api.global_queryables = json.loads(json.dumps(QUERYABLES))
    _in_sync(api, items)
    api.queryables[COLL] = {}
    api.global_queryables["lidarbc:delivery"]["title"] = "global"
    api.load_log = env / "loads.log"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1, r.all
    assert "stac-other-a (lidarbc:delivery lost)" in r.err
    assert "stac-other-b (lidarbc:delivery lost)" in r.err
    assert "re-registering" in r.err and "A global row cannot come back" in r.err
    # Every other write had already been made: queryables come last.
    assert [l[0] for l in r.loads] == ["collections", "queryables"]


def test_other_collections_that_cannot_be_read_refuse_the_queryables_load(
        env, api, no_retry_sleep):
    items = _items(1)
    _in_sync(api, items)
    api.queryables[COLL] = {"lidarbc:delivery": {"type": "integer"}}
    api.others = ["stac-other-a"]
    api.fail["/collections/stac-other-a/queryables"] = 500
    api.load_log = env / "loads.log"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "before loading ours; nothing loaded" in r.err
    assert "queryables" not in [l[0] for l in r.loads]


def _global_row_taken_setup(api, env, items):
    """Our collection is served the name through a global row with another definition,
    so loading ours takes it from stac-other-a."""
    api.others = ["stac-other-a"]
    api.global_queryables = {"lidarbc:delivery": {"type": "integer"}}
    _in_sync(api, items)
    api.load_log = env / "loads.log"


def test_a_load_that_commits_then_reports_failure_still_reports_the_loss(
        env, api, monkeypatch):
    """pypgstac commits, then the connection drops: the next run would find our row
    serving the name as declared and check nothing, so the loss is reported now."""
    items = _items(1)
    _global_row_taken_setup(api, env, items)
    # The fake logs the load, which the stub applies, then exits 1: committed, reported failed.
    monkeypatch.setenv("FAKE_PYPGSTAC_QUERYABLES_RC", "1")
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1
    assert "failed on" in r.err
    assert "stac-other-a (lidarbc:delivery lost)" in r.err


def test_a_failed_reread_of_ours_still_reports_the_loss(env, api, monkeypatch):
    items = _items(1)
    _global_row_taken_setup(api, env, items)
    real = reg.queryables_served
    calls = {"ours": 0}

    def flaky(cid, api_url, session=None):
        if cid == COLL:
            calls["ours"] += 1
            if calls["ours"] == 3:      # before the run, before the load, after it
                raise RuntimeError("API request failed after 3 attempts: boom")
        return real(cid, api_url, session)

    monkeypatch.setattr(reg, "queryables_served", flaky)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1
    assert "could not compare the served queryables" in r.err
    assert "stac-other-a (lidarbc:delivery lost)" in r.err


def test_a_failed_reread_of_the_others_says_the_load_was_made(env, api, monkeypatch):
    items = _items(1)
    _global_row_taken_setup(api, env, items)
    real = reg.queryables_served
    calls = {"other": 0}

    def flaky(cid, api_url, session=None):
        if cid == "stac-other-a":
            calls["other"] += 1
            if calls["other"] == 2:     # before the load, after it
                raise RuntimeError("API request failed after 3 attempts: boom")
        return real(cid, api_url, session)

    monkeypatch.setattr(reg, "queryables_served", flaky)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1
    assert "could not re-read the other collections after the queryables load" in r.err
    assert "before loading ours" not in r.err


def test_queryables_are_not_loaded_when_the_collection_does_not_read_back(env, api):
    """Queryables come after the collection and items are proven."""
    items = _items(1)
    _global_row_taken_setup(api, env, items)
    api.on_load = lambda a: setattr(a, "collection", _collection(COLL) | {"title": "x"})
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1 and "collection reads 'changed'" in r.err
    assert "queryables" not in [l[0] for l in r.loads]
    assert api.served_queryables("stac-other-a") == {"lidarbc:delivery":
                                                     {"type": "integer"}}


def test_only_the_names_that_differ_are_sent(env, api):
    """A name served as declared is not reloaded because another one drifted: the load
    would replace a matching global row, and every other collection would lose it."""
    items = _items(1)
    api.others = ["stac-other-a"]
    api.global_queryables = json.loads(json.dumps(QUERYABLES))
    _in_sync(api, items)
    api.load_log = env / "loads.log"
    q = {**QUERYABLES, "zz:new": {"type": "string"}}
    r = _run(env, "drift", api.url, items, queryables=q)
    assert r.rc == 0, r.all
    sent = json.loads((env / "loads.log.queryables.json").read_text())["properties"]
    assert sorted(sent) == ["zz:new"]
    assert api.served_queryables("stac-other-a") == QUERYABLES


@pytest.mark.parametrize("mode", ["all", "drift"])
def test_a_first_registration_does_not_take_a_matching_global_row(env, api, mode):
    """With the collection not yet registered nothing can be read for it, but a global
    row of the name may exist. Once the collection is loaded, that row serves it as
    declared, so nothing is loaded and the other collection keeps it."""
    items = _items(1)
    api.others = ["stac-other-a"]
    api.global_queryables = json.loads(json.dumps(QUERYABLES))
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    r = _run(env, mode, api.url, items, queryables=QUERYABLES)
    assert r.rc == 0, r.all
    assert "queryables" not in [l[0] for l in r.loads]
    assert api.served_queryables("stac-other-a") == QUERYABLES


def test_a_first_registration_that_takes_a_global_row_fails_loudly(env, api):
    """A global row with a different definition: the load replaces it, and the other
    collection's loss is reported although nothing could be read for ours first."""
    items = _items(1)
    api.others = ["stac-other-a"]
    api.global_queryables = {"lidarbc:delivery": {"type": "integer"}}
    api.load_log, api.on_load = env / "loads.log", lambda a: _in_sync(a, items)
    r = _run(env, "all", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1, r.all
    assert "stac-other-a (lidarbc:delivery lost)" in r.err


def test_another_collections_loss_is_reported_even_when_ours_also_failed(env, api):
    """Ours failing must not hide the other collections' loss: the next run's snapshot
    would no longer hold the name, so no later run could report it."""
    items = _items(1)
    api.others = ["stac-other-a"]
    api.global_queryables = {"lidarbc:delivery": {"type": "integer"}}
    _in_sync(api, items)
    api.load_log = env / "loads.log"
    api.apply_queryables = "take-global-only"
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1
    assert "stac-other-a (lidarbc:delivery lost)" in r.err
    assert "after registering, declared queryable(s)" in r.err


def test_a_load_that_raises_something_else_still_reports_the_loss(env, api, monkeypatch):
    """Any way out after the load is attempted, not only a RegisterError."""
    items = _items(1)
    _global_row_taken_setup(api, env, items)
    real = reg.load_queryables

    def load_then_break(*a, **k):
        real(*a, **k)
        raise OSError("connection reset")

    monkeypatch.setattr(reg, "load_queryables", load_then_break)
    r = _run(env, "drift", api.url, items, queryables=QUERYABLES)
    assert r.rc == 1, r.all
    assert "OSError: connection reset" in r.err
    assert "stac-other-a (lidarbc:delivery lost)" in r.err


def test_a_library_target_with_queryables_none_declares_none(env, api):
    items = _items(1)
    _in_sync(api, items)
    r = _run(env, "verify", api.url, items, queryables=None)
    assert r.rc == 0, r.all
    assert "queryables : none declared" in r.out


def test_a_definition_another_collection_still_serves_but_changed_is_reported(
        monkeypatch):
    """pgstac 0.9.x could serve a name to one collection from its own row merged with a
    global one, so taking the global row changes the definition rather than removing it."""
    t = reg.Target(api="https://api.example.invalid", collection_id=COLL,
                   bucket_url="https://bucket.example.invalid", queryables=QUERYABLES)
    monkeypatch.setattr(reg, "_others_queryables",
                        lambda target, names: {"stac-other-a": {"lidarbc:delivery": "d2"}})
    msg = reg._others_damage(t, {"stac-other-a": {"lidarbc:delivery": "d1"}})
    assert "stac-other-a (lidarbc:delivery changed)" in msg
    assert reg._others_damage(t, {"stac-other-a": {"lidarbc:delivery": "d2"}}) is None


# =============================================================================
# The receipt rule on a Target -- how `verify` and the pre-write audit see it
# =============================================================================

def _target(**changes):
    base = dict(api="http://api.example.invalid", collection_id="any-collection",
                bucket_url="file:///bucket.example.invalid")
    return reg.Target(**{**base, **changes})


def test_describe_rules_says_when_receipts_are_required():
    """The banner is read by an operator deciding whether a run checked what they expected,
    and the no-rules wording is unchanged when they are not required."""
    assert reg.describe_rules(_target()) == \
        "none (no require_asset / forbid_assets declared)"
    assert reg.describe_rules(_target(require_receipt=True)) == \
        "none (no require_asset / forbid_assets declared), receipts required"
    assert reg.describe_rules(_target(require_asset="data", require_receipt=True)) == \
        "require=data forbid=-, receipts required"


@pytest.mark.parametrize("bad", ["false", "true", 1, 0, None])
def test_a_target_refuses_a_non_boolean_require_receipt(bad):
    """A string is truthy, so "false" would turn the check on while reading as off."""
    with pytest.raises(reg.RegisterError, match="require_receipt must be True or False"):
        _target(require_receipt=bad).check()


def test_a_target_accepts_the_two_real_booleans():
    for value in (True, False):
        _target(require_receipt=value).check()


# =============================================================================
# The receipt axis in verify -- stacs' own verdicts, on the `changed` set
# =============================================================================

TIME = "2026-11-08T00:00:00Z"
CK_A = receipt.multihash("c" * 64)
CK_B = receipt.multihash("d" * 64)


def _receipt_doc(seed=None, time=TIME):
    """A receipt this package would publish. `seed` changes the recipe, and therefore the
    recipe_id, which is how a fixture gets two different recipes."""
    return {"output": {"name": "an-output", "scope": None, "receipt_version": "1.0.0",
                       "schema": None},
            "recipe": {"code": {}, "config": {"files": {}, "settings": {}},
                       "inputs": {}, "seed": seed, "recipe_id": None},
            "result": {"fingerprint": {}, "parts": {}, "summary": {},
                       "tolerance": {"tables": {}, "summary": {}}},
            "context": {"time": time}}


def _receipt_bytes(tmp_path, doc):
    """(bytes, digest, recipe_id) for a receipt as `write` produces it.

    The recipe_id is read BACK rather than taken from `doc`: `write` recomputes it from the
    recipe, which is the whole point of it doing so. A fixture that asserted its own id would
    be testing the constant it wrote, and an item claiming an id the receipt does not have is
    exactly what `inconsistent` is for -- which is how this fixture was wrong first time, and
    the code was right.
    """
    scratch = tmp_path / "scratch_receipt.json"
    digest = receipt.write(doc, scratch)
    data = scratch.read_bytes()
    recipe_id = receipt.read(scratch)["recipe"]["recipe_id"]
    scratch.unlink()
    return data, digest, recipe_id


def _item_with_receipt(item_id, digest, recipe_id, data_checksum=CK_A, time=TIME):
    item = _item(item_id)
    item["stac_extensions"] = [receipt.FILE_EXTENSION_URL, receipt.PROCESSING_EXTENSION_URL,
                               receipt.EXTENSION_URL]
    item["properties"] = {"receipt:recipe_id": recipe_id, "processing:datetime": time}
    item["assets"]["data"]["file:checksum"] = data_checksum
    # Its OWN href, not a shared "receipt.json": the harness publishes every item flat, so a
    # filename convention would give every item one receipt and the fixtures could not tell
    # the verdicts apart. The contract is the asset link anyway.
    item["assets"]["receipt"] = {"href": f"{item_id}_receipt.json",
                                 "type": "application/json", "roles": ["metadata"],
                                 "file:checksum": receipt.multihash(digest)}
    return item


def _receipt_run(env, api, published, served, data=None, **target):
    """Publish `published` with `data` as every item's receipt, serve `served`, run verify."""
    def write_receipts(bucket):
        for doc in published:
            (bucket / f"{doc['id']}_receipt.json").write_bytes(data)

    _in_sync(api, served)
    return _run(env, "verify", api.url, items=published, transport=None,
                before=write_receipts if data is not None else None,
                require_receipt=True, **target)


def _edited(item):
    """The same item with a change the receipt says nothing about."""
    other = json.loads(json.dumps(item))
    other["properties"]["an_unrelated_edit"] = 1
    return other


def test_an_item_whose_recipe_is_unchanged_is_reported_as_a_body_only_difference(env, api):
    """The common case the review named: a bbox fix or a link edit changes the body and not
    the recipe. An operator must not read `same` as "no drift" -- the DRIFT line is still
    there -- so the wording says which axis agreed."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid)]
    r = _receipt_run(env, api, published, [_edited(published[0])], data=data)
    assert "1 same" in r.out, r.out
    assert "differ in something the receipt does not describe" in r.err, r.err
    assert "DRIFT: 1 registered item(s) differ" in r.err, r.err


def test_an_item_built_again_from_one_recipe_is_reported_as_rebuilt(env, api):
    """THE case the issue exists for: told apart from a change, which a body digest cannot
    do."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid, data_checksum=CK_A)]
    served = [_item_with_receipt("a0", digest, rid, data_checksum=CK_B)]
    r = _receipt_run(env, api, published, served, data=data)
    assert "1 rebuilt" in r.out, r.out
    assert "built again" in r.err, r.err
    assert "assets[data].file:checksum" in r.err, r.err
    assert r.rc == 1


def test_an_item_whose_recipe_moved_is_reported_as_changed(env, api):
    """The served item names a recipe the published one does not: the data changed."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    _, _, other_rid = _receipt_bytes(env, _receipt_doc(seed=7))
    assert other_rid != rid, "a different recipe must give a different id"
    published = [_item_with_receipt("a0", digest, rid)]
    served = [_item_with_receipt("a0", digest, other_rid)]
    r = _receipt_run(env, api, published, served, data=data)
    assert "1 changed" in r.out, r.out
    assert "name a different recipe" in r.err, r.err
    assert r.rc == 1


def test_an_item_that_claims_a_recipe_its_receipt_does_not_have_is_inconsistent(env, api):
    """Never reported as agreement: if the item and the receipt beside it were written by
    things that did not read each other, neither side's provenance means anything. This is the
    shape a hand-written fixture takes by accident, which is how it was found."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    _, _, other_rid = _receipt_bytes(env, _receipt_doc(seed=7))
    published = [_item_with_receipt("a0", digest, other_rid)]
    r = _receipt_run(env, api, published, [_edited(published[0])], data=data)
    assert "1 inconsistent" in r.out, r.out
    assert "disagree with the receipt they link" in r.err, r.err
    assert r.rc == 1


def test_a_receipt_the_mapping_refuses_marks_its_item_inconsistent(env, api):
    """A receipt that is valid to the form and still has no item fields: the form's pattern
    admits month 13, so `write` publishes it, and the mapping refuses an instant that does not
    exist. The item is marked with the reason and the run goes on -- never `same`, which
    would be agreement with a receipt that maps to nothing."""
    never = "2026-13-08T00:00:00Z"
    data, digest, rid = _receipt_bytes(env, _receipt_doc(time=never))
    published = [_item_with_receipt("a0", digest, rid, time=never)]
    r = _receipt_run(env, api, published, [_edited(published[0])], data=data)
    assert "1 inconsistent" in r.out, r.out
    assert "maps to no item fields (time_not_utc)" in r.err, r.err
    assert r.rc == 1


def test_a_receipt_whose_digest_does_not_match_the_item_is_inconsistent(env, api):
    """The check that the receipt read is the one the item claims. Without it, a receipt
    fetched by convention could belong to anything."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", "e" * 64, rid)]  # a checksum for other bytes
    r = _receipt_run(env, api, published, [_edited(published[0])], data=data)
    assert "1 inconsistent" in r.out, r.out
    assert "hashes to" in r.err, r.err
    assert r.rc == 1


def test_a_receipt_that_cannot_be_read_marks_its_item_and_never_reads_as_agreement(env, api):
    """An unread receipt is never agreement -- but it marks its own item rather than ending
    the run. Over a catalogue's worth of fetches a partial failure is close to certain, and
    aborting here used to throw away the drift answer the operator ran `verify` for, stderr
    summary included (round 1)."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid)]
    r = _receipt_run(env, api, published, [_edited(published[0])])  # no receipts published
    assert r.rc == 1
    assert "1 inconsistent" in r.out, r.out
    assert "its receipt could not be read" in r.err, r.err
    # The run still answered the question it was asked.
    assert "DRIFT: 1 registered item(s) differ" in r.err, r.err


def test_one_unreadable_receipt_does_not_cost_the_other_items_verdicts(env, api):
    """The reason the loop marks rather than raises: a0's missing receipt must not take a1's
    verdict with it."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid, data_checksum=CK_A),
                 _item_with_receipt("a1", digest, rid, data_checksum=CK_A)]
    served = [_item_with_receipt("a0", digest, rid, data_checksum=CK_B),
              _item_with_receipt("a1", digest, rid, data_checksum=CK_B)]

    def only_a1s_receipt(bucket):
        (bucket / "a1_receipt.json").write_bytes(data)

    _in_sync(api, served)
    r = _run(env, "verify", api.url, items=published, transport=None,
             before=only_a1s_receipt, require_receipt=True)
    assert "1 rebuilt" in r.out and "1 inconsistent" in r.out, r.out
    assert r.rc == 1


def test_an_item_whose_roles_are_not_a_list_gets_a_verdict_and_the_run_goes_on(env, api):
    """Issue #17. `receipt_href` read `roles` with `or []`, so `roles: 7` raised `TypeError`
    out of `_receipt_verdicts`, which catches only `ReceiptError`: one malformed item ended
    `verify` with a traceback and no drift answer. It now links no receipt, which this
    catalogue declares it carries, and a1 still gets its verdict."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    bad = _item_with_receipt("a0", digest, rid)
    bad["assets"]["receipt"]["roles"] = 7
    published = [bad, _item_with_receipt("a1", digest, rid, data_checksum=CK_A)]
    served = [_edited(bad), _item_with_receipt("a1", digest, rid, data_checksum=CK_B)]
    r = _receipt_run(env, api, published, served, data=data)
    assert "Traceback" not in r.err, r.err
    assert "1 rebuilt" in r.out and "1 inconsistent" in r.out, r.out
    assert "links no receipt" in r.err, r.err
    assert r.rc == 1


def test_an_absolute_asset_href_is_matched_to_its_part_against_the_items_own_url(env, api):
    """Issue #17. A catalogue that publishes absolute hrefs had no asset naming a part, so the
    asset half of the check compared nothing and a contradicting `file:checksum` read `same`.
    `verify` passes each item's own URL, the one it resolves the receipt href against."""
    doc = _receipt_doc()
    doc["result"]["parts"] = {"a0.tif": {"sha256": "c" * 64, "bytes": 12}}
    data, digest, rid = _receipt_bytes(env, doc)
    item = _item_with_receipt("a0", digest, rid, data_checksum=CK_B)   # the part says CK_A
    item["assets"]["data"]["href"] = (env / "bucket" / "a0.tif").as_uri()
    r = _receipt_run(env, api, [item], [_edited(item)], data=data)
    assert "1 inconsistent" in r.out, r.out
    assert "assets[data].file:checksum" in r.err, r.err
    assert r.rc == 1


def test_an_absolute_asset_href_that_agrees_with_its_part_reads_same(env, api):
    """The control: the match must not make good items inconsistent."""
    doc = _receipt_doc()
    doc["result"]["parts"] = {"a0.tif": {"sha256": "c" * 64, "bytes": 12}}
    data, digest, rid = _receipt_bytes(env, doc)
    item = _item_with_receipt("a0", digest, rid, data_checksum=CK_A)
    item["assets"]["data"]["href"] = (env / "bucket" / "a0.tif").as_uri()
    item["assets"]["data"]["file:size"] = 12
    r = _receipt_run(env, api, [item], [_edited(item)], data=data)
    assert "1 same" in r.out, r.out


def test_an_item_from_a_migrated_receipt_is_inconsistent_as_the_audit_says(env, api):
    """Issue #17, decided at the gate: `require_receipt` admits only items that carry a recipe
    identity, and `verify` only runs this axis under it. The item agrees with its migrated
    receipt, so `item_verdict` alone says `same`; the audit refuses it before a write, and
    `verify` now says the same thing in the same words rather than passing it."""
    doc = _receipt_doc()
    doc["output"]["migrated_from"] = "manifest.json"
    data, digest, rid = _receipt_bytes(env, doc)
    assert rid is None, "a migrated receipt holds no recipe identity"
    item = _item_with_receipt("a0", digest, None)
    del item["properties"]["receipt:recipe_id"]
    item["stac_extensions"].remove(receipt.EXTENSION_URL)
    r = _receipt_run(env, api, [item], [_edited(item)], data=data)
    assert "1 inconsistent" in r.out, r.out
    assert receipt.NO_RECIPE_IDENTITY in r.err, r.err
    assert r.rc == 1


def test_a_receipt_href_that_is_not_a_url_marks_its_item_and_the_run_goes_on(env, api):
    """Round 2. `receipt_asset` takes any non-empty string as the href, and the `urljoin`
    against the item's URL raised `ValueError` on one no parser reads, past `run`'s
    `except RegisterError`: the run ended naming no item. Round 1 had fixed this shape for
    asset hrefs in `item_verdict` and not here, the other caller of the same parse."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    bad = _item_with_receipt("a0", digest, rid)
    bad["assets"]["receipt"]["href"] = "https://[bad/a0_receipt.json"
    published = [bad, _item_with_receipt("a1", digest, rid, data_checksum=CK_A)]
    served = [_edited(bad), _item_with_receipt("a1", digest, rid, data_checksum=CK_B)]
    r = _receipt_run(env, api, published, served, data=data)
    assert "Traceback" not in r.err, r.err
    assert "1 rebuilt" in r.out and "1 inconsistent" in r.out, r.out
    assert "not a URL" in r.err, r.err
    assert r.rc == 1


def test_an_item_that_links_no_receipt_is_refused_when_the_catalogue_declares_them(env, api):
    published = [_item("a0")]
    r = _receipt_run(env, api, published, [_edited(published[0])])
    assert r.rc == 1
    assert "links no receipt" in r.err, r.err


def test_the_axis_is_skipped_when_nothing_differs(env, api):
    """No `changed` id is no question to ask, and it must not cost a fetch."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid)]
    r = _receipt_run(env, api, published, published, data=data)
    assert "nothing to compare" in r.out, r.out
    assert r.rc == 0, r.all


def test_the_axis_is_skipped_when_the_collection_is_not_registered(env, api):
    """Every id reads `missing` then, so there is no served side to be the other half -- and
    on a 102,460-item catalogue the fetch would be the whole catalogue over again."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid)]
    api.collection = None
    api.items = {}
    r = _run(env, "verify", api.url, items=published, transport=None, require_receipt=True)
    assert "skipped, the collection is not registered" in r.out, r.out


def test_a_catalogue_that_declares_no_receipts_says_so(env, api):
    """Said out loud, like the asset policy: a run that checked nothing must not read as a
    checked pass."""
    r = _run(env, "verify", api.url, items=_items(1), transport=None)
    assert "receipts   : none declared" in r.out, r.out


def test_the_verdict_lists_are_written_to_the_out_dir(env, api):
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published = [_item_with_receipt("a0", digest, rid, data_checksum=CK_A)]
    served = [_item_with_receipt("a0", digest, rid, data_checksum=CK_B)]
    out_dir = env / "out"
    _receipt_run(env, api, published, served, data=data, out_dir=str(out_dir))
    assert (out_dir / "receipts_rebuilt.txt").read_text().split() == ["a0"]
    assert (out_dir / "receipts_changed.txt").read_text() == ""


def test_two_items_that_link_one_receipt_are_not_all_reported_inconsistent(env, api):
    """Round 2b, measured 5/5 before the fix. `_receipt_verdicts` is the first call site in
    the package whose URL list can legitimately repeat: two items may share a receipt. One
    worker per URL meant two workers writing the same `.part` path and racing the rename, so
    the loser reported a failure for a body that was correctly on disk -- and every item
    linking it read `inconsistent` with a non-zero status, on good data.

    The fixtures elsewhere give each item its own receipt href precisely to avoid this, which
    is what kept three rounds from seeing it: the one shape they steer around is the one that
    failed.
    """
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published, served = [], []
    for i in range(6):
        item = _item_with_receipt(f"a{i}", digest, rid, data_checksum=CK_A)
        # One shared receipt for every item, which the contract allows.
        item["assets"]["receipt"]["href"] = "receipt.json"
        published.append(item)
        other = _item_with_receipt(f"a{i}", digest, rid, data_checksum=CK_B)
        other["assets"]["receipt"]["href"] = "receipt.json"
        served.append(other)

    def one_shared_receipt(bucket):
        (bucket / "receipt.json").write_bytes(data)

    _in_sync(api, served)
    r = _run(env, "verify", api.url, items=published, transport=None,
             before=one_shared_receipt, require_receipt=True)
    assert "6 rebuilt" in r.out, r.out
    assert "0 inconsistent" in r.out, r.out


def test_fetch_bodies_refuses_a_repeated_url_rather_than_reporting_a_false_failure(tmp_path):
    """The harness half of the fix. A caller that did not mean to repeat a URL has a bug of
    its own, and the old behaviour was to report one of them failed while writing the body
    correctly -- a silent wrong answer. `_receipt_verdicts` dedupes before calling, because
    there the repetition is legitimate."""
    from stacs.catalogue import fetch_bodies
    src = tmp_path / "x.json"
    src.write_text("{}")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="appear more than once"):
        fetch_bodies([src.as_uri(), src.as_uri()], out)


def test_every_changed_id_gets_a_verdict_across_batches(env, api, monkeypatch):
    """The post-condition on the aggregate, asserted because the batching makes it worth
    asserting rather than reading: an id dropped between batches would be absent from a
    summary that still looked complete -- the same shape as the defects the reviews kept
    finding, one level up.

    `chunk=2` over five changed items exercises three batches; the suite otherwise only ever
    runs one.
    """
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    published, served = [], []
    for i in range(5):
        published.append(_item_with_receipt(f"a{i}", digest, rid, data_checksum=CK_A))
        served.append(_item_with_receipt(f"a{i}", digest, rid, data_checksum=CK_B))

    def write_receipts(bucket):
        for doc in published:
            (bucket / f"{doc['id']}_receipt.json").write_bytes(data)

    _in_sync(api, served)
    r = _run(env, "verify", api.url, items=published, transport=None,
             before=write_receipts, require_receipt=True, chunk=2)
    assert "5 rebuilt" in r.out, r.out
    assert "0 inconsistent" in r.out, r.out
    # Three batches, each fetching its own receipts.
    assert r.out.count("receipt(s) for") == 3, r.out


# =============================================================================
# An href a published body supplies stays in its base's scheme family (#19)
# =============================================================================

@pytest.fixture
def http_bucket(env):
    """`env/bucket`, which `_publish` writes, served over loopback http: the shape of a real
    catalogue, where every other test here serves it as file://."""
    import functools
    from http.server import SimpleHTTPRequestHandler

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0),
                                 functools.partial(Quiet, directory=str(env / "bucket")))
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def reads(monkeypatch):
    """Every URL `fetch_bodies` reads, so a test can say a local file was never opened
    rather than infer it from a verdict."""
    from stacs import catalogue
    seen, real = [], catalogue._read_url

    def recording(url, timeout):
        seen.append(url)
        return real(url, timeout)

    monkeypatch.setattr(catalogue, "_read_url", recording)
    return seen


def _relative_links(bucket):
    """Item links relative to the collection, as a self-contained catalogue writes them."""
    path = bucket / "collection.json"
    coll = json.loads(path.read_text())
    for link in coll["links"]:
        if link.get("rel") == "item":
            link["href"] = link["href"].rsplit("/", 1)[-1]
    path.write_text(json.dumps(coll))


def test_a_receipt_href_to_a_local_file_is_never_read_from_an_http_catalogue(
        env, api, http_bucket, reads):
    """Issue #19. An item served over http linking `file:///...` as its receipt had that
    file read, hashed and reported on. The local file here is a valid receipt the item's
    checksum agrees with, so reading it would give `rebuilt`."""
    data, digest, rid = _receipt_bytes(env, _receipt_doc())
    local = env / "local_receipt.json"
    local.write_bytes(data)
    bad = _item_with_receipt("a0", digest, rid, data_checksum=CK_A)
    bad["assets"]["receipt"]["href"] = local.as_uri()
    good = _item_with_receipt("a1", digest, rid, data_checksum=CK_A)
    served = [_item_with_receipt(i, digest, rid, data_checksum=CK_B) for i in ("a0", "a1")]

    def before(bucket):
        _relative_links(bucket)
        (bucket / "a1_receipt.json").write_bytes(data)

    _in_sync(api, served)
    r = _run(env, "verify", api.url, items=[bad, good], transport=None, before=before,
             require_receipt=True, bucket_url=http_bucket)
    assert "Traceback" not in r.err, r.err
    assert "1 rebuilt" in r.out and "1 inconsistent" in r.out, r.out
    assert "scheme" in r.err and local.as_uri() in r.err, r.err
    assert reads and not [u for u in reads if u.lower().lstrip().startswith("file")], reads
    assert r.rc == 1


@pytest.mark.parametrize("mode, dryrun", [("all", False), ("ids", False), ("drift", False),
                                          ("verify", False), ("all", True)])
def test_an_item_link_to_a_local_file_refuses_an_http_catalogue(
        env, api, http_bucket, reads, mode, dryrun):
    """Issue #19, the larger site: a collection served over http linking an item as
    `file:///...` had that file read wherever a run fetched it (`all`, `drift`, `verify`, and
    `ids` when the ids file names it), and upserted by `all`, `drift` or such an `ids` -- a
    local file served by the API. Now refused in every mode, a dryrun and an `ids` that does
    not name it included, before any item is fetched or anything is written."""
    local = env / "elsewhere" / "a9.json"
    local.parent.mkdir()
    local.write_text(json.dumps(_item("a9")))
    items = _items(2)

    def before(bucket):
        _relative_links(bucket)
        path = bucket / "collection.json"
        coll = json.loads(path.read_text())
        coll["links"].append({"rel": "item", "href": local.as_uri(),
                              "type": "application/json"})
        path.write_text(json.dumps(coll))

    # `ids` names an item the link list holds legitimately: the whole run is refused all the
    # same, since a link list carrying a local file is not one to read from. A dryrun is
    # refused too, before it probes the host.
    ids = None
    if mode == "ids":
        ids = env / "ids.txt"
        ids.write_text("a0\n")
    _in_sync(api, items)
    r = _run(env, mode, api.url, items=items, before=before, bucket_url=http_bucket,
             transport=None if mode == "verify" else True, ids_file=ids, dryrun=dryrun)
    assert r.rc != 0, r.all
    assert "Traceback" not in r.err, r.err
    assert "scheme" in r.err and local.as_uri() in r.err, r.err
    assert r.writes == 0 and r.loads == [] and r.probes == 0, (r.writes, r.loads, r.probes)
    assert not [u for u in reads if u.startswith("file")], reads


def test_an_http_catalogue_with_relative_item_links_still_verifies(env, api, http_bucket):
    """The guard's other side: a catalogue served over http, linking its items relative to
    itself, is read exactly as before. (A relative receipt over http is item `a1` in the
    receipt test above.)"""
    items = _items(2)
    _in_sync(api, items)
    r = _run(env, "verify", api.url, items=items, transport=None,
             before=_relative_links, bucket_url=http_bucket)
    assert r.rc == 0, r.all


# =============================================================================
# remove: named items, one collection, all or nothing
# =============================================================================

def _remove(tmp_path, api, ids, published, dryrun=False, collection_id=COLL, transport=True,
            text=None, before=None, **target):
    """`remove` with `ids` in the file, over a published collection linking `published`."""
    bucket = _publish(tmp_path, published, collection_id, before)
    f = tmp_path / "ids.txt"
    f.write_bytes(("".join(f"{i}\n" for i in ids) if text is None else text).encode())
    api.load_log = tmp_path / "loads.log"
    out, err = [], []
    t = reg.Target(api=target.pop("api_url", api.url),
                   collection_id=target.pop("expect_id", collection_id),
                   bucket_url=bucket.as_uri(),
                   transport=_transport() if transport is True else transport, **target)
    rc = reg.remove(t, f, dryrun=dryrun, log=lambda m: out.append(str(m)),
                    warn=lambda m: err.append(str(m)))
    return Run(rc, "\n".join(out), "\n".join(err), tmp_path)


def _sent(tmp_path):
    return _removal((tmp_path / "loads.log.removal.sql").read_text())


def test_remove_takes_out_exactly_the_named_ids(env, api):
    items = _items(5)
    _in_sync(api, items)
    r = _remove(env, api, ["a1", "a3"], [items[0], items[2], items[4]])
    assert r.rc == 0, r.all
    assert sorted(api.items) == ["a0", "a2", "a4"]
    assert _sent(env) == (COLL, ["a1", "a3"])
    assert r.loads == [("removal", "1", "db=stacdb", "pw=set")]
    assert "DONE: 2 item(s) removed" in r.out
    # The collection row is never written or removed.
    assert api.collection == _collection(COLL)


def test_remove_leaves_the_same_id_in_another_collection(env, api):
    items = _items(2)
    _in_sync(api, items)
    api.items["other"] = _item("a1", collection="elsewhere")
    r = _remove(env, api, ["a1"], items[:1])
    assert r.rc == 0, r.all
    assert sorted((d["collection"], d["id"]) for d in api.items.values()) == \
        [(COLL, "a0"), ("elsewhere", "a1")]


def test_remove_does_not_touch_an_orphan_it_was_not_given(env, api):
    items = _items(4)
    _in_sync(api, items)
    r = _remove(env, api, ["a2"], items[:2])      # a3 is orphaned too
    assert r.rc == 0, r.all
    assert sorted(api.items) == ["a0", "a1", "a3"]


def test_remove_refuses_an_id_the_collection_still_links(env, api):
    """One linked id among good ones refuses the lot."""
    items = _items(4)
    _in_sync(api, items)
    r = _remove(env, api, ["a1", "a2", "a3"], items[:2])
    assert r.rc == 1
    assert "1 of the 3 id(s) are still linked" in r.err and "a1" in r.err
    assert (r.writes, r.probes, len(api.items)) == (0, 0, 4)


def test_remove_compares_the_id_not_the_href(env, api):
    """A linked id whose href is percent-encoded is still that id."""
    items = [_item("a b"), _item("c")]
    _in_sync(api, items)
    r = _remove(env, api, ["a b"], items)
    assert r.rc == 1 and "still linked" in r.err
    assert r.writes == 0


@pytest.mark.parametrize("item_id, href", [
    ("a(1)", "a%281%29.json"), ("é", "%C3%A9.json"), ("a+b", "a%2Bb.json"),
    ("a:b", "a%3Ab.json"), ("a%2Bb", "a%2Bb.json"), ("a b", "x/a%20b.json"),
    ("a%20b", "a%20b.json"), ("a.b", "a.b.json"),
    ("a", "items%2Fa.json"), ("a b", "a+b.json"), ("a b", "a%2520b.json"),
    ("scene-1", "scene-1_stac.json"), ("scene-1", "scene-1/item.json")])
def test_remove_sees_a_link_however_its_href_spells_the_id(env, api, item_id, href):
    """register decodes only %20 in an href and refuses a body of another id; remove reads
    no body, so a link it cannot match to a served item refuses the removal."""
    items = [_item("keep"), _item(item_id)]
    _in_sync(api, items)

    def relink(bucket):
        c = json.loads((bucket / "collection.json").read_text())
        c["links"][1]["href"] = href
        (bucket / "collection.json").write_text(json.dumps(c))
    r = _remove(env, api, [item_id], items[:1] + [_item("placeholder")], before=relink)
    assert r.rc == 1 and ("still linked" in r.err or "another spelling" in r.err), r.all
    assert r.writes == 0 and len(api.items) == 2


def test_remove_refuses_while_a_published_item_is_not_registered(env, api):
    items = _items(4)
    _in_sync(api, items[1:])
    r = _remove(env, api, ["a3"], items[:3])
    assert r.rc == 1 and "1 published item link(s)" in r.err and "'a0'" in r.err
    assert r.writes == 0 and len(api.items) == 3


def test_remove_never_takes_an_id_that_was_not_named(env, api):
    items = _items(4)
    _in_sync(api, items)
    r = _remove(env, api, ["gone1", "gone2"], items[:1])
    assert r.rc == 0 and "to remove  : 0" in r.out, r.all
    assert r.writes == 0 and len(api.items) == 4


def test_a_failed_check_after_the_removal_says_the_items_are_gone(env, api, no_retry_sleep):
    items = _items(3)
    _in_sync(api, items)
    api.fail_after_removal = True
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1 and "the database removed 1 item(s)" in r.err, r.all
    assert "Run this again" in r.err


@pytest.mark.parametrize("line", ["a1 ", " a1", "a1\t", "a1\u2028", "\u00a0a1"])
def test_remove_refuses_a_line_with_space_around_the_id(env, api, line):
    """Trimmed, it could name another item than the one on the line."""
    items = _items(3)
    _in_sync(api, items)
    r = _remove(env, api, [], items[:1], text=f"a2\n{line}\n")
    assert r.rc == 1 and "space around" in r.err
    assert r.writes == 0 and len(api.items) == 3


def test_remove_reads_only_a_newline_as_the_end_of_an_id(env, api):
    items = _items(3) + [_item("a1\u2028a2")]
    _in_sync(api, items)
    r = _remove(env, api, [], items[:1], text="a1\u2028a2\r\n\n")
    assert r.rc == 0, r.all
    assert sorted(api.items) == ["a0", "a1", "a2"]


def test_a_byte_order_mark_is_not_part_of_the_first_id(env, api):
    items = _items(3)
    _in_sync(api, items)
    r = _remove(env, api, [], items[:1], text="\ufeffa1\na2\n")
    assert r.rc == 0, r.all
    assert list(api.items) == ["a0"]


def test_remove_refuses_a_collection_that_is_not_the_published_one(env, api):
    items = _items(2)
    _in_sync(api, items)
    r = _remove(env, api, ["a1"], items[:1], expect_id="another")
    assert r.rc == 1 and "collection id mismatch" in r.err
    assert r.writes == 0


@pytest.mark.parametrize("text", ["", "\n  \n"])
def test_remove_refuses_an_empty_list(env, api, text):
    items = _items(2)
    _in_sync(api, items)
    r = _remove(env, api, [], items[:1], text=text)
    assert r.rc == 1 and ("missing or empty" in r.err or "no ids in" in r.err)
    assert r.writes == 0


def test_removing_twice_is_safe(env, api):
    items = _items(3)
    _in_sync(api, items)
    assert _remove(env, api, ["a1", "a2"], items[:1]).rc == 0
    r = _remove(env, api, ["a1", "a2"], items[:1])
    assert r.rc == 0, r.all
    assert "not served : 2, skipped" in r.out and "DONE: 0 item(s)" in r.out
    assert len(r.loads) == 1      # the first run's


def test_remove_sends_only_what_is_served(env, api):
    items = _items(3)
    _in_sync(api, items)
    r = _remove(env, api, ["a2", "gone"], items[:2])
    assert r.rc == 0, r.all
    assert _sent(env) == (COLL, ["a2"])
    assert "not served : 1, skipped" in r.out


def test_remove_dryrun_probes_and_removes_nothing(env, api):
    items = _items(3)
    _in_sync(api, items)
    r = _remove(env, api, ["a2"], items[:2], dryrun=True)
    assert r.rc == 0, r.all
    assert (r.writes, r.probes, len(api.items)) == (0, 1, 3)
    assert "nothing sent" in r.out and "DONE" not in r.out


@pytest.mark.parametrize("ids", [["a2"], ["gone"]])
def test_remove_dryrun_refuses_an_unreachable_host(env, api, monkeypatch, ids):
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("SSH_PROBE_RC", "255")
    r = _remove(env, api, ids, items[:2], dryrun=True)
    assert r.rc == 1 and "cannot reach" in r.err


def test_remove_fails_when_an_id_is_still_served_after_it(env, api):
    items = _items(3)
    _in_sync(api, items)
    api.apply_removal = False
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1 and "1 id(s) are still served" in r.err


@pytest.mark.parametrize("said", ["1", "3", "", "None"])
def test_remove_fails_when_the_database_counts_another_number(env, api, monkeypatch, said):
    """Two ids sent; any other answer than 2 fails on the host, before the success line."""
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("FAKE_PYPGSTAC_REMOVED", said)
    r = _remove(env, api, ["a1", "a2"], items[:1])
    assert r.rc == 1 and "removal of 2 item(s) failed" in r.err


def test_an_unconfirmed_removal_says_the_items_may_be_gone(env, api, monkeypatch):
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("SSH_SILENT_SUCCESS", "1")
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1 and "the items may be gone" in r.err


def test_a_feature_with_no_id_is_a_refusal_not_a_traceback(env, api, monkeypatch):
    items = _items(2)
    _in_sync(api, items)

    def no_id(*a, **k):
        raise KeyError("id")
    monkeypatch.setattr(reg, "ids_registered", no_id)
    r = _remove(env, api, ["a1"], items[:1])
    assert r.rc == 1 and "could not read the ids the API serves" in r.err
    assert r.writes == 0


def test_a_failed_removal_says_it_is_all_or_nothing(env, api, monkeypatch):
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("FAKE_PYPGSTAC_REMOVE_RC", "1")
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1 and "all or nothing" in r.err
    assert len(api.items) == 3


def test_remove_refuses_a_launcher_that_reaches_another_database(env, api, monkeypatch):
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("FAKE_PYPGSTAC_DB", "elsewhere")
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1
    assert r.loads == [] and len(api.items) == 3


def test_a_truncated_removal_never_reaches_the_database(env, api, monkeypatch):
    items = _items(3)
    _in_sync(api, items)
    monkeypatch.setenv("SSH_TRUNCATE", "1")
    r = _remove(env, api, ["a2"], items[:2])
    assert r.rc == 1
    assert r.loads == [] and len(api.items) == 3


def test_remove_needs_a_transport(env, api):
    items = _items(2)
    _in_sync(api, items)
    r = _remove(env, api, ["a1"], items[:1], transport=None)
    assert r.rc == 1 and "no transport is configured" in r.err


def test_remove_refuses_an_api_that_does_not_answer(env, api, no_retry_sleep):
    items = _items(2)
    _in_sync(api, items)
    api.fail["/search"] = 503
    r = _remove(env, api, ["a1"], items[:1])
    assert r.rc == 1 and "does not answer" in r.err
    assert r.writes == 0


def test_remove_refuses_a_list_too_long_for_one_statement(env, api):
    items = [_item(f"{i:05d}" + "x" * 200) for i in range(600)]
    _in_sync(api, items)
    r = _remove(env, api, [d["id"] for d in items[1:]], items[:1], chunk=600)
    assert r.rc == 1 and "too many for one removal" in r.err
    assert r.writes == 0 and len(api.items) == 600


AWKWARD = ["it's", 'say "hi"', "100% (a)", "back\\slash", "$(touch x)`x`", "é", "a;b--c", "''"]


def test_an_awkward_id_reaches_the_statement_as_it_is(env, api):
    """Through two shells and SQL quoting, over the real remote script."""
    items = [_item("keep")] + [_item(i) for i in AWKWARD]
    _in_sync(api, items)
    bucket = [items[0]]
    r = _remove(env, api, AWKWARD, bucket)
    assert r.rc == 0, r.all
    assert _sent(env) == (COLL, sorted(AWKWARD))
    assert list(api.items) == ["keep"]


def test_the_real_fire_passes_the_removal_as_one_string(capsys):
    """fire reads an argument as a Python literal when it is one; the statement is not."""
    import fire

    asked = []

    class StubDB:
        def query_one(self, query):
            asked.append(query)
            return 2

    class StubCLI:
        def __init__(self):
            self._db = StubDB()

    sql = reg.removal_sql(COLL, AWKWARD)
    fire.Fire(StubCLI, command=["_db", "query_one", sql])
    assert asked == [sql]
    assert capsys.readouterr().out == "2\n"


@pytest.mark.parametrize("kind, removing", [("items", 1), ("removal", None)])
def test_a_count_goes_with_a_removal_and_nothing_else(kind, removing):
    with pytest.raises(ValueError, match="a count to remove"):
        reg.remote_script(_transport(), kind, 1, removing=removing)


@pytest.mark.parametrize("coll, ids", [("", ["a"]), (" ", ["a"]), (None, ["a"]), (COLL, [])])
def test_a_removal_always_names_a_collection_and_ids(coll, ids):
    with pytest.raises(ValueError):
        reg.removal_sql(coll, ids)
