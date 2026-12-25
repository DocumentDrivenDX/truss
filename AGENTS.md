# Working in truss

Truss is an embeddable, property-oriented graph store on PostgreSQL whose types come from
UMF documents. The shipped product is the Python package `umf-truss` (`packages/python`).

## Build and test
- `bun install --frozen-lockfile && bun run typecheck && bun test`
- `python -m build packages/python`
- `pip install "dist/*.whl[local,native,query]" pytest pytest-xdist`, then
  `cd packages/python/tests && pytest -n 4 -m "not slow"`
- `python packages/python/examples/quickstart.py /tmp/truss-demo` must keep working.
- CI (`.github/workflows/ci.yml`) runs the same on Linux. Run native checks only on your own
  platform. Never start PostgreSQL on TCP; `LocalPostgres` uses a private Unix socket.
- A draft pull request gets quick checks only. Mark it ready for review to get the full run.
  A new push cancels the older run of the same pull request.

## Supported database
PostgreSQL 18.7 is the tested server (ADR-012 admits any PostgreSQL 18.x at or above 18.6 across all runtime, local `pgserver-pg18>=18.6.1,<19`, and internal paths): `pgserver-pg18` (18.7.0 on PyPI) for local use or a host-supplied connection. The host owns any pool.

## Decisions in force
- ADR-015 (supersedes ADR-010 and the remaining decisions of ADR-001): all logic is pure Rust owned by
  UMF, including Truss's storage access logic in its own crate, reached through one interface per
  language (Python native wheel, TypeScript WebAssembly, Go cgo over a C ABI). Hosts are minimal
  native I/O and hold no logic; the Python package stays the shipping path while its internals move
  to the shared logic. Never hold stored integers, decimals or timestamps in a JS `number`/`Date`;
  hosts return text that the core parses exactly.
- ADR-003: the tested Python 3.11+ implementation is the shipped engine. Do not reimplement Weft or
  UMF semantics; its Bun-free and key-derivation amendments are amended by ADR-015.
- ADR-002: generic catalog storage. Adding a type, property, key or relationship adds catalog rows,
  never columns, tables, partitions or per-type indexes. Objects are one table keyed on
  `(id, type_id)`; business identity (UMF keys) is in `object_key`; values are one JSONB map per object
  keyed by property id (missing = absent, JSON null = explicit null); unknown data goes in `retained`.
  Edges have typed endpoints. The object row is canonical; the journal records per-property history
  in the same transaction. No per-type DDL or CHECK constraints; cross-row rules lock the parent
  (`FOR NO KEY UPDATE`) or run SERIALIZABLE.
- ADR-004 to ADR-008: document-qualified catalog identity, complete group receipts, exact numeric
  carriers, complete historical envelopes, trusted embedding host.
- ADR-011: the graph interface (CONTRACT-016) runs on the UMF engine. Edges with ids are UMF
  association relationships; writes are key-addressed group operations; feed positions are opaque
  strings; the schema stays `truss` for 0.0.57. Its write path is exposed only after the routine
  closure check passes in CI: today scoped to its installed routines; after family LP, to every
  surviving definer (classes T, R, F, B, I) and the LP policies and grants (ADR-015 D13).

## Boundaries
- UMF owns metadata semantics, SQL generation and all logic, in Rust, including Truss's storage
  access logic in its own crate. Weft owns generic logical SQL lowering. Truss owns the host
  contracts, the database-backed fixture runs and minimal native I/O hosts. Truss consumes UMF;
  Truss storage semantics are specified and implemented in UMF's workspace. Carry missing concepts
  in a truss-owned UMF extension vocabulary and propose them upstream.
- Truss is property-oriented: the property value and edge are the unit of storage and mutation;
  document-shaped views are derived. It is not part of Axon.
- Never silently lose meaning: keep UMF documents verbatim, retain data that binds to no known field,
  and report for each UMF assertion whether the database, the engine or nothing enforces it.

## Comment and suppression contract
Comments are only for URL-backed external quirks, Rust `// SAFETY:` justifications, `@covers`/ADR/CONTRACT/TD references where non-obvious, public API docs for externally consumed libraries, license headers, and build directives or shebangs.
Every suppression carries a reason in the tool's own syntax (`reason = "..."` for Rust attributes).
No history, bead IDs, review findings, dividers, commented-out code or unlinked TODOs.
`bun run lint:comments` enforces this on lines added since the merge base.

## Rules
- Do not commit run outputs, logs, wheels, zips or captures. `scripts/size-guard.sh` fails on tracked
  files over 1 MB.
- A support claim in README or docs needs a CI test that exercises it; otherwise call it experimental.
- Releases: bump `packages/python/pyproject.toml`, add a CHANGELOG section, tag `vX.Y.Z` on main;
  `release.yml` does the rest for Python.
- For an approved Go release, run `python3 scripts/release-go-host.py --version vX.Y.Z` from the
  release commit on main. It builds the release-only commit, smoke-tests `go get` of it and creates
  the local annotated tag `hosts/go/vX.Y.Z`. Publish only that Go tag. Keep the generated copy off
  main (ADR-013 D3).
- Design docs are in `docs/helix/` (PRD, features, ADRs, architecture, contracts). Update the ADR or
  contract when behaviour changes.
