---
ddx:
  id: CONTRACT-015
  type: contract
  activity: design
  status: draft
  authoring:
    home: repo
  links:
    - id: ADR-015
      kind: informed_by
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

# Contract: Host interface over the shared Truss logic

**Type:** library/protocol. **Version:** `truss-host/0.1`; `0.2` for the graph operations, `0.3` for checked graph operations (below).
**Status:** draft. Slice 1 (installation inspection) is the first realized
operation; the rest of the operation table is the target surface. The program protocol is the
one every host runs today against Weft's compile/check pairs. ADR-015 moves those functions into
UMF's Truss storage crate without changing their shape (family L0); later families recast them
(below, "Program contracts").

## Purpose

Define the one interface every Truss host implements: the Rust CLI and the
Python, TypeScript and Go modules (ADR-015 D5, D14). It fixes:

- how a host runs an operation of the shared logic: its fixed functions, in order;
- what the host must enforce between those functions (its obligations);
- what the host's driver adapter must provide;
- how outcomes and native failures are reported and classified;
- the public operation set and its naming per platform;
- what the thinness check and the parity check cover.

## Scope and Boundaries

- **The shared logic** (ADR-015 D1, D3) owns every decision: SQL text, parameters, planning,
  verification, decoding, refusals and the classification of native failures. It is pure Rust,
  owned by UMF, in the Truss storage crate, and reached through UMF's one dispatch. Weft supplies
  generic logical SQL lowering inside it. Until a family moves (ADR-015 D17, D20), its functions
  are still Weft's compile/check pairs and this contract applies to them unchanged.
- **The host** owns I/O, custody, sequencing and API shape (ADR-015 D2): connections,
  transactions, savepoints, driver calls with text results, cancellation and deadlines, calling
  the fixed functions in the order below, and mapping named outcomes to platform types.
- **UMF** semantics reach hosts only through the shared logic.
- CONTRACT-007 and ADR-008 custody rules apply unchanged. This contract states
  how hosts realize them; it does not relax them.

## Normative Surface

### Hosts

| Host | Package | Driver | Interface to the shared logic | Text-result mechanism | Status |
|---|---|---|---|---|---|
| Python | `umf-truss` (`packages/python`) | psycopg 3 | The `umf-core` wheel's dispatch. Weft's `umf_weft` module until family L0 reaches it | `binary=False`, text loaders for every type OID | Ships. Moves one family per release (ADR-015 D17) |
| TypeScript | `@documentdrivendx/truss` (`hosts/typescript`) | `pg` on Node 22 or later; `Bun.sql` on Bun | End state: UMF's WebAssembly package, no native Node addon. Today: Weft's WebAssembly build (`hosts/typescript/src/weft.ts`) | Statement-level `::text` casts emitted by the shared logic; raw text type parsers for `pg` | Rebuilt on demand (ADR-015 D5, D19) |
| Go | `truss` Go module (`hosts/go`) | `pgx` v5 | UMF's Go package (`bindings/core/go`): cgo over a C ABI, JSON in and out (ADR-015 D11) | `QueryResultFormats{pgx.TextFormatCode}`, raw `[]byte` values | Held and experimental (ADR-015 D16): Weft under wazero and its routine copy until the one change of D11 |
| Rust | `truss` crate and CLI (`hosts/rust`) | `tokio-postgres` | End state: the Truss storage crate by git tag, pinned in `pins.json` (no such pin exists yet). Today: Weft's `weft-runtime` crate from the pinned checkout | `simple_query` for unparameterized statements; otherwise `query_raw` with text-format results | Rebuilt over the crate |

A process links one `umf-core`. No host ships a second build of the shared logic, its own Weft
build for Truss operations once its family has moved, or a Truss-specific native library.

### Operation protocol

Every public operation follows the same loop:

```
request ──compile──▶ program ──host executes──▶ results ──check──▶ outcome | program
```

1. **Compile.** The host passes a request envelope to the operation's compile
   function and receives a program, or a refusal.
2. **Execute.** The host runs the program's statements in order on the caller's
   connection, under the savepoint its obligations name, and collects each statement's
   result.
3. **Check.** The host passes the original program and the results to the operation's
   check function. It returns one of three things:
   - a terminal outcome (`ok`, `refused` or `error`);
   - a refusal;
   - a continuation program, for operations whose next statements depend on
     earlier rows. The host repeats from step 2 with it.

**When the savepoint ends.** With `operation_savepoint` each round runs in its own savepoint,
which the host releases after the round, or rolls back when a statement failed. With
`checked_savepoint` the host keeps one savepoint until the last check (below, "Obligations").

The Go host, while it is held on wazero, also keeps one savepoint until the last check for every
operation, because a call into Weft there stops with its context or at its memory limit. A host
on UMF's interfaces (the wheel, the WebAssembly package, cgo, the crate) cannot be stopped inside
a call (UMF SD-039 §3.7) and follows the obligations as written.

The host never edits, filters or reorders statements, parameters or rows. Each
operation has a bounded number of continuation rounds, carried in the program.
The host refuses with `execution_obligation` when that bound is exceeded.

#### Request envelope

```json
{"protocol": "truss-host/0.1", "operation": "installation.inspect", "input": { }}
```

`input` is operation-specific and defined by the operation's schema in the shared logic.
Values inside it use CONTRACT-010 exact transport (below, "Text carriers").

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
- `setup`, when present, is the statement of the obligation `transaction_setup`.
- `state`, when present, is opaque to the host. The host passes it back inside the program and
  never reads or changes it.
- `digest` covers the program so that the check can detect a changed program.

#### Results

```json
{"statements": [{"rows": [["true", "r", null]]}]}
```

or, for a failed statement:

```json
{"statements": [{"error": {"class": "native", "sqlstate": "23505", "constraint": "object_key_bucket_pkey"}}]}
```

- Every cell is a string or `null`. SQL NULL becomes `null`.
- The host never applies driver decoding to numbers, JSON or timestamps.
- Statements after the first error are not executed. The host rolls back to the
  savepoint of the round and reports the error to the check.
- A `native` error must carry the classifier input (below, "Native failures"): `sqlstate`, and
  `constraint` when the driver reports a constraint name. The host adds nothing else. No host
  sends `constraint` yet.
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

### Binding to the shared logic

One calling convention (ADR-015 D2): UMF's single dispatch, a named operation with JSON in and
JSON out, in every interface. There are no callbacks, no handles and no I/O.

- **Names (proposed to UMF).** UMF owns the dispatch and chooses its names. Truss asks for each
  fixed function to be one dispatch operation named `truss/<family>/<function>`, three segments
  where UMF's existing names have two (the plan's "Upstream requests to UMF"). Under that rule
  the family segment is the Truss operation name and the function is the fixed function's name:
  `truss/graph.replace/compile`, `truss/graph.replace/check`, `truss/graph.changes/checkRow`.
  The contract-version operation of ADR-015 D9 is UMF's to name; this contract calls it
  `truss/contractVersions` until UMF does.
- **Until a family moves**, a host calls the same functions through Weft: `compile_truss_X_json`
  and `check_truss_X_json`, with `X` the operation name with dots as underscores, and
  `check_truss_graph_changes_row_json` for the row function. Weft exposes them in `weft-python`,
  `weft-wasm`, the Weft C ABI (`weft_call` and `weft_free`) and its crates. Input and output bytes
  are identical on both paths (the plan's family L0 moves the code unchanged); the differential
  gate of each family's switch shows it.
- **Versions.** A host pins the release of the shared logic it was qualified against, refuses a
  binding that reports a different `truss-host` major version, and compares
  `truss/contractVersions` with the installation marker when it attaches (ADR-015 D9). On a
  mismatch it refuses writes with `LOGIC_CONTRACT_SKEW` and allows reads.

### Program contracts

Each operation is a short, fixed list of named pure functions (ADR-015 D2). The host calls them
in the order given and runs the returned statements between them. For every operation below
the list is:

1. `compile(request)` → a program, or an outcome. Called once.
2. `check(program, results)` → an outcome, or the next program. Called once per round. The next
   program's `round` is one more than the checked program's. `max_rounds` is a constant of the
   operation, fixed by `compile` and checked by `check`; it never depends on the request.
3. Only for an operation with `stream_rows`: `checkRow(program, state, row)` →
   `{"state": …, "items": […]}`, or an outcome. Called once per row, between the execution of
   the round's one statement and its `check`.

No host calls any other function of the operation, calls one out of this order, or keeps its
own record of earlier rounds: everything a later round needs is in the program's `state`.

The table states each operation's program contract as the current compile/check pairs produce it
(Weft `crates/weft-runtime/src/truss_graph/program.rs`, `advance`; `truss_host.rs` for
`installation.inspect`). Weft CONTRACT-020 §2.5 gives the basis of each `max_rounds`.

| Operation | Fixed functions | `max_rounds` | Protocols | Obligations |
|---|---|---|---|---|
| `installation.inspect` | compile, check | 1 | 0.1, 0.2, 0.3 | `text_results`, `operation_savepoint` |
| `object.read_by_key` | compile, check | 2 | 0.2, 0.3 | `text_results`, `operation_savepoint`; with 0.3 also `transaction_setup` in round 1 |
| `edge.read_by_key` | compile, check | 4 | 0.2, 0.3 | as `object.read_by_key` |
| `edges.neighborhood` | compile, check | 8 | 0.2, 0.3 | as `object.read_by_key` |
| `history.revisions` | compile, check | 8 | 0.2, 0.3 | as `object.read_by_key` |
| `feed.read_after` | compile, check | 12 | 0.2, 0.3 | as `object.read_by_key` |
| `graph.apply` (`group.apply`) | compile, check | 8192 | 0.2, 0.3 | as `object.read_by_key` |
| `graph.closure.inspect` | compile, check | 2 | 0.2, 0.3; `fixed_body` only with 0.3 | `text_results`, `operation_savepoint`. Never `transaction_setup` |
| `records.read` | compile, check | 2 | 0.3 | `text_results`, `transaction_setup` in round 1, `operation_savepoint` |
| `graph.replace` | compile, check | 1 | 0.3 | `text_results`, `transaction_setup`, `checked_savepoint` |
| `graph.apply_batch` | compile, check | 1 | 0.3 | `text_results`, `transaction_setup`, `checked_savepoint` |
| `graph.reset_positions` | compile, check | 1 | 0.3 | `text_results`, `transaction_setup`, `checked_savepoint` |
| `graph.changes` | compile, checkRow, check | 1 | 0.3 | `text_results`, `transaction_setup`, `checked_savepoint`, `stream_rows` |
| `installation.install` | compile, check | 2 | 0.3 | `text_results`, `transaction_setup` in round 1, `checked_savepoint`; commands |
| `catalog.accept` | compile, check | 1 | 0.3 | `text_results`, `transaction_setup`, `checked_savepoint`; commands |
| `module_access.grant` | compile, check | 2 | 0.3 | `text_results`, `transaction_setup` in round 1, `checked_savepoint`; commands |

Every statement of these programs returns exactly one row of one text cell, except a command (no
rows) and the one statement of `graph.changes` (any number of rows, each streamed).
`installation.inspect` returns one row of seven cells.

Weft's query compilers that return SQL and no program (`compile_truss_runtime_json`,
`compile_truss_runtime_page_json`, `compile_truss_postgresql_json`) are single pure functions with
no host obligations; they move with family L0.

**When a family is recast.** The designs of families L2 (reads) and L5 (writes) replace a pair with named functions,
for example `plan` then `interpret`, each returning set-based statements for the whole batch
(ADR-015 D2, D18). The design that recasts a family updates its rows here, in the same pull
request: the function names in order, what each takes and returns, the statements' row shape and
the obligations. Each recast operation keeps a fixed number of calls, known before the first
call, and uses only the obligations of the next section. A new obligation needs a minor version
of this contract.

### Obligations

A host enforces every obligation a program lists, and refuses with `execution_obligation`,
before running anything, a program that lists one it does not know.

| Obligation | The host must |
|---|---|
| `text_results` | Run every statement with text results: every cell a string or `null`, no driver decoding, and the observed column count equal to `columns`. A different count is an `execution_obligation`. Every program lists it |
| `operation_savepoint` | Open a savepoint before each round's first statement and release it after the round. When a statement fails, roll back to it, release it and pass the error to `check`. The round's writes then stay in the caller's transaction |
| `checked_savepoint` | In place of `operation_savepoint`; a program never lists both. Open one savepoint after `setup` and before round 1, and keep it through every round and check. When the final `check` returns `ok`, release it and only then report `ok`. On any other end (any `refused`, including one that was a native error, any `error`, and a stop or failure of the caller) roll back to it and release it. A native error inside a round is rolled back to a savepoint of that round, so that a continuation program can still run |
| `transaction_setup` | Run the program's `setup` statement once, before round 1, inside a savepoint of its own and under the same custody as the operation. Release that savepoint before the first round's. `setup` is not one of the `statements` and its row is ignored. If it fails, roll back to that savepoint, release it, run nothing else and report the error by "Error semantics" |
| `stream_rows` | Run the round's one statement once and read its rows as they arrive, holding only the current one. Pass each row, in order, to `checkRow` with the `state` it last returned, starting from `null`; hand its `items` to the caller as provisional. If `checkRow` returns an outcome, that is the first cause: hand on nothing more, cancel or close the query and drain it. After the driver confirms the statement ended and no `checkRow` failed, call `check` with `{"statements": [{"stream": <last state>}]}`. Only its `ok`, followed by the release of the savepoint, makes the items valid |

**Cleanup.** With `checked_savepoint`, the first cause is what the host reports: the `refused` or
`error` outcome, a failed release after `ok`, or the caller's own error. If the host cannot
confirm that both the rollback and the release succeeded, it keeps that cause and adds the signal
`transaction_unusable` (`"transaction_unusable": true` in an outcome, or joined to the caller's
error in the platform's form). The caller must then roll back its transaction.

The detailed rules of these obligations are Weft CONTRACT-020 §2.3, §2.9 and §14 until the
storage contracts move into UMF's workspace with the code (ADR-015 D3); this table is the host's
side of them, and where the two differ this contract is wrong and is corrected.

### Driver adapter

Each host implements this adapter over its native driver:

| Capability | Requirement |
|---|---|
| Parameterized execution | Positional text parameters; no persistent prepared statements required (FR-43) |
| Commands with several statements | Only for the installing steps: the simple query protocol, on the same connection, with the text unchanged and every result read to the end |
| Text results | Every column returned as text or NULL; the observed column count is reported |
| Savepoints | Create, release and roll back to a named operation savepoint inside the caller's transaction |
| Error reports | `native` with SQLSTATE and constraint name; `transport_lost`, `cancelled`, `deadline` |
| Deadline | A per-operation deadline that cancels the running statement |

The adapter never begins, commits, rolls back or retries the caller's
transaction. When the outcome of a transport loss or cancellation is unknown,
the host reports `transport_lost`; it never reports success.

The shared logic's SQL casts every result column to `text`. That gives every driver
the same values even where a driver cannot disable its own decoding.

### Native failures

The host classifies no native failure itself (ADR-015 D2; UMF ADR-010 decision 4).

- **Classifier input (obligation).** For a failed statement the host must report the SQLSTATE (five characters)
  and the constraint name, exactly as the driver gives them: psycopg's `diag.constraint_name`,
  `pg`'s `constraint`, pgx's `PgError.ConstraintName`, tokio-postgres's `DbError::constraint()`.
  A missing constraint name is omitted, not sent as an empty string. The host sends no message
  text, detail, hint or row data.
- **Where it goes.** The result entry carries it to `check`. Once UMF's classifier operation
  exists (UMF ADR-010 decision 4), the recast functions pass it, with the operation's refusal table, to that
  one classifier, which returns `{name, code, message, retryable}` with `name` one of
  `CONFLICT`, `DENIED`, `PRECONDITION_FAILED`, `RETRY` or `NATIVE_FAILURE`.
- **What the host does with the answer.** It maps the named outcome to its platform's error
  type, and may retry only when `retryable` is true and the caller's custody allows it
  (CONTRACT-007). It never reads a SQLSTATE to decide anything.
- **Today's pairs** map the SQLSTATE at the site that consumed it (Weft CONTRACT-020 §2.7): `P1403`
  is `refused` / `authorization_denied`, `55P03` is `refused` / `busy` where §5 or §14 says so, and
  every other SQLSTATE is `error` / `native`. Weft's checks ignore extra members of an error
  entry, so a host can send `constraint` now. No host does yet. Each host adds it with a test that
  shows the name for a unique violation, before its first recast family switches.
- **Upstream request: `P1403`.** Truss's installed routines raise `P1403` for an authorization
  refusal. In UMF's classifier table the SQLSTATE fixes the name, and the refusal table supplies a
  code and message only for `CONFLICT` and `PRECONDITION_FAILED`, so `P1403` would come out as
  `NATIVE_FAILURE`. Truss asks UMF for a classifier row, or a per-operation SQLSTATE override,
  that maps `P1403` to `DENIED` with the code `authorization_denied` (the plan's "Upstream
  requests to UMF"). `42501` stays apart from it: PostgreSQL's own `insufficient_privilege` means
  a misconfigured grant, and is `error` / `native` today. Until UMF answers, the recast families
  keep today's mapping.

### Text carriers

No stored integer, decimal or timestamp crosses the interface as a JSON number, in either
direction (ADR-001, ADR-006, CONTRACT-010). The JSON face of every interface is binary64.

- **Statement parameters** are text (`{"family": "text", "value": …}`).
- **Result cells** are text or `null`.
- **Requests and outcomes** carry integers, decimals, timestamps and dates as tagged CONTRACT-010
  strings inside values, and every count, index, position, id, revision and version as a JSON
  string: `detail.index` is `"2"`, `ReplaceResult` counts are strings on the wire (`created`,
  `changed`, `deleted`, `unchanged`), and `graph.changes`'s `parts` and `items` totals are strings.
  The only JSON numbers on the wire are the program members `round`, `max_rounds` and `columns`,
  which are bounded small constants and never stored values.
- **Known deviation.** `graph.apply_batch` refusal diagnostics carry each entry's `index` as a JSON
  number today (CONTRACT-016), and the Python and Go hosts parse it as a number. Changing its type
  changes what callers see, so it is not a minor-version change: the string form comes only with
  the next major version of `truss-host`, which a host asks for in its request. Programs at `0.x`
  keep the number. The value comes from the installed routine's output, so family L5 either
  changes the routine or has the core re-encode it, with a pure fixture for each form.
- **Hosts** keep these as text, or as an exact platform type (Python `int` and `Decimal`, Go
  `string`, `bigint` or a decimal type in TypeScript, Rust integer and decimal types). Never a JS
  `number`, a Go `float64` or a `Date` (AGENTS.md, ADR-001).

A pure fixture for each operation that returns a count or a stored number shows the string carrier
(for the graph writes, the stage 2 fixtures and family L5).

### Structural limits

The shared logic bounds the input and output of every call with its own structural limits. A host
on a native interface sets no memory limit on the logic, and the Go host drops
`CatalogOptions.WeftMemory` and its instance pool with wazero (ADR-015 D11). These limits do not
bound memory by themselves: a 16 MiB `Replace` can need 422 MiB under wazero (Go module, below).
Peak memory per call is measured through UMF's Go package (the plan's one Go change) and recorded
here. No memory bound is promised until then.

| Limit | Value today |
|---|---|
| Request bytes | Per operation (`max_request_bytes`): 1 MiB for the reads, `records.read`, `graph.changes` and `graph.reset_positions`; 8 MiB for `graph.apply`, `graph.closure.inspect`, installing and granting; 24 MiB for `catalog.accept`; 37,115,224 bytes for `graph.replace`; and the `graph.apply_batch` budget of CONTRACT-016 |
| Program bytes | 64 MiB |
| Results bytes | 48 MiB per `check`; 96 KiB for `graph.apply_batch` (`MAX_RESULTS_BYTES` in its module; CONTRACT-016) |
| Statements per round | 256 |
| JSON depth | 128 for requests and results, 130 for programs |
| Rounds | `max_rounds`, per operation (table above) |
| Transport | UMF's tagged transport limits on byte length, value count and depth, in every interface |

- Over a limit, the logic returns an outcome, never a partial result. A request over its bound is
  `refused` (`too_large` for `graph.replace` and `graph.apply_batch`, `invalid_request` otherwise).
  A program the logic would emit over its bound is `refused` / `invalid`. A program or results
  handed to `check` over its bound is `error` / `execution_obligation`.
- A call into the logic cannot be cancelled once started (UMF SD-039 §3.7). Cancellation and
  deadlines apply to statements, and the host decides whether to start the next call.
- Stack overflow and allocation failure abort the process in every native interface. The depth
  limits bound recursion.
- These values belong to the logic and may change with its contract version. A host neither
  repeats nor checks them.

### `truss-host/0.3`

**Status:** implemented by the Python and Go hosts. The version belongs to each request, and a
program echoes it. The table above lists which operation accepts which version. A host that sends
0.1 and 0.2 stays as it is: it gets the same programs, and it is refused only the copy store
operations, the installing ones and the fixed body check of `graph.closure.inspect`.

Before a host sends 0.3 with any operation it implements every obligation of the table, and
commands if it offers the installing steps. It also refuses a binding that reports an older
protocol. In these programs `setup` takes the place of a `truss.runtime_digest` that the host sets
on its connection. For custody, CONTRACT-007 still wins: a host whose own savepoint encloses the
operation runs the checks before it ends it.

### Operation set

| Operation | Truss API | Status |
|---|---|---|
| `installation.inspect` | `inspect_installation` | Slice 1: all four hosts |
| `object.read` | `read_object` | Next; engine read exists, Truss envelope to be added |
| `catalog.view` | `view_catalog` | Planned; Python logic moves to the shared logic (L2) |
| `catalog.accept` | `accept_catalog` | Experimental in the Go bootstrap with a prepared bundle |
| `group.apply` | `apply_group` | Planned; mutation, gated by the routine closure check. CONTRACT-016 adds key-addressed put and delete |
| `import.apply` | `import_objects` | Planned; mutation, gated as above |
| `feed.read`, `feed.ack` | `read_feed`, `ack_feed` | Planned |
| `history.read` | `read_history` | Planned |
| `object.read_by_key`, `edge.read_by_key` | `read_object_by_key`, `read_edge_by_key` | Proposed (CONTRACT-016) |
| `edges.neighborhood` | `list_incident_edges` | Proposed (CONTRACT-016) |
| `history.revisions` | `entity_revisions` | Proposed (CONTRACT-016) |
| `feed.read_after` | `read_feed_after` | Proposed (CONTRACT-016) |
| `graph.replace`, `graph.changes`, `graph.reset_positions` | `replace`, `changes`, `reset_positions` | Experimental in Go on copy stores (ADR-013) |
| `graph.apply_batch` | `apply_batch` | Installed database entry for copy stores. Host execution requires the compile/check pair (CONTRACT-016) |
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

**Status:** experimental (ADR-013), and held (ADR-015 D16). Go implements the API below, `InspectInstallation` and `RunOperation`.
This section describes the held host on Weft under wazero. The one change of ADR-015 D11 moves it
to UMF's Go package; that change removes `CatalogOptions`, the catalog bundle and package
`local`'s Weft cache, and updates this section.

Package `truss` (`github.com/DocumentDrivenDX/truss/hosts/go`) works on the caller's `pgx`
transaction and never begins or settles it. The transaction must be `READ COMMITTED`, and the
session's time zone `UTC`.

```go
// OpenCatalog reads a prepared bundle, a file the consumer commits. ErrCatalogOutdated means
// it was prepared for another Truss release. It needs no database.
func OpenCatalog(bundle []byte, o CatalogOptions) (*Catalog, error)

// WeftMemory is the most memory, in bytes, that one WebAssembly instance of Weft may use for
// this catalog, also in package local. 0 selects 512 MiB. Other limits must be 64 MiB to 4 GiB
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
// uses the database: Truss cannot detect these. Package local keeps the epoch across a proved
// clean restart of the same store and resets otherwise; after an in-place restore, snapshot
// rollback or offline pg_resetwal, delete <Dir>/<key>.<n>/serving.json while stopped to force a reset.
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
installer, where no other role has been given rights. The private PostgreSQL of package `local` is
such a database. Anything else is refused before anything is written, and the error points to the
installer of the Python package. The internal Go bootstrap installs the release, creates the
private logins, accepts the catalog and grants access in one caller-owned transaction. It runs
the deferred catalog completion check as the registrar before restoring the administrator.
Installation preserves the session time zone and works with a non-UTC server default.
A copy store that Python installed can be used from Go.

**Weft's memory (held host only).** On UMF's Go package the core's structural limits bound each
call and the host sets no memory limit ("Structural limits"). Until then: each call has exclusive use of an instance. The host limits its linear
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

Package `local` (`.../hosts/go/local`) is optional. It runs a private PostgreSQL as a child
process and owns the installation and the catalog. It is for graphs that can be rebuilt:

```go
type Options struct {
	Dir     string // one per workspace, outside any repository; keep it when the scopes change
	Catalog *truss.Catalog
	Cache   string // unpacked server and compiled Weft; empty uses the user's cache directory
}

// Open starts or joins a private UTC server and honors ctx while waiting. A changed release,
// catalog or PostgreSQL build gets a new store. An unusable store is rebuilt beside it.
func Open(ctx context.Context, o Options) (*Store, error)

func (s *Store) Graph() *truss.Graph
func (s *Store) Read(ctx context.Context, f func(pgx.Tx) error) error  // read-only transaction
func (s *Store) Write(ctx context.Context, f func(pgx.Tx) error) error // commits when f returns nil
func (s *Store) Close() error                                          // the last user stops the server

// Stop stops idle servers it can prove belong to dir and reports any it could not stop.
func Stop(ctx context.Context, dir string) error

type RefusedError struct{ Reason, Path string } // "root", "platform", "storage", "owner", "unclear_state", "in_use"

var ErrLifecycleTimeout error // an internal lifecycle wait expired
```

#### Files and locks

The store key is SHA-256 of the concatenated raw Truss release, bundle and embedded pgserver
archive digests, in that order. Path digests and 128-bit random nonces use lowercase hex.
Store numbers are positive decimal integers without leading zeros. Under the start lock,
allocate one above the largest number in the final or temporary store names across `Dir`.

| Path | Purpose |
|---|---|
| `<Cache>/postgres/<archive-digest>/` or `<Cache>/postgres/<archive-digest>-<nonce>/` | Verified server tree. `unpacked.json` records its archive digest, PostgreSQL version and file inventory |
| `<Cache>/postgres/.unpack-<archive-digest>-<nonce>.tmp/` | Unpack here under `<Cache>/postgres/<archive-digest>.lock`. If no published tree verifies, publish to a fresh name and leave existing trees at their original paths for earlier launches |
| `<Cache>/weft/` | Wazero compilation cache. An empty `Cache` uses the OS user cache directory's `truss` subdirectory |
| `<Dir>/start.lock` | Exclusive lock for lifecycle operations across all generations |
| `<Dir>/<key>.<n>/` | Published generation. `store.json` records its canonical path, key and number, the three digests, lock inodes, cluster system identifier, installation and accepted catalog identities |
| `<Dir>/.store-<key>.<n>-<nonce>.tmp/` | Build a generation here. The store layout inside is the same |
| `use.lock`, `server.lock` | Inside each store. Clients hold `use.lock` shared. `initdb` and postmasters inherit the exclusive `server.lock`, held until the last inheriting process exits |
| `launch.json`, `serving.json` | Inside each store. The launch record gives its nonce, boot identity, canonical store path, data directory identity and verified program path and file identity. The socket and data directory paths are derived from the nonce and store path. The serving record gives the launch nonce, process birth identity and committed graph epoch |
| `data/`, `runs/<launch-id>/server.log` | Inside each store. The PostgreSQL data and per-launch output |
| `/tmp/truss-<nonce>/.s.PGSQL.5432` | Each launch gets a fresh private, caller-owned `0700` socket directory |

Use `flock` on stable files. Take the start lock first, then any use or server lock, and take
the archive lock for cache work. Wait with nonblocking attempts that honor `ctx` where
supplied. Keep the archive lock through verification and startup when launching a
server. Only the current lifecycle operator may launch or delete under the start lock.
Hold an exclusive `server.lock` throughout any initialization, stale PID file removal or
spawn. Pass the locked file description across exec to `initdb` and PostgreSQL. The parent
closes its copy without unlocking it. The parent also calls `Wait` to reap each direct child.
Before publishing a temporary store, shut down its bootstrap server and acquire its
`server.lock` again. Initdb runs without a listening socket. Initialize with `--no-sync`
and run `initdb --sync-only` under that lock after bootstrap shutdown and before publishing.

Require caller-owned private store and cache paths on local filesystems. On Linux
classify mounts by `statfs` and allow ext4, XFS, Btrfs, ZFS, F2FS, tmpfs and overlayfs.
On macOS require `MNT_LOCAL` and allow APFS and HFS+. Refuse network filesystems and
any filesystem outside these lists or without working locks, execution where needed,
atomic rename and sync. All users of a data directory must see the same kernel lock
on the same inode. Sharing a store directory between a container and its host is unsupported.

Create both store lock files before initializing any data. Verify their identities
before use. Compare the recorded lock inodes across boots. Use device and inode
together for live file comparisons within one boot. A missing or replaced lock makes an
existing store unusable. Build the server tree and fully installed store under their
temporary names. Sync contents, rename on the same filesystem and sync the parent. Publish versioned JSON records the
same way, using sibling `.<filename>-<nonce>.tmp` files. Keep lock inodes in place
through the rename. Write the launch record before spawning, and the serving record after
the epoch commit. Remove a bootstrap launch record after its server has ended and before
publishing the store.

#### Server settings and proof

Run PostgreSQL in its own session (`setsid`), with stdin from `/dev/null` and output to
its launch log. Initialize UTF-8 with locale `C`. Set `listen_addresses = ''` and use only
the recorded Unix socket. Require `TimeZone = 'UTC'`, `full_page_writes = on` and
`synchronous_commit = on`. The unpublished bootstrap server uses `fsync = off`. A
published store always uses `fsync = on`. Pin UTC and synchronous commit on client connections and
ignore ambient PostgreSQL settings such as `PGTZ`. Use database `truss_local`, bootstrap
administrator `truss_local_admin` and non-superuser graph login `truss_local_graph`.
A third login, `truss_local_registrar`, has the installation's registrar role and is not a
superuser. It runs `ResetPositions`, which Truss refuses to the other two, and is never given
to the caller. Use socket peer authentication with an explicit map from the caller's OS
account to those roles. Give the graph role its access through Weft. Use the fixed administrator
and the database implied by the launch phase for lifecycle checks, including against a different release.
The temporary bootstrap launch uses the maintenance database `postgres` for lifecycle checks
while the installer creates and works in `truss_local`.

A held `server.lock` protects the data directory without proving who holds it. Before
joining or signalling a server, verify all of the following against the current launch.

- The private socket belongs to the postmaster in `data/postmaster.pid`. On Linux use
  `SO_PEERCRED`. On macOS use `LOCAL_PEERPID`, which may identify a backend whose
  parent must be the postmaster.
- Verify caller UID and PID. On Linux use the boot ID and `/proc/<pid>/stat` start ticks
  as birth identity. On macOS use the boot session ID and `P_starttime` from
  `SysctlKinfoProc`. Compare the serving record's birth identity when present.
  A missing process, different birth identity or zombie cannot prove a live match.
- On Linux compare the file identity of `/proc/<pid>/exe` to the identity recorded
  at launch. On macOS get the executable path via `proc_info` and verify the path
  and file identity. Use this recorded identity when proving a live launch. Verify
  an unpack before starting a new server from it. A replacement unpack has a fresh
  path so that earlier live launches keep their original executable and libraries.
  If its unpacked files are deleted while a server is live, graph writes fail until
  all handles close and a subsequent Open starts a server from a verified unpack.
  If the missing executable prevents process proof, Close cannot stop that server.
- Check the canonical data path against PostgreSQL and the launch record. Compare
  filesystem identity for the live launch on the same boot, and verify the installed
  identities from `store.json` for a published store. A launch naming a different
  data directory is foreign. Check effective PostgreSQL settings before joining.
  A wrong answer fails proof. Return a query error unchanged.

Signal through a verified pidfd on Linux. On macOS recheck birth identity immediately
before `kill`. Once the server lock can be acquired, a managed server has ended. Remove
its stale `postmaster.pid` before a new start only when the launch belongs to this
directory and there is no conflicting live evidence. PID reuse alone is no conflict
when the previous boot or process birth identity is known. Leave an ambiguous PID
file in place and rebuild beside the store. Shutdown waits for the server lock to
become available.

#### Lifecycle and retention

**Open.** Validate the catalog and prerequisites and take the start lock. Select the
highest published number for the key whose store record names its actual path under
the canonical `Dir`. Join a proved live server or restart the data under the server
lock. Allow startup or shutdown to settle for up to 60 seconds, subject to `ctx`.
A startup timeout leaves an existing generation in place. Internal lifecycle waits
return `ErrLifecycleTimeout` when they expire, while caller deadlines retain their context errors.
Contradictory identity evidence, or a previously serving launch still unreachable
after the wait, is a proof failure.
If no eligible store exists or the selected one is unusable, build beside it at a
new number. If the selected store's server lock is held but its server cannot be
proved, build beside it only if no other store of this key has a held server lock.
Start that search only when the selected generation's server lock is held. Check
the actual locks of other stores of that key, including foreign and temporary
ones, without relying on their recorded identities. Return `unclear_state` if
another server lock is held or its state cannot be established.

If a postmaster spawned by this Open for the selected generation exits during startup
and its server lock becomes available, retry once. If it exits again and releases the
lock, build a replacement generation. If the replacement cannot start, clean it up and
return the first startup error with its log path. This decision uses process exit and lock
state. A launch record can mark an exited startup as broken for later retention.
If a transient fault outlasts both starts and clears in time for the replacement,
Open returns the new generation with an empty graph. The old store stays on disk
under its original number until retention removes it.

Initialize and start a fresh temporary store, then use Weft to install, accept the
catalog and grant access. Verify installation and catalog identities, stop the
bootstrap server, sync the finished data directory, write `store.json` and publish the store.
Start its final postmaster.
If that final launch fails before it can serve, stop the server with the proof and
deadline rules below.
Delete the new store under its locks using the retention procedure once both locks
are available. Return the original start error without trying another number.

For the same proved live launch, keep the epoch only when its serving record agrees
with the database. When starting a stopped generation under the start lock and exclusive
server lock, keep the previous epoch only when a clean restart of the same store is proved
(owner decision: "Yes, keep it after a clean restart"): before clearing the previous launch
and spawning PostgreSQL, `store.json` matches the current pgserver archive digest, `launch.json`
and `serving.json` are valid for the previous launch (not failed, program matches the same
pgserver archive digest), `data/` has the recorded identity (device and inode within a boot;
inode across boots), none of `postmaster.pid`, `recovery.signal`, `standby.signal`,
`backup_label` or `tablespace_map` exist, and `data/global/pg_control` passes CRC-32C and
reports PostgreSQL 18 `DB_SHUTDOWNED` on timeline 1 with matching `system_identifier`,
`full_page_writes = on`, zero recovery/backup points, `pg_control` update time at or after its
shutdown checkpoint time, and shutdown checkpoint time no earlier than `serving.json`'s
modification time (whole seconds); after startup, confirm the live server is not in recovery,
stays on timeline 1, agrees internally with that control file's `nextXid` (`pg_snapshot_xmin` at
or above `nextXid`, and `last_replace_xid` strictly below it when set), and still holds the epoch
from the previous `serving.json`. Otherwise — including first start, crash or unfinished recovery,
a directory copied to a new path or `data/` replaced with a new inode, a data-only restore whose
shutdown checkpoint predates `serving.json`, mismatched identity, missing or unreadable
`serving.json` or `pg_control`, a different pgserver build, a live launch found without
`serving.json`, timeline 2 or later after archive recovery (which then resets on every later
restart of that generation), or any doubt — commit a new random epoch through `ResetPositions`, as
the registrar login, under the start lock before writing `serving.json`. Leave `source_epoch`
alone. A conflicting record makes the generation unusable under the rebuild rules above.

These checks cannot detect an in-place restore that preserves `data/`'s inode (for example
`rsync -a --delete` or `cp -a` of a generation, or a same-second data-only restore), in-place
overwrites inside `data/`, a volume or VM snapshot rollback (APFS, ZFS, LVM, Time Machine, VM
rollback, or block-level volume clone), or an offline `pg_resetwal` (or other offline rewrite of
`pg_control` to `DB_SHUTDOWNED` on timeline 1); on macOS without `fsync_writethrough`, power loss
on a drive with a volatile write cache during the shutdown checkpoint is also unprovable. Those
actions keep the previous epoch and can cause readers to miss changes silently unless the operator
forces a new position: while the store is stopped (after `Close` or `Stop`) and before the next
`Open`, delete `<Dir>/<key>.<n>/serving.json` in each generation directory so the next `Open`
commits a fresh epoch through `ResetPositions` without rebuilding the store. Clean-restart
position retention is natively tested on macOS arm64 and cross-compiled on Linux amd64/arm64
(Linux native execution remains experimental until tested on Linux).
Take the shared use lock before releasing the start lock and returning the handle.
A stopped server can be restarted while older handles hold shared use locks. Old
handles retain their old socket and may fail. Reopen for the new launch. Each handle
has its own pool of at most four connections bound to that launch. When all four
are occupied, further Read and Write calls wait for a connection or for their
context to end. With PostgreSQL's standard 100 connection slots, 20 handles on one
server can be busy at once, in one process or spread across up to 20 processes
with one handle each. This leaves slots for lifecycle operations. A rebuilt store uses
`key_reuse = allow` and `Changes` returns `ErrNotReady` until its first committed
`Replace`. After a failed or cancelled attempt that spawned a server, try a proved
shutdown of that server using a separate bounded cleanup deadline. If it cannot
be stopped, leave its state for recovery. Report cancellation as a context error.

**Close.** Close the handle to new work and drain its pool. Under the start lock, release the handle's
shared use lock and try the exclusive use lock without waiting. If available, prove the
current server, request fast shutdown and wait for the server lock. Return success if
other users still hold the use lock or the server has already ended. Reclosing is harmless.

**Stop.** Under the start lock, visit all exact store names in `Dir`, including temporary
stores. For each, try the exclusive use lock, prove any live server, request fast shutdown
and wait for the server lock. Skip a busy or unproved store, continue with the others
and return the failures together so `errors.As` can find the typed reasons. A missing
directory or an already ended server needs no work. Stop removes eligible empty drafts
as described below and omits them from its failures. Stop starts no server and resets
no epoch. After cancellation a signal already sent may still take effect.

If the only client is killed with `SIGKILL`, PostgreSQL keeps running. A later `Open`
and `Close` for the same `Dir` stops it, as does `Stop`. Consumers should call
`local.Stop` from their own stop or cleanup command.

**Retention.** On `Open` under the start lock, remove eligible unfinished directories.
After successfully preparing the selected generation, keep the two newest complete
generations across `Dir`, excluding foreign, known broken and abandoned stores.
Keep the newest generation marked as having failed to start separately, and delete
older marked generations when eligible under the same rules. After preparing the
selected generation, Open makes one best-effort proof attempt per idle server with
another store key, bounded by the caller's context. It signals only a proved
server and proceeds without waiting for readiness or shutdown.
Delete a published store only if
its name and canonical store record verify, it is caller-owned, and both its use and
server locks can be held exclusively. Before deletion, rename it to a fresh unfinished
store name and sync `Dir`. Delete `data/` first and both lock files last, holding the
locks throughout and syncing the store directory before unlinking the locks.
To resume unfinished cleanup, check the exact temporary name,
ownership and both locks. A former published store's record may still name the
final path implied by its temporary name. A record naming a different `Dir` is foreign.
Stop an abandoned bootstrap server only after obtaining its exclusive use lock and
proving its identity. Remove caller-owned, exactly named temporary unpack directories
under their archive lock. Retain damaged published archive trees when publishing a
replacement. A live server in another Dir can still depend on the old tree when the
cache is shared, even if every server lock in the current Dir is free. Launch or
load server files only from final names.
Never follow symlinks or recreate a missing lock for deletion. Under the start lock, an
exactly named, caller-owned draft is removable if it is empty or contains only lock files
that can all be held exclusively. This exception permits missing locks in those drafts.
Skip busy, foreign or unverifiable entries, as well as the store abandoned by this
`Open`. These exceptions can leave more than two directories. A failed build can clean
its own temporary directory under the same locks. Remove a recorded socket directory
only if it is empty, caller-owned and its server lock is held exclusively by the cleaner.

| Kill after | Next `Open` |
|---|---|
| Taking the start lock, or unpacking before publication | Reacquires the lock and cleans eligible temporary files |
| Starting `initdb` or the temporary postmaster, including during install, accept or grants | Skips temporary data. A held server lock protects it from cleanup. An idle, proved bootstrap server may be stopped before cleanup |
| Publishing the store, before starting its final postmaster | Reuses the completed installation and starts the final server |
| Recording launch intent or spawning, before the epoch commit | Uses the server lock to distinguish an ended launch from one still starting or running. Starts or adopts as proved, then commits a new epoch |
| Committing the epoch before writing the serving record | On the proved live server commits another new epoch before serving |
| Publishing the serving record, taking the use lock or returning a handle | Joins the same live launch with its recorded epoch. A killed client holds no use lock |
| Draining or taking the exclusive use lock, before signalling | Joins the proved live server with its existing epoch |
| Signalling shutdown, before the server lock becomes free | Waits if the socket is unready. After a clean exit keeps the epoch when proved, otherwise starts with a fresh epoch. A join before shutdown takes effect can lose its connection and must reopen |
| Server exit, including midway through a multi-store `Stop` | Restarts an ended selected generation (keeping the epoch only if clean shutdown is proved, otherwise committing a fresh epoch) or joins a still-serving one |
| Renaming a store for deletion or deleting its contents | Skips it during selection and resumes eligible unfinished cleanup. Once either lock file has been removed, the data are already gone and an empty draft is eligible for cleanup |

`*RefusedError` reasons are `root` (effective UID zero), `platform` (no supported
build and process proof), `storage` (safe local storage is unavailable), `owner`
(wrong owner or unsafe permissions, including for `Open` on `Dir` or `Cache`),
and `unclear_state` (missing or contradictory proof). `Open` uses `unclear_state`
for the held-lock case above. `Stop` can also
return `in_use` for a shared user. `Path` identifies the affected path. A refused
directory or process is left alone. Context and operational errors retain their
ordinary types.

Truss stores and reports only the nodes and links it is given, not the documents behind them.

Example:

```go
//go:embed docs.catalog
var bundle []byte

func open(ctx context.Context, workspaceDir string) (*local.Store, error) {
	catalog, err := truss.OpenCatalog(bundle, truss.CatalogOptions{})
	if err != nil {
		return nil, err
	}
	return local.Open(ctx, local.Options{Dir: workspaceDir, Catalog: catalog})
}

// refresh stores a complete scan; removed names the projects the user took out.
func refresh(ctx context.Context, store *local.Store, projects []truss.Scope, removed []string) error {
	return store.Write(ctx, func(tx pgx.Tx) error {
		_, err := store.Graph().Replace(ctx, tx, projects, truss.ReplaceOptions{Remove: removed})
		return err
	})
}

// sync streams to the page. The page commits rows and position together, only after finish.
func sync(ctx context.Context, store *local.Store, held string, send func(truss.Change) error, finish func(position string) error) error {
	return store.Read(ctx, func(tx pgx.Tx) error {
		position, err := store.Graph().Changes(ctx, tx, held, send)
		if err != nil {
			return err // the page discards what it received; *truss.StartOverError: ask with ""
		}
		return finish(position)
	})
}
```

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
host and its version, the driver version, the release of the shared logic and its contract
versions (ADR-015 D9), the PostgreSQL version and the platform (ADR-015 D6).

#### Parity scope

**Target, not yet checked.** No `fixtures/truss-db/` exists and no harness run is in CI. Until both
are, CONTRACT-015-AC3 (`scripts/check-host-parity.py`, `installation.inspect` only) is the parity
claim. The plan's stage 2 database-fixture plumbing, and the `--actions` provider that drives
every host CLI, make this scope checked; no pull request for either exists yet.

Parity is to cover every operation of the program-contract table, not only `installation.inspect`
(ADR-015 D6, V2).

- **Database cases** live in `fixtures/truss-db/`, in UMF's fixture format. Each holds a setup,
  one host action (`{"name": "truss", "operation": …, "input": …}`), the expected outcome, the
  expected canonical dump and the clause of this or another contract it covers.
- **Every host runs every case** through its public interface with UMF's database harness at the
  pinned revision and UMF's one comparison function, on every PostgreSQL version it claims
  (ADR-012). Python supplies its actions in process. Rust, TypeScript and Go supply them through
  their host CLIs, with one `--actions` provider for all three.
- **A case passes** when the outcome compares equal and the canonical dump compares equal.
  Comparing CLI output with CLI output, as CONTRACT-015-AC3 does today, is the inspect-only
  subset and is retired when the harness runs the four CLIs.
- **Pure cases** (no database) live with the storage crate in UMF and pass in UMF's CI through
  every interface (ADR-015 D6). They are not repeated here.
- A host claims an operation only when it passes every database case of that operation. A host
  that passes none is listed as not supporting it, not as failing.

#### Thinness scope

**Target, not yet checked.** `scripts/check-host-thinness.py` checks SQL text and the graph
surface's rules today; it checks none of the validation, classification or call-order clauses
below. CONTRACT-015-AC7 as written is the current claim. The pull request that extends the script
to these clauses moves them into AC7; none exists yet.

The thinness check is to cover every host source
(ADR-015 V3): `hosts/rust/src`, `hosts/go` except tests, `hosts/typescript/src` and `bin`, and
each Python module that runs an operation (`host_operations.py`, `host_cli.py`, `installation.py`,
`graph.py`, `graph_closure.py`, and every module a family's switch moves onto the shared logic).
It is to fail on any of:

- SQL text, other than the platform-process proofs of package `local` that it lists exactly;
- planning, validation, decoding or encoding of stored values, or paging and merging of rows;
- reading a SQLSTATE or constraint name for anything but passing it on;
- calling an operation's functions out of the order of its program contract, or calling a
  function that is not in it;
- reaching Weft or an installed routine directly for an operation whose family has moved.

A family's Python modules enter the check in the pull request that switches that family
(ADR-015 D17). Exemptions name a file and a reason, and each names the change that removes
it. The held Go host's `apply_batch.go` and `replace.go` validation and its bulk path are exempt
until the one change of ADR-015 D11 and its follow-up remove them.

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
  (`scripts/check-host-thinness.py`). The thinness scope above is the target it grows into.

The commands are in `hosts/README.md`; CI is `.github/workflows/hosts.yml`.

## Precedence and Compatibility

- CONTRACT-007 and ADR-008 govern custody. Where this contract and CONTRACT-007
  differ on custody, CONTRACT-007 wins.
- CONTRACT-010 governs value transport inside `input` and `value`.
- The protocol string is `truss-host/<major>.<minor>`. A host refuses a binding
  with a different major version. Minor versions add operations, optional fields or obligations
  only.
- Each operation's own request and result schemas are versioned with the shared logic, in Weft
  until its family moves and in UMF's Truss storage crate after. This contract fixes the
  envelope, the program contracts, the obligations and the classifier input.

## Error Semantics

| Situation | Outcome |
|---|---|
| Compile refuses the request | `refused` with the logic's code; nothing is executed |
| Request, program or results over a structural limit | As "Structural limits": `refused` for a request or an emitted program, `error` / `execution_obligation` for what the host hands to `check` |
| Unknown obligation in a program | `error` / `execution_obligation`, before any statement runs |
| Observed column count differs from `columns` | `error` / `execution_obligation` |
| Native error | The check decides, from the SQLSTATE and constraint name ("Native failures"). Today: `P1403` is `refused` / `authorization_denied`, `55P03` is `refused` / `busy` at the sites that say so, any other is `error` / `native` with the SQLSTATE |
| Transport lost or outcome unknown | `error` / `transport_lost`; never `ok` |
| Cancellation or deadline | `error` / `cancelled` or `deadline` |
| Check detects a malformed result or a changed program digest | `error` / `execution_obligation` |
| Continuation rounds exceed `max_rounds` | `error` / `execution_obligation` |

After any `error`, the host has rolled back to the operation savepoint when the
connection is still usable, or added `transaction_unusable` when it could not confirm that. The
caller's transaction is left to the caller.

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
