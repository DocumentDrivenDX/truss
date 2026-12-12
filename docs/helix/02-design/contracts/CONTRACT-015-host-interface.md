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

**When the savepoint ends.** By default each round runs in its own operation savepoint, which the
host releases after the round, or rolls back when a statement failed (Weft CONTRACT-020 §2.3).
Some hosts and operations keep one savepoint until the last check:

- every host, for an operation with the obligation `checked_savepoint`;
- a host whose checks can be cancelled or run out of memory, for every operation. That is the Go
  host, where a call into Weft stops with its context or at its memory limit.

Such a host opens the savepoint before the first round and after any `setup`, keeps it through
every round and check, and releases it only when the final check returns `ok`. On any other end it
rolls back to it and then releases it. A native error inside a round is rolled back to a savepoint
of that round, so that a continuation program can still run.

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
  savepoint of the round and reports the error to the check.
- **Commands, for the installing steps only** (Weft CONTRACT-020 §15). A command has `columns` 0 and
  no `params`, and may hold several SQL statements, for example a release file. The host sends its
  text unchanged, reads the result of every statement in it, and reports `{"rows": []}`. A row from
  any of them is an `execution_obligation`.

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
| Commands with several statements | Only for the installing steps: the simple query protocol, on the same connection, with the text unchanged and every result read to the end |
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

**Status:** implemented by the Python and Go hosts. The version belongs to each request, and a program echoes it. Weft
CONTRACT-020 §2.1 lists which operation accepts which version. A host that sends 0.1 and 0.2 stays
as it is: it gets the same programs, and Weft refuses it only the three copy store operations, the three
installing ones (§15) and the fixed body check of `graph.closure.inspect`.

Before a host sends 0.3 with any operation it does all of the following, as Weft CONTRACT-020
defines it:

| Duty | Weft CONTRACT-020 |
|---|---|
| The program member `setup` and the obligation `transaction_setup` | §2.9 |
| The obligation `checked_savepoint`, in place of `operation_savepoint` | §14 |
| The cleanup after a refusal, an error or a stop, with the signal `transaction_unusable` | §14 |
| The obligation `stream_rows`, with the row check as a third function | §14.2 |
| Commands with several statements, if the host offers the installing steps | §15 |

It also refuses a Weft binding that reports an older protocol. In these programs `setup` takes the
place of a `truss.runtime_digest` that the host sets on its connection. For custody, CONTRACT-007
still wins: a host whose own savepoint encloses the operation runs the checks before it ends it.

### Operation set

| Operation | Truss API | Status |
|---|---|---|
| `installation.inspect` | `inspect_installation` | Slice 1: Weft operation and all four hosts |
| `object.read` | `read_object` | Next; Weft engine read exists, Truss envelope to be added |
| `catalog.view` | `view_catalog` | Planned; Python logic to move to Weft |
| `catalog.accept` | `accept_catalog` | Experimental in the Go bootstrap with a prepared bundle |
| `group.apply` | `apply_group` | Planned; mutation, gated by installed closure qualification. CONTRACT-016 adds key-addressed put and delete |
| `import.apply` | `import_objects` | Planned; mutation, gated as above |
| `feed.read`, `feed.ack` | `read_feed`, `ack_feed` | Planned |
| `history.read` | `read_history` | Planned |
| `object.read_by_key`, `edge.read_by_key` | `read_object_by_key`, `read_edge_by_key` | Proposed (CONTRACT-016) |
| `edges.neighborhood` | `list_incident_edges` | Proposed (CONTRACT-016) |
| `history.revisions` | `entity_revisions` | Proposed (CONTRACT-016) |
| `feed.read_after` | `read_feed_after` | Proposed (CONTRACT-016) |
| `graph.replace`, `graph.changes`, `graph.reset_positions` | `replace`, `changes`, `reset_positions` | Experimental in Go on copy stores (ADR-013) |
| `installation.install`, `module_access.grant` | `install`, `configure_access` | Experimental in Go for a fresh private database (below) |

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

### Go module

**Status:** experimental (ADR-013). Go implements the API below, `InspectInstallation` and `RunOperation`.

Package `truss` (`github.com/DocumentDrivenDX/truss/hosts/go`) works on the caller's `pgx`
transaction and never begins or settles it. The transaction must be `READ COMMITTED`, and the
session's time zone `UTC`.

```go
// OpenCatalog reads a prepared bundle, a file the consumer commits. ErrCatalogOutdated means
// it was prepared for another Truss release. It needs no database.
func OpenCatalog(bundle []byte, o CatalogOptions) (*Catalog, error)

// WeftMemory is the most memory, in bytes, that one WebAssembly instance of Weft may use for
// this catalog. 0 selects 512 MiB. Other limits must be 64 MiB to 4 GiB
// inclusive and round down to 64 KiB pages.
type CatalogOptions struct{ WeftMemory int64 }

func NewGraph(c *Catalog) *Graph

// Types as named in the UMF document. Numbers in a Value are text, never float64.
type NodeType struct{ DocumentID, ModuleID, RecordID string }
type LinkType struct{ DocumentID, ModuleID, RelationshipID string }
type Value struct{ /* opaque */ }
func String(s string) Value
func Integer(s string) Value
func Decimal(s string) Value
func Timestamp(s string) Value
func Date(s string) Value
func Binary(b []byte) Value
func Bool(b bool) Value
func Null() Value
func List(items []Value) Value
func Map(entries []Field) Value
// Kind names the CONTRACT-010 cell kind. Other accessors return their zero value
// for a different kind. Text reads strings, integers, decimals, dates and timestamps.
func (v Value) Kind() string
func (v Value) Text() string
func (v Value) Bool() bool
func (v Value) Bytes() []byte
func (v Value) Items() []Value
func (v Value) Entries() []Field
// JSON round trips use a single spelling for equal cells, including U+2028 and U+2029.
func (v Value) MarshalJSON() ([]byte, error)
func (v *Value) UnmarshalJSON(raw []byte) error

type Field struct { Name string; Value Value }
type Ref struct { Type NodeType; Key []Value }
type LinkRef struct { Type LinkType; Key Value }
type Node struct { Ref; Fields []Field; Version string } // Version: display only, ignored on writes
type Link struct { LinkRef; Source, Target Ref; Fields []Field; Version string }

// A Scope is one part of the graph, for example one project, with all its nodes and the links
// that start at them. The catalog declares which key field holds Name.
type Scope struct { Name string; Nodes []Node; Links []Link }

type ReplaceOptions struct {
	Remove     []string // stored scopes to delete; one that is not stored is ignored
	AllowEmpty bool     // needed, with Remove, to store an empty graph
}
type ReplaceResult struct{ Created, Changed, Deleted, Unchanged int }

// Replace makes the stored graph equal to scopes, the complete set. Call it only after every
// scope was read successfully. It checks the whole result first and then writes only
// differences. Unset values, duplicate field names and NULs in fields are invalid
// and identify the item and field in the refusal. On *ReplaceError nothing has changed and tx is still usable. ErrBusy means
// another writer is active; Replace never waits. Repeating a call is safe.
func (g *Graph) Replace(ctx context.Context, tx pgx.Tx, scopes []Scope, o ReplaceOptions) (*ReplaceResult, error)

type ReplaceError struct {
	// "unlisted_scope", "empty", "duplicate", "wrong_scope", "missing_end", "too_large",
	// "second_replace", "invalid", "multiplicity"
	Reason string
	Total  int // everything that was found; at most 100 scopes, nodes and links are listed
	Scopes []string
	Nodes  []RefusedNode
	Links  []RefusedLink
}

// Fields names the fields that were refused, at most five. It is set only for "invalid".
type RefusedNode struct { Ref; Fields []string }
type RefusedLink struct { LinkRef; Fields []string }

// Exactly one field is set.
type Change struct { Node *Node; Link *Link; DeletedNode *Ref; DeletedLink *LinkRef }

// MarshalJSON writes exactly one Weft copy.apply item (CONTRACT-020 §16).
// Exactly one of node, link, deletedNode or deletedLink is present.
// Keys are arrays of cells, types are triples and values are keyed by field name.
func (c Change) MarshalJSON() ([]byte, error)

// The callback must not use tx while the stream is open.
// Changes calls each for everything that changed after a position, or for the whole graph when
// after is empty. Everything is from one committed moment. Each type and key comes once, in no
// promised order. A later answer may repeat an item but never misses one.
//
// The new position is returned only when the answer is complete. On any error, including one
// returned by each, discard what was received, end tx and ask again with the old position. *StartOverError means: ask with an empty position, and keep the old copy
// until the new one is complete. ErrNotReady means: no Replace has been committed yet.
func (g *Graph) Changes(ctx context.Context, tx pgx.Tx, after string, each func(Change) error) (position string, err error)

type StartOverError struct{ Reason string } // "epoch", "malformed", "future"

// ResetPositions makes every position given out so far start over. On a PostgreSQL of your own,
// the operator must call it after every restore, copy, rollback or promotion, before anyone
// uses the database. Truss cannot detect these operations.
// The login of tx must have the installation's registrar role and not be a superuser.
func ResetPositions(ctx context.Context, tx pgx.Tx) error
```

Errors: `ErrBusy`, `ErrNotReady` and `ErrCatalogOutdated` work with `errors.Is`, the error types
with `errors.As`. `*OutcomeError` carries every other code or class unchanged, so refused access
and temporary failures stay distinct. `ErrTransactionUnusable` is joined to the first error when the
cleanup could not be confirmed (Weft CONTRACT-020 §14); the caller must then roll back. Limits: 1 MiB for one node or link,
counted as `Changes` sends it, and 16 MiB for one `Replace`. `Replace` and `Changes` work only on a
store created with `key_reuse = allow`, where `Replace` is the only graph write. Cancelling `ctx` stops the running statement and the running Weft call.
During a `Replace` or `ResetPositions` statement pgx closes the connection on cancellation.
A cancelled `Changes` stream uses PostgreSQL statement cancellation and normally keeps the
connection usable. If that fails the host closes the connection to bound the wait.

**Installing.** The first release installs Truss only into a fresh database, with a superuser as
installer, where no other role has been given rights. Anything else is refused before anything is written, and the error points to the
installer of the Python package. The internal Go bootstrap installs the release, creates the
private logins, accepts the catalog and grants access in one caller-owned transaction. It runs
the deferred catalog completion check as the registrar before restoring the administrator.
Installation preserves the session time zone and works with a non-UTC server default.
A copy store that Python installed can be used from Go.

**Weft's memory.** Each call has exclusive use of an instance. The host limits its linear
memory with `CatalogOptions.WeftMemory`. Concurrent calls can each use the full limit.
The host sets no concurrency limit. The default is 512 MiB (ADR-013 D2). A 16 MiB set of many small items can need 422 MiB. A trap or allocation failure returns
`*OutcomeError` with class `execution_obligation` and nothing is stored. The host keeps up
to two idle instances and closes any that trap, fail, are cancelled or exceed 32 MiB.

#### Catalog bundle

The consumer commits the bundle produced for its exact Truss release. Version 1 is one
uncompressed byte stream with the following fields in order.

| Field | Encoding |
|---|---|
| Format | The ASCII bytes `TRUSS-CATALOG/1` followed by one LF |
| Truss release digest | 32 raw SHA-256 bytes of the verbatim `_catalog_runtime/manifest.json` embedded in the Go module. Verify the runtime files against the manifest as part of the release check. One of them is `_catalog_runtime/installation.json`, which the Python installer and Weft both read |
| Prepared acceptance input | An unsigned 64-bit big-endian byte length followed by that many bytes of deterministic UTF-8 JSON: the object `{"input":…,"reportEvidence":…}` of Weft CONTRACT-020 §15. `input` is the input of `catalog.accept`, `reportEvidence` the evidence of its preparation |
| UMF documents | An unsigned 64-bit big-endian document count followed by one unsigned 64-bit big-endian byte length and the verbatim source bytes for each document, in the order of its pin in the prepared input |
| Bundle digest | 32 raw SHA-256 bytes of all preceding bytes, starting at the format line |

Its `input` pins each document by its identity, revision and SHA-256. The count and
order match the pins exactly. Each document identity occurs once, and each digest covers
the original bytes. The bundle tool uses the consumer's explicit source order,
the release's pinned preparation and the supplied acceptance settings. The same ordered
sources, settings and release produce identical bytes on every build. File names, file
metadata, absolute paths and the build time contribute no bytes. The tool preserves source
encoding and line endings, and writes the prepared input as emitted by the pinned preparer.

`OpenCatalog` checks the format, all lengths against the bytes remaining and the bundle
digest through the exact end of the input. It rejects unknown formats, truncation, extra
bytes and bad digests as `*OutcomeError` with code `invalid_input`. A bundle with valid
framing and digest for a different release yields `ErrCatalogOutdated`. For a matching
release it rejects malformed prepared input, duplicate or bad pins, document mismatches
and inputs outside the release's acceptance limits as `invalid_input`. An invalid memory
limit has the same code. The message identifies the failed check. These checks
require no database or store directory. The resulting catalog owns the checked bytes.
The digests bind bytes to the release and to one another. Weft still validates the
prepared input and documents against the installation when accepting the catalog.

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
