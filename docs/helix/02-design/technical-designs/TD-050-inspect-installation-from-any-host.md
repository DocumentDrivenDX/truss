---
ddx:
  id: TD-050
  type: technical-design
  activity: design
  status: draft
  authoring:
    home: repo
  links:
    - id: US-050
      kind: informed_by
    - id: SD-008
      kind: informed_by
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
---

# Technical Design: TD-050-inspect-installation-from-any-host

## Scope

**User Story**: [[US-050-inspect-installation-from-any-host]]
**Solution Design**: [[SD-008-host-integration]]

Realize US-050 (`installation.inspect`) as one Weft operation pair and four thin
hosts. This is slice 1 of the [multi-host plan](../../04-build/multi-host-plan.md).

## Technical Approach

The statement and its decoder move out of `packages/python/src/truss/installation.py`
into Weft as a pure compile/check pair. Each host loads its Weft binding, runs
the single statement inside an operation savepoint using text results, and
returns Weft's outcome. Weft-emitted SQL casts every column to `text`, so all
drivers observe identical strings.

## Component Changes

### New: Weft `truss_host` module (Weft repo, `weft-runtime`)

- `compile_truss_installation_inspect_json(request)`: validates the
  `truss-host/0.1` envelope and an empty `input`, and returns the program: one
  statement, seven columns, obligations `text_results` and
  `operation_savepoint`, and a SHA-256 digest over the canonical program.
- `check_truss_installation_inspect_json(program, results)`: verifies the digest
  and the result shape (US-050-AC4) and returns the outcome (US-050-AC1, AC2).
- A generic `call_json(name, input)` dispatcher over the registered operation
  names, used by the C ABI.

### New: Weft `weft-ffi` crate

A cdylib and staticlib exporting `weft_call(const char* name, const char* input)
-> char*` and `weft_free(char*)`, with a C header. JSON in and out, no
callbacks, and no panics across the boundary (`catch_unwind` maps to an error
envelope).

### Modified: `weft-python`, `weft-wasm`

Both export the two new functions under the same names.

### New: Rust CLI host (`hosts/rust`)

A `truss` binary implementing CONTRACT-015 §Host CLI. A small hand-written
argument parser takes the operation, `--database-url` and `--input`;
`tokio-postgres` connects using the URL or `PG*` environment variables. Each
invocation runs one transaction. Statements run in a savepoint through
`query_typed` with `text` parameters, and every result column must be `text`.
The CLI prints the outcome and maps it to the exit codes (US-050-AC6).

### New: Go host (`hosts/go`)

The `truss` package: a cgo binding to `weft-ffi`, a `pgx` v5 adapter using text
result formats inside a caller-supplied `pgx.Tx` and savepoint, and
`InspectInstallation(ctx, tx)`, plus the `truss-go` CLI in `cmd/truss-go`.

### New: TypeScript host (`hosts/typescript`)

`@documentdrivendx/truss`: `inspectInstallation(adapter)`, where `adapter`
implements CONTRACT-015's driver adapter. A `pg` adapter is provided; the Weft
WASM module is loaded from the bundled `weft-wasm` build. The `truss-ts` CLI is
`bin/truss-ts.ts`.

### Modified: Python host (`packages/python`)

`installation.py` keeps the public names `inspect_installation`,
`inspect_installation_in_transaction`, `InstallationObservation` and
`InstallationRelationObservation`. Its body calls the two Weft functions through
the `weft-sql` dependency; `_QUERY` and `_decode_observation` are removed. The
pg8000 `HostConnection` path runs Weft's single read statement without an
operation savepoint: that boundary refuses raw savepoint SQL, and its existing
contract already returns native failures to the host for rollback.

New `truss.host_operations.run_operation(connection, operation, input)` is the
generic CONTRACT-015 runner on a caller's open psycopg 3 transaction (savepoint
through `connection.transaction()`, text results). The `truss-py` console script
(`truss.host_cli:main`) is the Python host CLI over it.

## API/Interface Design

Defined by CONTRACT-015 §Operation set and §Slice 1. Platform names:
`inspect_installation` (Python, Rust), `inspectInstallation` (TypeScript),
`InspectInstallation` (Go) and `truss inspect-installation` (CLI).

## Data Model Changes

None. The operation reads `pg_catalog` only.

## Integration Points

### External Dependencies

- Weft at a pinned revision, in a branch carrying the `truss_host` module.
- `tokio-postgres` 0.7, `pgx` v5, `pg` 8, psycopg 3 (existing pin).

## Security

The statement reads only `pg_catalog.pg_namespace` and `pg_catalog.pg_class`
with a schema-qualified operator set, as today. No credentials are logged. The
CLI reads the password only from the URL or `PGPASSWORD`.

## Performance

One catalog query per call. No measurable concern.

## Testing

Per [STP-050](../../03-test/test-plans/STP-050-inspect-installation-from-any-host.md):

- Weft unit tests for compile and check;
- per-host integration tests against a local PostgreSQL cluster;
- a parity script across hosts;
- a thinness script over host sources.

## Migration & Rollback

The Python public API is unchanged. Rollback means restoring `_QUERY` and
`_decode_observation` in `installation.py`. The new hosts are additive.

## Implementation Sequence

1. Weft `truss_host` module and its unit tests.
2. `weft-ffi`, plus the `weft-python` and `weft-wasm` exports.
3. Rust CLI host.
4. Go host.
5. TypeScript host.
6. Python delegation.
7. Parity and thinness scripts, and CI.

## Risks

| Risk | Mitigation |
|---|---|
| Weft `weft-python` build needs a wheel rebuild for the Python host | Without a Weft binding that exports the pair, `inspect_installation` returns an explicit `Error`, never a guessed observation. Do not release the Python package until the `query` extra pins a Weft release carrying `truss_host` |
| cgo linking differs per platform | Static library in CI on Linux; local builds use the development platform only |
