---
ddx:
  id: CONTRACT-015
  type: contract
  activity: design
  status: draft
  authoring:
    home: repo
  links:
    - id: ADR-010
      kind: informed_by
    - id: ADR-008
      kind: informed_by
    - id: ADR-013
      kind: informed_by
    - id: CONTRACT-007
      kind: informed_by
    - id: CONTRACT-010
      kind: informed_by
    - id: CONTRACT-012
      kind: informed_by
    - id: FEAT-008
      kind: informed_by
---

# Contract: Host interface over Weft operations

**Type:** library/protocol. **Version:** `truss-host/0.1`; `0.2` for the graph operations, `0.3` for checked graph operations (below).
**Status:** draft. Slice 1 (installation inspection) is the first realized
operation; the rest of the operation table is the target surface.

## Purpose

Define the one interface every Truss host implements: the Rust CLI and the
Python, TypeScript and Go modules (ADR-010 D4). It fixes:

- how a host runs a Weft operation;
- what the host's driver adapter must provide;
- how outcomes and failures are reported;
- the public operation set and its naming per platform.

## Scope and Boundaries

- **Weft** owns the shared computation: SQL, parameters, planning, verification
  and decoding.
- **The host** owns I/O, custody and API shape.
- **UMF** semantics reach hosts only through Weft.
- CONTRACT-007 and ADR-008 custody rules apply unchanged. This contract states
  how hosts realize them; it does not relax them.

## Normative Surface

### Operation protocol

Every public operation follows the same loop:

```
request ──compile──▶ program ──host executes──▶ results ──check──▶ outcome | program
```

1. **Compile.** The host passes a request envelope to the Weft operation's
   compile function and receives a program, or a refusal.
2. **Execute.** The host runs the program's statements in order on the caller's
   connection, inside one operation savepoint, and collects each statement's
   result.
3. **Check.** The host passes the original program and the results to the Weft
   check function. It returns one of three things:
   - a terminal outcome (`ok`, `refused` or `error`);
   - a refusal;
   - a continuation program, for operations whose next statements depend on
     earlier rows. The host repeats from step 2 with it.

The host never edits, filters or reorders statements, parameters or rows. Each
operation has a bounded number of continuation rounds, carried in the program.
The host refuses with `execution_obligation` when that bound is exceeded.

#### Request envelope

```json
{"protocol": "truss-host/0.1", "operation": "installation.inspect", "input": { }}
```

`input` is operation-specific and defined by the Weft operation's schema.
Values inside it use CONTRACT-010 exact transport: integers, decimals and
timestamps are strings tagged with a family, never JSON numbers.

#### Program

```json
{
  "protocol": "truss-host/0.1",
  "operation": "installation.inspect",
  "round": 1,
  "max_rounds": 1,
  "statements": [
    {"sql": "SELECT ...", "params": [{"family": "text", "value": "truss"}], "columns": 7}
  ],
  "obligations": ["text_results", "operation_savepoint"],
  "digest": "sha256:..."
}
```

- `params` are bound positionally (`$1`, `$2`, …), each sent as text.
- `columns` is the exact column count the host must observe.
- `obligations` lists what the host must enforce. A host that does not
  recognize an obligation refuses before executing anything.
- `digest` covers the program so that the check can detect a changed program.

#### Results

```json
{"statements": [{"rows": [["true", "r", null]]}]}
```

or, for a failed statement:

```json
{"statements": [{"error": {"class": "native", "sqlstate": "42501"}}]}
```

- Every cell is a string or `null`. SQL NULL becomes `null`.
- The host never applies driver decoding to numbers, JSON or timestamps.
- Statements after the first error are not executed. The host rolls back to the
  operation savepoint and reports the error.

#### Outcome

```json
{"outcome": "ok", "value": { }}
{"outcome": "refused", "code": "authorization_denied", "detail": { }}
{"outcome": "error", "class": "execution_obligation", "message": "..."}
```

Hosts map these to platform idioms: Python and TypeScript return
`Ok`/`Error`-style results, Go returns `(value, error)`, and Rust returns
`Result`. The `code` and `class` values pass through unchanged.

### Driver adapter

Each host implements this adapter over its native driver:

| Capability | Requirement |
|---|---|
| Parameterized execution | Positional text parameters; no persistent prepared statements required (FR-43) |
| Text results | Every column returned as text or NULL; the observed column count is reported |
| Savepoints | Create, release and roll back to a named operation savepoint inside the caller's transaction |
| Error classes | `native` with SQLSTATE, `transport_lost`, `cancelled`, `deadline` |
| Deadline | A per-operation deadline that cancels the running statement |

The adapter never begins, commits, rolls back or retries the caller's
transaction. When the outcome of a transport loss or cancellation is unknown,
the host reports `transport_lost`; it never reports success. Native SQLSTATE
`P1403` maps to business `authorization_denied`. Every other SQLSTATE keeps its
execution meaning (CONTRACT-007).

| Host | Driver | Text-result mechanism |
|---|---|---|
| Rust | `tokio-postgres` | `simple_query` for unparameterized statements; otherwise `query_raw` with text-format results |
| Python | psycopg 3 | `binary=False`, text loaders for every type OID |
| TypeScript | `Bun.sql` / `pg` | Statement-level text cast (`::text`) emitted by Weft; raw text type parsers for `pg` |
| Go | `pgx` v5 | `QueryResultFormats{pgx.TextFormatCode}`, raw `[]byte` values |

Weft-emitted SQL casts every result column to `text`. That gives every driver
the same values even where a driver cannot disable its own decoding.

### Weft operation binding

Each Truss operation `X` corresponds to the Weft functions
`compile_truss_X_json(request) -> program_or_refusal` and
`check_truss_X_json(program, results) -> outcome_or_program`. They are exposed by:

- `weft-python` as module functions;
- `weft-wasm` as exported functions;
- the Weft C ABI (`weft-ffi`) as `weft_call(name, input) -> output`, with the
  output freed by `weft_free`;
- the Weft crates directly, for the Rust CLI.

All of them are JSON in and JSON out, with no callbacks and no I/O. A host pins
the Weft version it was qualified against and refuses a binding that reports a
different `truss-host` protocol major version.

### `truss-host/0.3`

**Status:** implemented by the Python host. The version belongs to each request, and a program echoes it. Weft
CONTRACT-020 §2.1 lists which operation accepts which version. A host that sends 0.1 and 0.2 stays
as it is: it gets the same programs, and Weft refuses it only the three copy store operations and the fixed
body check of `graph.closure.inspect`.

Before a host sends 0.3 with any operation it does all of the following, as Weft CONTRACT-020
defines it:

| Duty | Weft CONTRACT-020 |
|---|---|
| The program member `setup` and the obligation `transaction_setup` | §2.9 |
| The obligation `checked_savepoint`, in place of `operation_savepoint` | §14 |
| The cleanup after a refusal, an error or a stop, with the signal `transaction_unusable` | §14 |
| The obligation `stream_rows`, with the row check as a third function | §14.2 |

It also refuses a Weft binding that reports an older protocol. In these programs `setup` takes the
place of a `truss.runtime_digest` that the host sets on its connection. For custody, CONTRACT-007
still wins: a host whose own savepoint encloses the operation runs the checks before it ends it.

### Operation set

| Operation | Truss API | Status |
|---|---|---|
| `installation.inspect` | `inspect_installation` | Slice 1: Weft operation and all four hosts |
| `object.read` | `read_object` | Next; Weft engine read exists, Truss envelope to be added |
| `catalog.view` | `view_catalog` | Planned; Python logic to move to Weft |
| `catalog.accept` | `accept_catalog` | Planned; needs UMF admission through Weft |
| `group.apply` | `apply_group` | Planned; mutation, gated by installed closure qualification. CONTRACT-016 adds key-addressed put and delete |
| `import.apply` | `import_objects` | Planned; mutation, gated as above |
| `feed.read`, `feed.ack` | `read_feed`, `ack_feed` | Planned |
| `history.read` | `read_history` | Planned |
| `object.read_by_key`, `edge.read_by_key` | `read_object_by_key`, `read_edge_by_key` | Proposed (CONTRACT-016) |
| `edges.neighborhood` | `list_incident_edges` | Proposed (CONTRACT-016) |
| `history.revisions` | `entity_revisions` | Proposed (CONTRACT-016) |
| `feed.read_after` | `read_feed_after` | Proposed (CONTRACT-016) |
| `graph.replace`, `graph.changes`, `graph.reset_positions` | `replace`, `changes`, `reset_positions` | Proposed (ADR-013) |
| `installation.install`, `access.configure` | `install`, `configure_access` | Proposed (ADR-013) |

Names are snake_case in Python and the Rust CLI, camelCase in TypeScript, and
PascalCase in Go (`InspectInstallation`). The CLI subcommand is the kebab-case
form (`truss inspect-installation`).

#### Slice 1: `installation.inspect`

- **Input:** `{}`.
- **Program:** one statement that reads the `truss` namespace and the fixed
  relation set (`schema_head`, `schema_rev`, `schema_doc`,
  `catalog_acceptance_report`, `installation_marker`, `object`) from
  `pg_catalog` only. It returns seven text columns: the namespace flag
  (`"true"`/`"false"`) followed by each relation's `relkind`, or NULL.
- **Value:**

  ```json
  {"namespace_present": true,
   "relations": [{"name": "schema_head", "kind": "r"}],
   "readiness": "unverified",
   "scope": "current_snapshot_catalog_footprint"}
  ```

- **Errors:** a wrong row count, a non-text value, a namespace flag outside
  `true`/`false`, a `relkind` longer than one character, or relations reported
  without the namespace each yield `execution_obligation`. A malformed response
  never becomes an "absent installation" claim.
- **Non-claims:** the observation proves no readiness, reads no application
  data and validates no definition.

### Host CLI (every host)

Every host ships a command-line program with one identical interface, so that a
single end-to-end suite drives all four hosts the same way. The Rust host's
`truss` binary is the production CLI. The other hosts ship the same interface as
`truss-py` (Python), `truss-ts` (TypeScript) and `truss-go` (Go). Each is a thin
shell over that host's public API, never a separate code path.

- `<cli> <operation> --database-url URL [--input JSON]`, where `<operation>` is
  the kebab-case operation name (`inspect-installation`). `--input` defaults to
  `{}`.
- Each invocation runs one operation in its own transaction through the host's
  public API and native driver. It commits when the outcome is `ok` and rolls
  back otherwise.
- It prints exactly one line to stdout: the outcome envelope as JSON. Diagnostics
  go to stderr.
- Exit codes: `0` for `ok`, `2` for `refused`, `1` for `error` (including
  `connection_failed` when no connection can be made), and `3` for configuration
  or usage errors.
- Credentials come only from the URL or the standard `PG*` environment
  variables. They are never printed.

The end-to-end suite compares the canonical JSON of each CLI's output and its
exit code for the same database state.

### Conformance

The conformance corpus holds, for each operation, the input, any database setup,
and the expected outcome. Every host runs the same cases through its host CLI,
which exercises its public API, against an owned pgserver cluster (AGENTS.md).
Host-native tests additionally cover what a CLI cannot show, such as custody of
a caller-supplied transaction. A host's receipt names the
host, driver version, Weft version, PostgreSQL version and platform.

#### Slice 1 acceptance (`installation.inspect`)

Tests cite these IDs with `@covers`.

- **CONTRACT-015-AC1**: with no `truss` schema, each host returns `ok` with
  `namespace_present` false and all six kinds null. A same-named relation in
  another schema is not reported.
- **CONTRACT-015-AC2**: with `truss.schema_head` a table and `truss.object` a
  view, each host reports kinds `r` and `v`, the others null.
- **CONTRACT-015-AC3**: for the same database state, the four host CLIs print
  identical outcome JSON after key-order canonicalization and exit with the
  same code (`scripts/check-host-parity.py`).
- **CONTRACT-015-AC4**: Weft's check turns a wrong column count, a flag other
  than `true`/`false`, a kind longer than one character, relations without the
  namespace, or a changed digest into `error` / `execution_obligation`.
- **CONTRACT-015-AC5**: inside an open caller transaction with prior
  uncommitted work, the work stays visible and the transaction stays open.
- **CONTRACT-015-AC6**: every host CLI exits 0 with the envelope, 1 when the
  database is unreachable, 3 when nothing is configured, and never prints the
  password.
- **CONTRACT-015-AC7**: host sources hold no SQL text or result decoding
  (`scripts/check-host-thinness.py`).

The commands are in `hosts/README.md`; CI is `.github/workflows/hosts.yml`.

## Precedence and Compatibility

- CONTRACT-007 and ADR-008 govern custody. Where this contract and CONTRACT-007
  differ on custody, CONTRACT-007 wins.
- CONTRACT-010 governs value transport inside `input` and `value`.
- The protocol string is `truss-host/<major>.<minor>`. A host refuses a Weft
  binding with a different major version. Minor versions add operations or
  optional fields only.
- Each Weft operation's own request and result schemas are versioned in Weft.
  This contract fixes only the envelope and the host obligations.

## Error Semantics

| Situation | Outcome |
|---|---|
| Compile refuses the request | `refused` with Weft's code; nothing is executed |
| Unknown obligation in a program | `error` / `execution_obligation`, before any statement runs |
| Observed column count differs from `columns` | `error` / `execution_obligation` |
| Native error, SQLSTATE `P1403` | `refused` / `authorization_denied` |
| Native error, any other SQLSTATE | `error` / `native`, with the SQLSTATE |
| Transport lost or outcome unknown | `error` / `transport_lost`; never `ok` |
| Cancellation or deadline | `error` / `cancelled` or `deadline` |
| Check detects a malformed result or a changed program digest | `error` / `execution_obligation` |
| Continuation rounds exceed `max_rounds` | `error` / `execution_obligation` |

After any `error`, the host has rolled back to the operation savepoint when the
connection is still usable. The caller's transaction is left to the caller.

## Examples

`installation.inspect` on a database with no `truss` schema:

```json
{"outcome": "ok", "value": {
  "namespace_present": false,
  "relations": [
    {"name": "schema_head", "kind": null},
    {"name": "schema_rev", "kind": null},
    {"name": "schema_doc", "kind": null},
    {"name": "catalog_acceptance_report", "kind": null},
    {"name": "installation_marker", "kind": null},
    {"name": "object", "kind": null}],
  "readiness": "unverified",
  "scope": "current_snapshot_catalog_footprint"}}
```

The same call from the CLI:

```bash
truss inspect-installation --database-url postgresql:///app
```
