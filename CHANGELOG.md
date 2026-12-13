# Changelog

Versions of the Python package `umf-truss` and, starting with 0.1.0, the Go module
`github.com/DocumentDrivenDX/truss/hosts/go`. Before 1.0 there is no upgrade path between Truss
releases; moving to a new release may require a fresh database and loading the data again from its
source. Detailed per-release notes before 0.0.56 are in git history
(`docs/helix/05-deploy/releases/`, tag `v0.0.55` and earlier). Releases up to 0.0.50 were also published
as `truss-toolkit`, which is retired.

## Unreleased

- **No upgrade path before 1.0.** The owner decided that before 1.0 Truss ships no upgrade path
  between releases, superseding the earlier forward-migration decision. Moving to a new Truss
  release may require provisioning a fresh database, installing the new runtime, registering the
  catalog, and loading the data again from its source.
- Added the [PostgreSQL security release runbook](docs/postgresql-security-release.md) covering
  `pgserver` updates and tags, manual Go module tagging, Truss bundled runtime pins, and checks
  while keeping the ADR-012 admission floor (`180006`) separate from the bundled server version.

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
