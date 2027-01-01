# stacs <img src="docs/assets/logo.png" align="right" height="139" alt="stacs logo" />

**Documentation:** <https://www.newgraphenvironment.com/stacs/>

<!-- --8<-- [start:home] -->
Register a STAC catalogue into [pgstac](https://github.com/stac-utils/pgstac) and prove it
arrived.

**`stacs` works on a catalogue after its items exist.** It does not read source data or
build items: that belongs to the repository that owns the source. Anything source-agnostic
that is done to a published catalogue belongs here.

> **Status: pre-release.** Extracted from
> [`stac_dem_bc`](https://github.com/NewGraphEnvironment/stac_dem_bc), where the
> registration and verification code has run against a 102,460-item collection.

## What it does

- **Verify** what a STAC API serves against what is published: item id sets compared in
  both directions, and every item body compared by digest. Never by count: a STAC API
  omits ids it does not have without reporting an error, so equal counts can hide unequal
  sets. A body that could not be read is an error, never "unchanged".
- **Register** with upserts only, collection before items. It deletes nothing. `drift`
  registers only what the API is missing or serves differently, which keeps it stateless:
  a skipped run is picked up by the next one. Every write is followed by a check that the
  API now serves the body that was sent.
- **Audit** items before they are registered: each names the collection it is going into,
  and carries the asset keys the catalogue declares (`require`) and none it has retired
  (`forbid`).
- **Validate** items with [`pystac`](https://github.com/stac-utils/pystac).
- **Receipts**: read, write and compare a provenance receipt, and mirror its identity onto
  an item. Two items with the same `receipt:recipe_id` were made the same way, so `verify`
  can tell an item that was **rebuilt** from one that **changed**. The contract is
  [crate](https://github.com/NewGraphEnvironment/crate)'s, and crate's test vectors run in
  CI, which is what keeps the R and Python implementations byte for byte alike.

Body digests are SHA-256 over [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) (JCS)
canonical JSON, with `links` removed (the API rewrites them) and null members dropped
(pgstac strips them). [`research/pgstac_round_trip.md`](https://github.com/NewGraphEnvironment/stacs/blob/main/research/pgstac_round_trip.md)
records what pgstac changes between load and serve, and why each rule exists.

## Install

Managed with [uv](https://docs.astral.sh/uv/). Install from git rather than PyPI: the
`stacs` name on PyPI belongs to an unrelated, archived project.

```toml
[tool.uv.sources]
stacs = { git = "https://github.com/NewGraphEnvironment/stacs", tag = "v0.8.0" }
```

Without uv: `pip install "stacs @ git+https://github.com/NewGraphEnvironment/stacs@v0.8.0"`.

<!-- --8<-- [end:home] -->

## Configure

<!-- --8<-- [start:configure] -->
The host, database, API and bucket are always the caller's. `stacs` has no defaults that
point at any deployment, and reads a config only when one is named with `--config`.

```toml
# stacs.toml -- committed in the catalogue's own repository. Values are examples.
[catalogue]
api = "https://stac.example.org"            # STAC API base URL
collection_id = "my-collection"
bucket_url = "https://my-bucket.example.org" # serves collection.json and the items

[assets]
require = "data"        # every item must carry this asset key
forbid = ["legacy"]     # no item may carry any of these

[transport]             # only for commands that write
host = "user@stac-host.example.org"   # or leave it out and set STACS_HOST
db = "pgstac"
env_file = "/srv/stac/.env"           # sourced on the host before loading
workdir = "/srv/stac"                 # cd here on the host
path_prepend = "/usr/local/bin"
pg_host = "localhost"
pg_port = 5432
pg_user = "pgstac"
password_env = "POSTGRES_PASSWORD"    # the NAME of a variable the env_file defines
pypgstac = ["uv", "run", "pypgstac"]  # the launcher on the host

[tuning]                # optional
page_size = 10000       # keyset page size for full enumerations
chunk = 500             # ids per lookup when checking what was just written
fetch_workers = 20

[queryables."my:property"]  # optional: item properties clients can filter on
type = "string"             # a JSON Schema fragment, one table per property
title = "My property"
```

**The host can come from the environment.** `stacs` reads `STACS_HOST` when neither `--host`
nor `host` in `[transport]` gives one, so a config can be shared by people who each reach the
host their own way. A config that names a host is never overridden by the variable, and an
empty `--host ""` is an error. Only the commands that write read it.

```sh
export STACS_HOST=user@stac-host.example.org
```

Flags override the catalogue and transport settings. The asset rules can be added to by a
flag but never loosened: a declared `require` cannot be replaced, and `--forbid-asset`
adds keys. Pointing at another collection id does not drop them.

**Queryables** are loaded for the catalogue's own `collection_id` and no other.
pgstac serves `/collections/<id>/queryables` from its own table, never from the collection
body, and its loader replaces every row of a name that the collection is served,
including a shared or global one. So each catalogue declares its own, and rows for
different collections coexist. `register` loads a queryable only when it is missing or
served with a different definition, after the items, and never with an index (each load
replaces the row, and with it any index set on that name by hand). Removing a
declaration leaves its row in place: nothing is deleted. Queryables are loaded last,
once the collection and items are verified and the collection is registered. A name the
collection is then served with a different definition may come from a shared or global
row, so `register` reads every other collection's definition of it just before the load
and again after it, whatever happened in between, and fails if one was lost or changed. The host needs pypgstac 0.9.6 or later.

**No setting is a secret.** Writes go over ssh to the STAC host, which runs
`pypgstac` there: `load --method upsert`, or for `remove` one delete statement. The database password stays on the host and is
named (`password_env`), never given. Each write first asks that connection which database
it reached and refuses anything but `db`. The config refuses unknown keys, so a `password`
line is an error rather than a silently ignored secret.

<!-- --8<-- [end:configure] -->

## Use

<!-- --8<-- [start:use] -->
```bash
stacs verify   --config stacs.toml --out-dir verify_report/   # changes nothing
stacs register --config stacs.toml --mode drift               # what the API lacks or serves stale
stacs register --config stacs.toml --mode all --dryrun
stacs register --config stacs.toml --mode ids --ids-file ids.txt
stacs remove   --config stacs.toml --ids-file withdrawn.txt   # items no longer published
stacs audit    --config stacs.toml --dir build/items/ --expect 120
stacs validate --dir build/items/

# Repositories that register their own build output directly -- collection first:
stacs load collection --config stacs.toml build/items/collection.json
find build/items -name '*.json' ! -name collection.json \
  | stacs load items --config stacs.toml
```

`load` checks every item against the declared collection and asset rules before sending,
and refuses an id that appears twice; it exits 1 if there was nothing to load.

`--dryrun` writes nothing, and it still reaches the host, and for `register` and `remove` the API too.
Those two ask the API for one item of the collection, and all three commands run
`ssh <host> true`, so a dryrun that passes means they answered, and one that cannot reach
them exits 1. It then stops: `all` and `ids` before
fetching any item body, `drift` after comparing every body with the API but before the
asset audit, `load` after its checks, `remove` after looking up the ids. None of them runs the script on the host, so the env
file, pypgstac and the database check are first exercised by a real load. When `verify`
reports the collection `same`, `stacs load collection` with a downloaded copy of the
published `collection.json` is the smallest real load: it upserts the body the database
already holds.

`verify` exits 1 on any drift and writes `missing.txt`, `changed.txt`, `orphaned.txt` and
`collection_state.txt` to `--out-dir`, and `queryables_missing.txt` and
`queryables_changed.txt` when queryables are declared. `register` refuses before writing wherever it can:
a collection id that does not match the published `collection.json`, an item link
duplicated, outside the collection's scheme (http and https count as one) or pointing at a
body that names another id, a body that could not be fetched, an item that fails the audit,
an unreachable host.

`register` deletes nothing, so an item the catalogue has withdrawn stays in the API, and
`verify` reports it orphaned, until `remove` takes it out. Publish the collection without
the items and register it, then name them, one id a line, with no space around it. `remove` refuses the whole list if the
published collection still links one of them, or links an item the API does not serve, since
that could be one of them under another spelling. Both go by an item's id being its file name
(What it assumes, below). It never looks for orphans itself. It
removes them from the one collection in a single statement, all or none, then asks the API
again and fails if one is still served. An id the API does not serve is skipped, so a
second run is safe. `--dryrun` checks the ids and reaches the API and the host. To put an
item back, publish it again and `register`, or `stacs load items` with its JSON. One run
takes a few thousand ids; a longer list is refused, to be split.

`ids` mode checks only the ids it registered. If `collection.json` changed, run `verify`
after it: pgstac serves items hydrated against their collection, so a collection change can
change how untouched items read back. `all`, and a `drift` whose collection changed,
re-compare the whole catalogue after writing for that reason.

### What it assumes

- The STAC API is [stac-fastapi](https://github.com/stac-utils/stac-fastapi) on pgstac, or
  speaks its paging dialect: POST `/search` with `collections`, `ids`, `limit` and
  `fields`, the continuation token in the `next` link's **body**.
- Items are linked from `collection.json` with `rel: item`, and an item's id is its file
  name without `.json`, with `%20` read as a space. Child catalogues are refused, not
  skipped.
- An item link is read only over the scheme the collection is served over, and a receipt
  only over its item's: http and https mix, and `file://` is read only from a catalogue
  that is itself `file://`. Where the catalogue declares receipts, `verify` reports an item
  whose published and served bodies differ, and whose receipt is linked anywhere else,
  `inconsistent`; any other item's receipt is never fetched.
- The STAC host has bash and a `pypgstac` that can reach the database.
- Where queryables are declared, the API has the filter extension enabled. A 404 for an
  existing collection's queryables is reported as the extension missing, never as "none
  served".

<!-- --8<-- [end:use] -->

## Receipts

<!-- --8<-- [start:receipts] -->
A **receipt** is one record per published output — `output` (what it is), `recipe` (how it
was made), `result` (what came out) and `context` (where and when) — with a `recipe_id` that
identifies the recipe alone. Each item's receipt is published beside it and linked as an
asset with role `metadata`; the identity fields are mirrored onto the item so a STAC client
or a pgstac queryable needs no second fetch.

The contract and its test vectors are
[crate](https://github.com/NewGraphEnvironment/crate)'s, in three parts that are each
versioned on their own: the receipt form, the register `compare` reads, and the mapping
`stac_fields` executes. Each is vendored here at its version and re-checked in CI, against
the crate tag it came from and the URL crate serves it at, because the test suite runs
offline.

```python
from stacs import receipt

digest = receipt.write(doc, "build/items/a0_receipt.json")   # computes recipe_id
fields = receipt.stac_fields(receipt.read("build/items/a0_receipt.json"),
                             assets={"data": "a0.tif"},
                             receipt_asset="receipt", receipt_sha256=digest)
# -> {"stac_extensions": [...], "properties": {"receipt:recipe_id": ...}, "assets": {...}}

receipt.compare(before, after).verdict      # 'identical' | 'equivalent' | 'different'
```

`stac_fields` executes the `STAC item` rows of crate's mapping, and crate's vectors for
those rows run against it. A receipt the mapping refuses raises a `ReceiptError` whose `code`
is crate's name for the refusal, tabled beside
[the mapping](https://github.com/NewGraphEnvironment/crate/tree/main/inst/extdata/receipt/mapping):
a missing or impossible `context.time`, a `recipe_id` missing where the receipt was not
migrated, a block that is present but not an object.

`compare` is crate's comparison of **two receipts**, and its three verdicts are crate's,
decided by crate's register of which fields may differ and what a difference means. The
result names the register version it was judged under (`.register`) and each action an
override changed (`.overrides`).

`verify` answers a different question and uses its own four words for it, because there it
has one receipt and the identity fields an item mirrors on each side:

| verdict | what it means |
|---|---|
| `same` | the body differs in something the receipt does not describe |
| `rebuilt` | one recipe, different output: built again from the same inputs |
| `changed` | the published and served items name different recipes |
| `inconsistent` | the item's provenance could not be established: it disagrees with the receipt it links, that receipt could not be read or maps to no item fields, or it links none |

An item disagrees with its receipt when a mirrored field it publishes differs from the one
the receipt maps to, or is one the receipt does not produce. A field it leaves out is not a
disagreement. An asset is compared with the part its href names, relative to the item:
`./x.tif` names part `x.tif`, and `verify` resolves an absolute href against the item's own
URL. Percent-encoding is not decoded, so a part key and an href must spell a name alike.

A catalogue declares that it carries receipts with `require_receipt = true` under
`[catalogue]`, or `--require-receipt`. `audit` then refuses an item whose receipt fields are
missing or do not hold up, and `verify` reports a verdict for each item whose published and
served bodies differ, writing the lists to `--out-dir`. The rule admits only items that
carry a recipe identity, since without one a rebuilt item cannot be told from a changed one:
`audit` refuses an item built from a migrated receipt, and `verify` reports one
`inconsistent` when its published and served bodies differ.
<!-- --8<-- [end:receipts] -->

## Development

<!-- --8<-- [start:development] -->
```bash
uv sync
uv run pytest
```

The tests run offline: a stub STAC API on loopback, a stub `ssh` that runs the remote
script locally against a fake `pypgstac`, and a guard that refuses any DNS lookup outside
loopback.

<!-- --8<-- [end:development] -->

## License

MIT
