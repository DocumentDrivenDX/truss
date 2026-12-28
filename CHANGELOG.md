# Changelog

Versions of the Python package `umf-truss` and, starting with 0.1.0, the Go module
`github.com/DocumentDrivenDX/truss/hosts/go`. Before 1.0 there is no upgrade path between Truss
releases; moving to a new release may require a fresh database and loading the data again from its
source. Detailed per-release notes before 0.0.56 are in git history
(`docs/helix/05-deploy/releases/`, tag `v0.0.55` and earlier). Releases up to 0.0.50 were also published
as `truss-toolkit`, which is retired.

## Unreleased

- **The string property limit of the graph interface is stated and tested.** One group's
  operations are at most 1,048,576 bytes as JSON, so one string property of up to 1,000,000 bytes
  is accepted beside up to 40,000 bytes of other content; a larger group is refused `invalid` with
  detail `resource` and nothing written (CONTRACT-016 "String property size", AC21). Behaviour is
  unchanged.
- **Graph qualification run for a host-supplied server.** `packages/python/tests/graph_qualification.py`
  installs, registers a catalog, runs the closure check and every graph operation, and writes a
  receipt. CI runs it on a local server shaped like Lakebase (AC22). Lakebase is still not
  qualified.

- **The experimental temporal catalog route works again on `umf-core` 0.10.24.** The owner manifest
  enrolls the 0.10.24 inspector, `temporal_values().prepare_catalog` no longer refuses with
  `producer_unavailable`, and the temporal test modules run as ordinary tests. The inspector manifest
  lists the wheel's binary hashes per platform. The catalog runtime now accepts the temporal support
  profile in use, and compares a prepared temporal create or update against the admitted values, not
  the key and value listings the engine also returns. The catalog runtime release id is unchanged;
  its file hashes and the migration baseline moved, as with every earlier change to the catalog
  runtime SQL, and there is no migration edge: a store installed by 0.3.0 is refused by this runtime
  (`runtime_person`: "selected fresh runtime required") and must be reinstalled and its data loaded
  again, as the note at the top of this file says for every release before 1.0. Two tests,
  `test_temporal_target_release_native`, are skipped until `umf-access` 0.10.11 is published and
  no CI job runs them. One test, the cumulative schema byte overflow refusal, stays a strict
  expected failure: its admin connection does not set `truss.runtime_digest`, so `runtime_person`
  refuses it before the byte check. `scripts/check-pins.py` now checks the temporal support
  profile hash, and a test checks the enrolled inspector digests against the installed wheel.

## 0.3.0

- **The Go host is held and experimental, and no Go tag was cut for 0.3.0.** `hosts/go` on main is
  derived from `umf-truss` 0.3.0 (the `hosts/go/v0.2.0` tag is derived from 0.2.0, with Weft v0.4.62), keeps its own copy of the Python routines, builds with `CGO_ENABLED=0`, and
  will not follow Python past stage 3 L5 (ADR-015 D11, D16). It stays held until UMF has a Go
  interface. The latest Go module version remains `hosts/go/v0.2.0`: the sources changed since then
  are unreleased for Go, and a tag would invite use of a held host.
- **Truss runs no JavaScript.** `mini-racer` (embedded V8) is no longer a dependency, and the package
  ships no `.js` or `.mjs` modules. Catalog preparation reads and validates UMF documents with UMF's
  Rust package `umf-core` (now required, pinned to 0.10.24), including `umf.ddd` 0.1.0 documents.
  The acceptance input is byte-for-byte unchanged; validation diagnostics now come from `umf-core`, so
  `complete` and warnings can differ. UMFK1 key tuples use a Python codec written from UMF
  CONTRACT-040, with receipts identical to before. `query_current_in_transaction` and
  `query_current_disclosure_in_transaction` now return `QueryUnavailable('compiler')`, and
  `prepare_current_query_originals`/`prepare_current_disclosure_originals` raise, until UMF ships a
  native security evaluator. With the pinned `umf-weft` 0.4.63 these routes could not prepare
  originals before this change either. A CI test fails if a JavaScript or Wasm engine enters the
  dependency closure or its installed files, or if the code imports one, loads a native library
  through `ctypes`/`cffi`, or starts a process outside the three listed sites (`pg_ctl`, the bulk
  loader and compiler replay).
- **Fewer platforms have wheels.** `mini-racer` had wheels for macOS x86_64, Windows and musl Linux;
  `umf-core` 0.10.24 has wheels only for Linux x86_64/aarch64 with glibc 2.34 or newer and macOS arm64.
  Elsewhere pip builds `umf-core` from source, which needs a Rust toolchain and is untested.
- **The experimental temporal catalog route is unavailable.** Its owner manifest pins the `umf-core`
  0.10.8 inspection binary, which cannot be installed beside the required 0.10.24, so
  `temporal_values().prepare_catalog` refuses with `producer_unavailable`. The temporal test modules
  are strict expected failures until the owner is enrolled for 0.10.24 in a new catalog runtime
  release. Running it on 0.10.24 needs more than a new pin: the installed catalog refuses that
  inspector's output.
- **`graph_apply_batch` writes each phase as one set.** Rows and items of a phase are written and
  checked together instead of one at a time, and key codec metadata is cached within a batch. On
  2,000 documents and 12,000 links the link step p50 falls from 3.1 s to 2.0 s. Stored output and
  refusals are unchanged. Memory is bounded by one batch of rendered items, not one item.
- **`graph_apply_batch` is faster.** It renders each written item twice instead of three times,
  derives each key namespace only when writing, and keeps the row check's join order so stale
  planner statistics cannot slow it sharply. Stored output is unchanged.
- **The bulk loader renders faster.** It reuses the key bytes of a link end spelled like its node
  and drops per-record copies. COPY output is unchanged.
- **Retained reads re-check module readership before they publish.** The journal
  feed read (`graph_read_after`) checks each admitted document/module pair again
  after its catalog-revision check; the association-partner scan
  (`graph_association_partner`), the edge point read (`graph_edge_by_key`), the
  neighborhood scan (`graph_incident_edges`) and the entity-events route
  (`graph_entity_events`) check the readership they admitted again before they
  return, after the answer is built. The partner scan checks the relationship
  module and the association record module, for an absent partner too; the point
  and neighborhood reads also re-check the declaring modules of every value they
  return; the graph routes resolve the actor once and re-run their own
  admission checks against live membership. A membership revoked while such a read
  runs now refuses with P1403 instead of returning rows, an id or an empty answer
  admitted by the earlier membership. The fresh-install baseline moves with the
  runtime change, so the qualified target digest changes; a store installed by an
  earlier release is refused rather than upgraded in place and must be reinstalled
  from its source, as ADR-008 allows before 1.0.

- **Query streams restore the caller `search_path` after each successful call.**
  `query_stream_open_in_transaction` and `query_stream_fetch_in_transaction` pin
  `search_path` to `pg_catalog,pg_temp` inside their guarded operation and now
  restore the caller's setting before returning, as CONTRACT-007 requires for
  successful operations; error paths still roll back to the operation savepoint.
  A regression test asserts `SHOW search_path` is unchanged after open, fetch and
  close.
- **Weft query pin moves to `umf-weft==0.4.63`.** The `query` extra and the query
  runtime's exact-version gate move from `umf-weft==0.4.60` to `umf-weft==0.4.63`
  (published on PyPI; Weft tag v0.4.63 pins UMF 0.10.22). Validation stays in the
  app as ADR-014 decides; no behavior beyond the version gate changes.
- **F4c verifies every node after a lost publication commit reply.** The crash
  test loads a complete node-only corpus and requires a clean, fully verified
  audit with zero findings. A separate crash test verifies that published
  relationship data survives the same failure. Edge audit support remains a
  follow-up because Truss stores relationship and association record identities
  separately and Weft 0.4.63 requires them to match.
- **The loader's UMF engine resources repin to the `umf-v0.10.22` tag**
  (`554679eb508367c4449ff989718ee335322b27f4`), replacing the pre-tag merge commit
  `4577ea6d…`. Weft v0.4.63 ships UMF 0.10.22 and its record-audit bridge refuses
  engine resources built from any other revision (`RECORD_AUDIT_UMF_RESOURCE_MISMATCH`);
  the tag is the revision the pinned Weft's record-audit bridge qualifies against.
  The lockfile, the embedded guest digest expectations, and the bulk-diff evaluator
  move together; the loader's golden load, envelope and refusal behaviour is
  unchanged under 0.10.22.

## 0.2.0

- **Bounded batched writes for graph copy stores (CONTRACT-016).**
  Copy-store graphs accept a bounded atomic batch of `putNodes`, `putLinks`,
  `deleteNodes` and `deleteLinks` arrays in one transaction, validated against the
  stored catalog before any write lands; `Replace` still requires every scope. A
  batch request is refused (`too_large`) past 2,097,152 bytes (2 MiB) or beyond
  2048 operations — those are the bounds callers must size against, not Replace's
  separate 16,777,216-byte cap. Installed as the
  `truss.graph_apply_batch(original_batch bytea, expected_release text,
  expected_digest text)` routine, revoked from `PUBLIC`. The caller-facing operation
  is the Weft compile/check pair `compile_truss_graph_apply_batch_json` /
  `check_truss_graph_apply_batch_json` under protocol `truss-host/0.3`; that pair
  exists only in `github.com/DocumentDrivenDX/weft/bindings/go` v0.4.62, so the path
  that works on this release is the embedded Go host's `Graph.ApplyBatch` (added in
  the same tree that moved the module to weft v0.4.62, ADR-013). The Python `query`
  extra stays pinned at `umf-weft==0.4.60`, whose wasm lacks the pair and whose
  query runtime rejects other versions, so a plain `umf-truss[query]==0.2.0` install
  cannot drive the batch. Qualification covers validation, recovery, writer
  admission, guard and closure mutations, and every ordering of two copy writes in a
  transaction. Interface version `truss-graph-apply-batch/0.1.0`.
- **Experimental bulk load (ADR-014 Part A), shipped gated and measured, not
  enabled.** The wheel now carries the Rust `truss-bulk-loader` guest payload
  (`truss/_bulk_loader/`) built against the pinned UMF revision, with
  COPY-over-STDIN transport, a guarded single-transaction load driver, bulk-load
  audit runner and storage, and S1b differential gates that CI runs against cargo's
  own checkout of the pinned revision. The optional fast mode (guards off between
  begin and end: `runtime_graph_bulk_begin`/`_end`/`_abort`, F2 state transitions,
  F3/F3a/F3f/F3v reader gates) is implemented and covered by native tests but stays
  **disabled**: no shipped caller reaches it, it carries no admitted public surface,
  and enabling it requires separate acceptance (ADR-014 Part A2). This release makes
  no throughput claim. The Go host adds an experimental development-path
  `BulkLoad` driver that carries no release surface, plus measurement tooling
  (`scripts/measure-bulk-load/`).
- **Go module dependency refresh.** `github.com/DocumentDrivenDX/weft/bindings/go`
  moves from `v0.4.60` to `v0.4.62`.
- **No upgrade path from 0.1.1 (or any pre-1.0 release).** A store installed by an
  earlier release lacks the fast-state relation and the bounded batch routines added
  since, and nothing can be upgraded into carrying them before 1.0: the latest tool
  refuses such a store unchanged, and no additive migration is shipped or admissible
  (ADR-008 owner decision 2026-12-12; CONTRACT-001 F1m delivery). Moving to 0.2.0
  means re-provisioning: a fresh database, a fresh installation of this release,
  catalog registration, and a reload of the data from its source.

## 0.1.1

- **PostgreSQL 18.7 security patch release and PyPI-only install.** `pgserver-pg18` 18.7.0 is now
  published on PyPI, so a fresh `pip install "umf-truss[local,native,query]"` installs PostgreSQL
  18.7 directly from PyPI without `--find-links`. CI workflows and `scripts/truss-local` drop
  `PIP_FIND_LINKS` / `--find-links`. The Go module updates `github.com/DocumentDrivenDX/pgserver/go`
  from `v0.1.0` to `v0.1.1` (bundled PostgreSQL 18.7). Static structure verification
  (`truss-migrate status` / `verify`) ignores PostgreSQL 18.7's internal per-DDL `pg_attver`
  `pg_attribute.attoptions` marker while still checking all other column options.
- **PostgreSQL 18 point releases from 18.6 accepted (ADR-012).** Every Python module, embedded SQL
  routine, `LocalPostgres`, and test now admits any PostgreSQL 18 server at or above 18.6
  (`>= 180006` and `< 190000`) and `pgserver-pg18>=18.6.1,<19`, reading the running server version
  from PostgreSQL. The 18.6 admission floor, `_catalog_runtime/` files, and `release_sha256` remain
  unchanged.
- **Lighter Truss Go private PostgreSQL (`hosts/go/local`).** New private servers start with
  `shared_buffers=8MB` and `io_method=sync`, and read-only transactions close connections whose
  PostgreSQL backend footprint grows above 32 MiB so later small reads start a smaller backend.
  `Open` and `Stop` still join and stop live 0.1.0 servers running with earlier settings.
- **Graph change position preserved across clean restarts (`hosts/go/local`).** Proved clean
  restarts of the same store generation keep the copy-store graph change epoch instead of forcing
  downstream copies to restart from empty; any crash, recovery, or unproved disk state still resets
  the epoch.
- **Newer-database refusal.** Installation preflight resolves the active release from genesis and
  the latest migration receipt and refuses a newer database as incompatible.
- **No upgrade path before 1.0.** Until 1.0, Truss ships no upgrade path between releases; moving to
  a new release may require a fresh database and loading the data again from its source. Added the
  [PostgreSQL security release runbook](docs/postgresql-security-release.md).
- **0.1.0 data compatibility (checked by hand; not covered by CI).**
  - *Python (`umf-truss`) and external PostgreSQL installations:* **0.1.0 data works with 0.1.1.**
    The catalog runtime SQL, manifest, and `release_sha256`
    (`18a19dafbf622edebdebf82ee7a106c52c52a5bd1b26b159d854d3ff12e37f1d`) are unchanged from 0.1.0,
    and PostgreSQL 18.6 and 18.7 share the PostgreSQL 18 on-disk format. Checked by hand by opening
    a `LocalPostgres` cluster created and populated by released `umf-truss` 0.1.0 + `pgserver-pg18`
    18.6.1 (PostgreSQL 18.6) with `umf-truss` 0.1.1 + `pgserver-pg18` 18.7.0 (PostgreSQL 18.7) —
    status, reads, Weft relationship queries, accepted-document lookups, new writes, and feed
    delivery/acknowledgement on the existing 0.1.0 consumer all succeeded — and by connecting
    `umf-truss` 0.1.1 to a live PostgreSQL 18.6 database installed by 0.1.0. External PostgreSQL
    18.6+ databases accessed through `hosts/go` also share the identical catalog runtime bytes and
    `release_sha256`.
  - *Go private store (`hosts/go/local`):* **0.1.0 private-store data is not carried over and must
    be reloaded from its source.** Because `hosts/go/local` hashes the embedded `pgserver` archive
    digest into the store generation key (ADR-013 D5), moving from `pgserver/go` `v0.1.0`
    (PostgreSQL 18.6) to `v0.1.1` (PostgreSQL 18.7) automatically opens a fresh empty PostgreSQL
    18.7 generation. Checked by hand by opening a directory populated by `hosts/go@v0.1.0` with
    0.1.1: `Changes` returns `truss: no committed replacement` until `Replace` reloads the graph,
    and previous 0.1.0 change positions return `StartOverError` (`epoch`) so copy consumers start
    from an empty position.

## 0.1.0

- The experimental Go graph example streams a small graph to an offline
  PGlite copy shared by browser tabs. It starts new browser copies from a
  prebuilt empty database to reduce first-start memory and preserves the
  saved copy when a tab fails to take over.
- The experimental Go local package can install into and manage a private
  PostgreSQL for rebuildable graph stores. Processes can share a proved launch
  and recover a workspace after an interrupted startup or shutdown.
- The experimental Go host runs Weft through embedded WebAssembly, accepts
  pinned catalog bundles, and can replace and stream copy-store graphs.
- Compiled queries require `umf-weft` 0.4.60. Upgrade with `umf-truss[query]`
  to keep compiled query support. Graph history reports a locked catalog as
  retryable.
- The Python host can stream checked copy-store changes and verify the installed
  replacement, change-reader, and position-reset routines. Callback exceptions
  keep their original cause.
- Object deletes can check for root references through a partial index.
- Experimental copy stores can replace a complete set of scopes using the SQL
  routine. Replacements keep the first spelling of equal keys, preserve link
  identity on moves, and verify writes before returning.
- Experimental copy stores have a fixed catalog and keep one current row per
  graph item. SQL can read a full copy or resume it from an opaque position.
- Installation pins UTC for initialization and preserves the caller's time zone.
  An installation refusal names the PostgreSQL objects and roles involved.
- **Existing installations.** The installed SQL and disk format changed since
  0.0.58. Provision a fresh database, install the new runtime, register the
  catalog and reload the data from its source. The runtime refuses the old
  installation and has no supported in-place upgrade command. Start consumers
  at a new feed or copy position after rebuilding.
- The graph feed's `next` position stops after the last committed writer, so a
  reader no longer skips a later write that reuses a transaction number after a
  server crash. Polls in read-only transactions were exposed to this.
- Graph history and feed results expose `changed_at`, sampled while the change
  is written. Object and association deletes use the delete journal time and
  still return the previous values. Attribute reads through `Revision.committed_at`
  and `FeedChange.at` continue to work. Dataclass constructors, `asdict` output and
  `replace` keyword arguments use `changed_at`.
- FR-24 was withdrawn. Direct writes to canonical tables outside Truss are
  unsupported and unrecorded. Mutations through SQL compiled for the engine or
  through its installed write routines remain journaled.
- Graph feed, neighborhood and entity-event reads accumulate a page in linear
  time. Each item is measured once, and the page is serialized once. Page bytes,
  cuts and refusals are unchanged.
- Graph object, edge, neighbourhood, history and feed reads succeed in a
  read-only transaction. Object and history reads already did. The read-only
  feed used to report an edge change as a node change of the association
  record. Edge and neighbourhood reads resolve a type or relationship through
  catalog reference routines that take no row lock, and only in a read-only
  transaction; a read-write graph read still takes `FOR SHARE` on the catalog
  head. A read whose catalog changes between its statements refuses rather
  than returning a value with a field missing. An empty leftover of that
  revision setting is unset, and the comparison runs only in a read-only
  transaction, so a later read or write on the same connection still succeeds.
  An object read returns the complete current value when the acceptance
  commits before that statement. History reports a locked catalog as retryable
  and uses history-unavailable when the requested history is gone.

- Lakebase install refusal (`third_party_grant`, `databricks_gateway`) diagnosed: platform event triggers
  grant every new schema, table and sequence to four platform roles. No Truss behavior changes; the
  existing `tolerated_grantees` / `--tolerated-grantee` policy admits them when the operator names all
  four. CONTRACT-008 records the observed ACLs and the access this accepts; native tests reproduce the
  trigger shape on pgserver 18.6. Lakebase is still not qualified.

## 0.0.58 - 2026-12-10

- PostgreSQL server version (ADR-012): the psycopg host, the catalog runtime installer and the installed
  runtime's install routine admit any PostgreSQL 18 server at or above 18.6, not only 18.6. A managed
  service on 18.7 was refused with "Selected psycopg/libpq/PostgreSQL tuple required". The psycopg
  version, implementation and libpq stay exact. Tested natively on pgserver 18.6 only; later minors are
  admitted but not run in CI, and managed services are not claimed. The security, preparation and
  action-store surfaces still require exactly 18.6. `truss-migrate status/verify` use the same admission. `runtime.sql` changed, so the migration baseline
  was regenerated.

## 0.0.57 - 2026-12-08

- Graph interface (ADR-011, FEAT-009, CONTRACT-016): `truss.graph.GraphInterface` treats association
  relationships as edges with ids. It puts and deletes objects and edges by key in groups, with an
  expected version (any, absent or a number); reads them by key; lists an object's incident edges in a
  fixed order with a cursor and a byte budget; returns decoded history per object or edge; and reads the
  feed after an opaque position. An unchanged put reports `unchanged` and does not bump the version.
  Receipt revisions are writer transaction ids, not feed positions.
- The graph operations are Weft compile/check pairs (`truss-host/0.2`, Weft CONTRACT-020): Weft plans
  every statement and decodes every result; the Python host only builds the input, runs Weft's
  statements under its transaction custody and decodes the outcome. Requires the `query` extra
  (umf-weft 0.4.59, was 0.4.58). `scripts/check-host-thinness.py` now covers `graph.py` and
  `graph_closure.py`.
- Scoped closure check (ADR-011 D8): `truss.graph_closure.inspect_graph_closure` qualifies the installed
  graph routines, also as a Weft pair.
- New installed routines in `graph.sql`, including `graph_entity_events`, which returns an entity's
  retained events in one bounded call. The migration baseline was regenerated; databases from earlier
  Truss versions are not migrated.
- Python host only, qualified on pgserver PostgreSQL 18.6 in schema `truss`; Lakebase and other managed
  services are not claimed. Known gaps are listed in CONTRACT-016.

## 0.0.56 - 2026-12-07

- Query: Weft relationship and scalar queries work again. The 0.76 runtime release id was
  `truss-catalog-runtime/0.76-temporal-candidate`, which umf-weft 0.4.57 refuses ("Selected runtime
  context or limits refused"); it is now `truss-catalog-runtime/0.76-candidate`.
- Temporal values (date, instant and local timestamps) and bulk job control are included and are
  experimental.
- Supported database: PostgreSQL 18.6 (`pgserver-pg18` for local use). The `truss-migrate` baseline was
  regenerated for this runtime; databases from earlier Truss versions are not migrated.
- Release process: tag-driven `release.yml` publishes `umf-truss` to PyPI with trusted publishing; CI runs
  the Python test suite and the README quickstart on Linux. Committed run evidence, receipts and the
  security prototype were removed from the repository.
- Hosts (ADR-010, CONTRACT-015): Truss runs as thin hosts over Weft. `installation.inspect` is available
  from a Rust CLI (`truss`), Go (`truss-go`), TypeScript (`truss-ts`) and Python (`truss-py`), each on
  its native driver; `scripts/check-host-parity.py` requires identical outcomes from all four. Python's
  `inspect_installation` now delegates to Weft.
- The `query` extra requires umf-weft 0.4.58 (was 0.4.57), which adds the Truss host operations. The
  temporal compiler binding is enrolled for the 0.4.58 Linux x86_64 wheel, and the migration baseline
  was regenerated for the new runtime manifest.

## 0.0.55

Optional `operation_timeout_ms` on `CatalogReferenceAssembly.install_in_transaction`, up to 180 s, for slow
fresh installations. Default behaviour is unchanged.

## 0.0.54

Adds the standalone `LocalTimestampValue` carrier. Temporal storage and queries were not yet available.

## 0.0.53

Fresh-install baseline dated 2026-11-02 on the source-custody runtime from 0.0.52. Predecessor migration
routes and historical receipt recovery were retired.

## 0.0.52

Feed source custody handle and a native 0.74 to 0.75 migration edge (superseded by 0.0.53).

## 0.0.51

First release under the `umf-truss` distribution name; same execution, owner and compiler cohort as 0.0.50.

## 0.0.50

Fewer synchronous database submissions during fresh installation; PostgreSQL 18.6, psycopg 3.3.6, UMF 0.10,
Weft 0.4.51.

## 0.0.44 to 0.0.49

Python embedder delivery for the Hohfeld feedback (0.0.44 to 0.0.45), explicit local PostgreSQL launcher
(0.0.46), forward runtime migration (0.0.47), query ABI 1.2 with native-indexed exact equality (0.0.48) and
managed platform grants (0.0.49).

## 0.0.1 to 0.0.43

Initial development: catalog registration, typed object and edge mutation, receipts, key lookup, pages,
history, imports and committed feeds.
