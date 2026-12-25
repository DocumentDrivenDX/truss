---
ddx:
  id: go-host-inventory
  type: design
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: ADR-015
      kind: informed_by
    - id: shared-rust-logic-plan
      kind: informed_by
    - id: ADR-013
      kind: informed_by
---

# Inventory: the Go host against ADR-015 D2

Slice G6 of the Go clean-up. It classifies every non-test file under `hosts/go` as I/O (stays in
the host) or logic (must come from the shared Rust core through UMF), names the plan stage and
layer that replaces each piece of logic, and names what deletes it. Taken from main at
`12dcc09e9`. The line counts are `wc -l` and exclude tests unless stated.

Terms: **L0 to L6, LP** are the plan's families. **G11** is the cgo shim, which SD-039 (UMF PR 403,
merged) shrinks to importing UMF's Go package. **G12a** is ADR-015 D11's one change: it deletes `weft.go`,
`umf.go`, wazero, the `release/` copy, both `build-go-*.py` scripts, the Python-prepared catalog and
`bootstrap.sql`. It needs L0, L1, L2, L4 and the LP grants, not only L0 to L2. **G12b** later removes the
request validation in `apply_batch.go` and `replace.go`, once L5 (graph writes) supplies it, so Go does
not wait for the longest family.

## What G11 and G12a/G12b need beyond SD-039

SD-039 gives Go three C symbols (`umf_abi_version`, `umf_call`, `umf_free`), one JSON-in JSON-out
`Call`, a classifier operation with five names, a lone-surrogate refusal, and no handles, callbacks,
streaming, cancellation or per-call options. The inventory finds these gaps. Items 1 to 5 and 8 to 9 are needed
for G12a (install, catalog, grants, reads). Item 6 is needed only for G12b (it needs L5). Items 7 and 10
are smaller and technical.

1. **A Truss installation operation that needs no host-supplied SQL.** Go today reads the installed
   routines from an embedded copy (`install.go`, `catalog.go`) and passes the files in. The Truss
   crate must embed the routines (ADR-015 D1, D4) and `installation.install` must take only role
   names and options. It must also return the role-bootstrap statements (`bootstrap.sql`, including
   the `SET LOCAL SESSION AUTHORIZATION` steps) as ordered statements, not leave them to the host.
   Needs L1.
2. **Catalog preparation from raw UMF documents.** Go cannot prepare a catalog: Python does it
   (`scripts/build-go-catalog.py`) and Go checks the result (`checkPreparation`). G12a needs a pure
   operation, from document bytes plus settings to the prepared acceptance input and report evidence
   that `catalog.accept` consumes. Without it the Python-prepared bundle (`TRUSS-CATALOG/1`) cannot
   be deleted. Needs L4.
3. **Grants derived inside the core.** `install` builds the module-access grant list by decoding the
   documents' module ids in Go. `module_access.grant` should take the documents and the two role
   names and derive the grants. Needs L6 or LP.
4. **The execution contract of an operation's statement list, stated for a host that uses `Call`
   once per step.** Today's host runs a `program` (setup, `max_rounds`, `obligations`, statements)
   and feeds results back to a `check_*` function. The Truss crate (L0) must keep or replace that
   shape in the contract, and the host-side obligations (`text_results`, `operation_savepoint`,
   `checked_savepoint`, `stream_rows`, `transaction_setup`) must be in CONTRACT-015. The classifier
   needs the constraint name as well as the SQLSTATE, and the `check_*` functions must take the
   classifier's input (SQLSTATE, constraint name), not a bare `class: native` object. Needs L0.
5. **Change-feed row decoding as a batch.** Today every row of a change feed makes one Weft call
   with a carried `state` (`check_truss_graph_changes_row_json`). Through cgo each call copies its
   buffers and crosses the thread boundary, and the state is serialised on every row. Ask for a page
   operation: rows in, changes and the next state out, with the page size bounded by the core's
   transport limit. If UMF prefers one row per call, say so and G12a measures it first (ADR-015 D18).
   Needs L2.
6. **The request-size and validation contract, owned by the core.** `ApplyBatch` and `Replace` in Go
   validate UTF-8 and NUL, compute the wire byte budget (`BatchMaxBytes` 2 MiB, 2048 operations, the
   64 KiB diagnostics budget, the 100-entry cap) and build the `invalid` and `too_large` refusals
   before calling the core. All of that is logic and is deleted, so the core must (a) accept requests
   at least as large as `BatchMaxBytes` plus the envelope, given SD-039's transport limit, or turn an
   over-limit request into the named `too_large` refusal instead of `ABI_REQUEST`, and (b) return the
   `invalid` diagnostics (array, index, fields, truncation flag) from the operation. Needs L5.
7. **Invalid UTF-8 never reaches the core as U+FFFD.** SD-039 refuses a lone surrogate in a JSON
   result, but Go's `encoding/json` replaces invalid UTF-8 in a Go `string` with U+FFFD when it
   marshals a request. The Go package needs a request builder that refuses invalid UTF-8 (or takes
   `[]byte` text) so the host's `validText` can be deleted without silently changing data. A one-line
   statement of which side owns this belongs in SD-039's Go section.
8. **Exact carriers only.** Stored integers, decimals and timestamps cross as text carriers, never as
   JSON numbers (the JSON face is binary64). The Truss operations' requests and results must use
   string carriers for counts (`created,string`) and ids, and a fixture must show it (ADR-001, ADR-006).
9. **Release identity for the local store.** `hosts/go/local` keys a store by the release and bundle
   digests of the embedded catalog. After G12a it needs a value that the core reports: the Truss
   contract versions (ADR-015 D9) and one digest of the installed logic, from `core/hello` or the
   contract-version operation. Needs L1.
10. **Memory and time limits.** `CatalogOptions.WeftMemory`, `UMFOptions.Memory` and `OutCapacity` have
    no counterpart in the C ABI, which has fixed settings, no cancellation and no deadline. State the
    core's per-call memory bound in SD-039 or CONTRACT-015 so the Go host can drop those options
    knowingly. This is a technical call, not an owner question: the recommendation is that Go drops the options and
    relies on the core's documented bound.

**Bulk load (`bulk_load.go`, `bulk_guest.go`, `umf.go`, `loader/`) needs one of two answers, and it is
a real owner question, because `BulkLoad` is in the published `hosts/go/v0.2.0`.** SD-039 offers no handles, no prepared state across calls and no streaming, which is
what the bulk path uses today (`UMFPrepared`, `BulkLoaderRun.Open` then `Batch` then `Close`). Either
(a) delete the bulk path in G12a and re-offer it later as ADR-014 operations (stateless: a batch of
records plus carried id bases in, COPY text segments and a report out), or (b) ask UMF for those
stateless operations now. The README already says the bulk path "may be deleted rather than ported".
Recommended: (a) for G12a, then (b) as part of L5, because ADR-014's 0.08 ms per document bar must be
measured through the C ABI before anyone promises it, and with no named consumer the decision should
wait for one.

## Second code paths, one verdict each

| Name | What it is | Verdict | Deleted by |
|---|---|---|---|
| `umf.go` (562 lines) | wazero host for UMF's `umf-prepared-wasm`: prepared handles, `Evaluate`, `EncodeKey`, a wasm arena, memory limits | **Deleted.** Its functions (`Evaluate`, `EncodeKey`) are UMF logic, reached after G12a through `Call` | G12a with L3 (key tuples, prepared evaluator). Only the bulk path uses it today |
| `weft.go` (285 lines) | wazero host for Weft's wasm: engine cache, instance pool, `call` | **Deleted.** Weft's Truss compile/check pairs move into the Truss crate (L0) and are reached through `Call` | G12a with L0 |
| wazero | The WebAssembly runtime under `weft.go`, `umf.go`, `bulk_guest.go`; the reason the host builds with `CGO_ENABLED=0` | **Deleted** from `go.mod`. The host then needs `CGO_ENABLED=1` (ADR-015 D11) | G12a |
| `release/` copy (generated, untracked on main) | A copy of Python's `_catalog_runtime` embedded with `go:embed`, present only on detached release commits (ADR-013 D3) | **Deleted.** The Truss crate embeds the routines (L1). Nothing is embedded in Go | G12a, after L1. Stage 5 removes the routines themselves from the database |
| Python-prepared catalog (`TRUSS-CATALOG/1`, `OpenCatalog`, `checkPreparation`, `catalogObject`) | A bundle that Python prepares ahead of time. Go validates its envelope and re-checks the evidence in 150 lines of Go | **Deleted.** Replaced by catalog preparation inside the core (L4); the host passes the UMF documents | G12a with L4 |
| `scripts/build-go-runtime.py` | Stages `release/` from Python's `_catalog_runtime`, `--check` compares | **Deleted** | G12a |
| `scripts/build-go-catalog.py` | Prepares the bundle with the Python package | **Deleted** | G12a with L4 |
| `scripts/check-go-host.py` | Stages, vets, builds and tests the host | **Kept, shrunk.** The staging calls go; the vet, build and test loop stays, and the script gains the C library build step | G12a edits it |
| `scripts/check-host-thinness.py` (the Go entries) | Gate that hosts hold no data SQL; it exempts `bulk_load.go` and lists allowed query text in `local/` | **Kept and tightened.** Its exemption list shrinks to nothing when the bulk path goes and the `local/` proofs are reviewed (see `local/`) | G12a |
| `bulk_load.go`, `bulk_guest.go` (1055 and 297 lines) | The experimental ADR-014 loader: catalog reads, canary key checks, write-surface drop and rebuild DDL, COPY streaming, multiplicity checks | **Split.** The COPY stream (`bulkStreamSegment`) and transaction control are I/O and stay if the bulk path stays. Everything else is logic that moves to L5 bulk. If the owner picks (a) above, the whole path is deleted | G12a (delete) or L5 plus G13 (re-offer) |
| `loader/` (Rust, repository root, 2,386 source lines; 3,134 with `build.rs` and tests), `scripts/bulk-diff-evaluator` | A second Rust crate that compiles a bulk loader guest for the Go bulk path, and a differential gate | **Deleted with the bulk path**, or re-homed into UMF's workspace as ADR-014 operations | Same as the bulk path |
| `internal/localinstall` and `local_install.go` | A package-variable hook that lets `local/` call `Catalog.install` without an import cycle | **Kept as I/O glue.** Its `Release`/`Bundle` digest fields change meaning (gap 9) | G12a |

## Inventory, file by file

Classification: **I/O** stays in the host. **Logic** moves. **Mixed** is split in the row. "Layer" is
the plan family that supplies the replacement. "Deleted by" is the change that removes the Go code.

### Core package (`hosts/go`, package `truss`)

| File (lines) | Function or type | What it does | Class | Layer, stage | Deleted by |
|---|---|---|---|---|---|
| `truss.go` (346) | `Outcome`, `OutcomeError`, `ErrTransactionUnusable` | Outcome and error shapes of the host surface | Mixed: the Go error types are platform API (**I/O**, stays); the field set is the core's canonical outcome | Shapes from L0 | Stays, reshaped on the classifier's five names |
| | `databaseError`, `command` | Turns a `pgx` error into a class, SQLSTATE, cancel or transport outcome; runs a statement that returns no rows | **I/O** | Stays. Calls the classifier (SD-039 3.3) with SQLSTATE and constraint name | Stays |
| | `savepoint` | Wraps a step in `SAVEPOINT truss_host` with cleanup on a detached context | **I/O** (sequencing, ADR-015 D2) | Stays | Stays |
| | `weftModule.execute` | Runs one statement with text results, checks column count and text OIDs, cancels a streaming query | **I/O** | Stays; `check_*` calls inside it go through `Call` | Stays, rewired in G12a |
| | `weftModule.run`, `program`, `statement`, `RunOperation` | Calls `compile_truss_*`, validates the program and its obligations, loops `max_rounds` through `check_truss_*`, whitelists which operations may run commands | **Mixed.** The loop and savepoints are **I/O**. The obligation whitelist and the command-outside-installation rule are **logic** | L0 (stage 3): the operation's fixed function list and the program contract. The round limit comes from the contract | The Weft call sites go with `weft.go` in G12a; the whitelist goes with L0 |
| | `InspectInstallation`, `InstallationObservation` | Runs `installation.inspect` | **I/O** (thin call over the operation) | L1 owns the operation | Stays, rewired |
| `weft.go` (285) | `weftModule`, `weftEngine`, `newWeft`, `cacheDigests`, `compile`, `instantiate`, `take`, `call`, `callInstance`, `readText` | wazero engine, compiled-module cache on disk, instance pool, memory-limit handling, calling Weft's exports | **I/O** in kind (host runtime for another runtime), but it exists only for the second code path | None: replaced by `Call` | G12a deletes the file |
| `umf.go` (562) | `UMFHost`, `UMFPrepared`, `Evaluate`, `EncodeKey`, `umfArena`, status codes | wazero host for the prepared evaluator and key tuples | **Logic access** by a second path | L3 (key tuples in every interface, the prepared evaluator request) | G12a deletes the file; see bulk |
| `catalog.go` (188) | `Catalog`, `OpenCatalog` | Parses the `TRUSS-CATALOG/1` container: header, digest, length-prefixed blocks, document count limit, release pin | **Logic** | L4 (preparation) | G12a |
| | `checkPreparation`, `pinText`, `validEvidence`, `validValidation` | Re-validates the Python-prepared acceptance input, settings, per-document pins and evidence | **Logic** | L4 | G12a |
| `catalog_json.go` (76) | `catalogObject` | A strict JSON reader: depth, member and node limits, duplicate keys, U+FFFD detection | **Logic** | The core's JSON face already refuses duplicate keys and bounds depth (SD-039 3.2); the rest is L4 | G12a |
| `install.go` (90) | `bootstrap` (embedded `bootstrap.sql`) | Creates the four local roles and sets session authorization | **Logic** (installation statements, ADR-015 D1) | L1 returns these statements; role names are inputs (gap 1) | G12a deletes `bootstrap.sql` |
| | `Catalog.operation` | Reads the embedded manifest, adds it to the input, runs the operation | **Logic access** by the second path | L0, L1 | G12a |
| | `Catalog.install` | Reads every embedded file, builds module grants, then runs `installation.install`, bootstrap, `catalog.accept`, constraint check, `module_access.grant` in a savepoint | **Mixed.** The savepoint is **I/O**. The fixed sequence, the `SET CONSTRAINTS` step and the grant list are **logic** | L1 (install), L4 (accept), LP or L6 (grants). Each becomes a named function the host calls in contract order (ADR-015 D2) | G12a rewrites it as a thin sequence |
| | The "Use Truss's Python installer" error rewrite | Rewrites an `incompatible` refusal into advice | **Logic** (an error text) | L1 | G12a |
| `local_install.go` (30) | `init` binding | Hooks `local/` to `install` and `graph.reset_positions` | **I/O** glue | Stays; see gap 9 | G12a edits |
| `graph.go` (392) | `Graph`, `NodeType`, `LinkType`, `Field`, `Ref`, `LinkRef`, `Node`, `Link`, `Scope`, `Change` | The public graph types | **I/O** (platform API) | Stays | Stays |
| | `Value`, `String`, `Integer`, `Decimal`, `Timestamp`, `Date`, `Binary`, `Bool`, `Null`, `List`, `Map`, accessors | Public constructors and accessors that build or read a CONTRACT-010 cell | **Mixed.** Constructors and accessors are platform API (stay). `validCell` and the wire shape rules are **logic** | L3 (values) | `validCell` and `textCell`'s validity checks go in G12b; the constructors stay |
| | `wireJSON`, `Change.MarshalJSON`, `change`, `wireRef`, `wireItem` | Marshals requests and decodes feed items | **Mixed.** Marshalling is I/O. Decoding rules that choose the change kind are **logic** | L2 returns a typed change; the host maps it to `Change` | Partly, in G12a |
| | `Graph.Changes`, `ResetPositions`, `graphError`, `StartOverError`, `ErrNotReady`, `ErrBusy` | Streams the feed through the row-by-row check; maps outcome codes to errors | **Mixed.** Mapping a named outcome to a Go error is **I/O** (ADR-015 D2). The row loop with carried state is **logic** | L2 (gap 5) | The loop is rewired in G12a |
| `apply_batch.go` (419) | `ApplyBatch`, `Batch`, `BatchResult`, `BatchError`, `BatchDiagnostic`, constants | Public batch API | **I/O** (API and types) | Stays | Stays |
| | `wireLen`, `wireStringLen`, `quotedLen`, `typeIdCost`, `keyCellsCost`, `valuesCost`, `refCost`, `nodeEntryCost`, `linkEntryCost`, `deleteLinkCost`, `charge`, `batchEnvelopeCost`, `batchDiagnosticBudget` | Computes the encoded byte size of the request to enforce the 2 MiB limit | **Logic** | L5 (graph writes; gap 6) | G12b |
| | `batchRefBad`, `batchFields`, `clipFields`, `add` (diagnostics), `batchError`, the `invalid` and `too_large` construction | Validates each reference, key and field, sorts and clips diagnostics, builds refusals | **Logic** | L5 | G12b |
| `replace.go` (174) | `Replace`, `ReplaceOptions`, `ReplaceResult`, `ReplaceError`, `RefusedNode`, `RefusedLink`, `replacementError`, `invalidKey`, `values` | Public replace API; per-node and per-link validation and refusal building | **Mixed.** API and error types are **I/O**. The validation (`invalidKey`, `values`, the 100-entry cap) is **logic** | L5 | The validation goes in G12b |
| `bulk_load.go` (1055) | `BulkLoad`, `BulkLoadInput`, `BulkLoadReport`, `BulkCopyReceipt`, `BulkLoadRefusal` | Public entry; checks connection state, begins the transaction, runs the stages in order | **Mixed.** Transaction and connection state are **I/O**. The order of stages is a fixed list the host would still call | L5 bulk (ADR-014) | See the bulk verdict |
| | `bulkTakeWriterLock`, `bulkVerifyInstallationMarker`, `bulkVerifyEmptyGraph`, `bulkVerifyMultiplicity`, `bulkReserveSequences` | Statements that check preconditions and reserve ids | **Logic** (data SQL) | L5 bulk | Bulk verdict |
| | `bulkReadCatalog`, `bulkReadStoredDocuments`, `bulkCatalogType` and related types | About 150 lines of SQL that read the catalog and decode it | **Logic** (catalog decoding) | L4, L5 bulk | Bulk verdict |
| | `bulkLoaderContext`, `bulkCanaryCell`, `bulkCellCarrier`, `bulkVerifyCanaryKeys`, `bulkPrepareCanaryDocs` | Builds canary records and compares keys against the database | **Logic** | L3, L5 bulk | Bulk verdict |
| | `bulkCaptureWriteSurface`, `bulkDropWriteSurface`, `bulkBuildWriteSurface` | Reads, drops and re-creates the write-surface DDL around a copy | **Logic** (DDL) | L5 bulk, with the ADR-014 copy-state routines kept in the database (D10) | Bulk verdict |
| | `bulkLoadSegments`, `bulkStreamSegment`, `bulkQuoteIdent`, `bulkQuoteLiteral` | Runs `COPY ... FROM STDIN` over `pgconn` and streams chunks | **I/O** (`bulkStreamSegment`); quoting helpers are **logic** | The COPY statement text comes from the core | Stream stays if bulk stays |
| `bulk_guest.go` (297) | `BulkLoaderHost`, `BulkLoaderRun`, `Open`, `Batch`, `Close`, `composeBulkReports` | wazero host for the Rust loader guest, with an open run and batches | **Logic access** by a second path (stateful) | L5 bulk, if kept (gap: bulk) | Bulk verdict |
| `bootstrap.sql` (7) | Role and authorization setup | See `install.go` | **Logic** | L1 | G12a |
| `go.mod`, `go.sum` | `pgx` v5 (I/O), wazero, Weft Go bindings | `pgx` stays; wazero and Weft bindings go | n/a | n/a | G12a |

### Command (`cmd/truss-go`)

| File (lines) | Function or type | What it does | Class | Layer, stage | Deleted by |
|---|---|---|---|---|---|
| `main.go` (108) | `run`, `emit`, `usageError`, `operations` map | Parses flags, opens a connection, runs `inspect-installation`, prints the outcome | **I/O** (the host CLI, CONTRACT-015) | The operation set grows as families land (stage 4) | Stays |

### Local embedded server (`hosts/go/local`)

ADR-015 does not name this package. It starts and supervises a private PostgreSQL over a Unix
socket and proves the server's identity. It decides nothing about Truss storage, so it is **I/O**
and stays, with two caveats: it carries a few data statements that the thinness check lists by
name, and it holds its store identity (the installed release) in Go. The Python host has a smaller
equivalent over `pgserver`. Placement is a technical call: the recommendation is that the 2.7k-line process-management layer
stays in the Go module as optional I/O, because it decides nothing about Truss storage.

| File (lines) | Function or type | What it does | Class | Layer, stage | Deleted by |
|---|---|---|---|---|---|
| `api.go` (27) | `Options`, `RefusedError`, `ErrLifecycleTimeout` | Public options and errors | **I/O** (API) | Stays | Stays |
| `store.go` (623) | `Open`, `openGeneration`, `openLaunch`, `build`, `serve`, `Store.Read`, `Write`, `transaction`, `Close`, `backendGrew` | Opens or builds a store generation, runs read and write transactions on pooled connections, recycles a grown backend | **I/O** | Stays | Stays |
| | `readInstalled`, `verifyInstalled`, `readEpoch` | Queries `truss.catalog_runtime_installation`, the registration and `graph_copy_state` to compare a stored record with the database | **Logic** (data SQL; the thinness check lists the text) | L1 (verify), L2 | G12a replaces them with the core's installation inspect |
| | `storeKey`, `digestKey`, `digests` | Derives the store directory key from release, bundle and archive digests | **Mixed**: hashing is I/O; the release and bundle inputs come from logic | Gap 9 | G12a edits |
| `server.go` (464) | `spawn`, `initialize`, `runInitdb`, `startChild`, `connect`, `connectionConfig`, `prove`, `waitReady`, `peerAuth`, `removeSocket` | Runs `initdb` and `postgres`, a private socket, peer authentication, readiness | **I/O** | Stays | Stays |
| | the `prove` settings query | Checks `data_directory`, socket directory, `listen_addresses`, `fsync` and similar | **I/O** (server proof, not Truss logic) | Stays | Stays |
| `shutdown.go` (391) | `Stop`, `shutdown`, `stopOne`, `findServer`, `signal`, `clearLaunch`, `discard`, `tryStopIdle` | Process stop, lock handling, cleanup | **I/O** | Stays | Stays |
| `position.go` (251) | `parseControlData`, `readControlData`, `cleanRestart`, `controlCleanShutdown`, `matchesDataIdentity`, `hasNoRecoveryOrPIDFiles` | Reads `pg_control` (CRC32C, system id, state) to prove a clean restart | **I/O** (PostgreSQL file format, platform) | Stays | Stays |
| | `canKeepLiveEpoch` | A `SELECT` that joins `pg_control_checkpoint()` with `truss.graph_copy_state` to decide that a feed epoch survives a restart | **Logic** (feed position rule, ADR-011 D5) | L2 (feed positions) | G12a replaces it with a core function |
| `retention.go` (108) | `retain`, `checkReplacement`, `retentionLaunch` | Keeps or drops old generations | **I/O** | Stays | Stays |
| `archive.go` (245) | `unpack`, `scanArchive`, `verifyUnpack`, `checkArchiveFile`, `syncTree` | Unpacks and verifies the PostgreSQL archive | **I/O** | Stays | Stays |
| `files.go` (303) | `takeLock`, `takeFlock`, `privateDir`, `rootDir`, `record`, `readRecord`, `generations`, `publish`, `syncPath` | Locks, private directories, atomic record publication, generation names | **I/O** | Stays | Stays |
| `platform_linux.go` (127), `platform_darwin.go` (139), `platform_unsupported.go` (21) | `localStorage`, `bootID`, `processBirth`, `processFootprint`, `programIdentity`, `peerMatches`, `pinProcess`, `Open` stub | Per-platform process and storage identity | **I/O** (the platform adaptation ADR-015 D1 asks for) | Stays | Stays |
| `internal/localinstall/install.go` (18) | `Binding`, `Bind` | Import-cycle breaker | **I/O** glue | See `local_install.go` | G12a edits |

### Tests and data (listed, not row-by-row)

| Path (lines) | What it does | After G12a |
|---|---|---|
| `truss_test.go`, `install_test.go`, `apply_batch_test.go`, `copy_test.go`, `catalog_test.go`, `value_test.go` (about 1.3k) | Behaviour tests of the public surface against a live database | **Kept and re-pointed.** They become CONTRACT-015 fixture runs (stage 2), except the tests of deleted logic (`catalog_test.go`, the byte-budget cases of `apply_batch_test.go`) which move into UMF's fixtures |
| `weft_test.go`, `umf_test.go` | Tests of the wazero hosts | **Deleted** with the files |
| `bulk_load_test.go`, `bulk_measure_test.go` (1.1k) | Bulk loader tests and measurement | **Deleted** with the bulk path, or kept if re-offered |
| `local/*_test.go` (2.5k) | Local server lifecycle tests | **Kept** |
| `testdata/compare_install.py`, `testdata/docs.umf.json` | Compares the Go-installed database with a Python reference installation | **Kept until stage 2**, then replaced by the canonical dump comparison (ADR-015 D6) |

## What is left in Go after G12a

The `pgx` connection and transaction handling, `savepoint`, `command`, `execute` (text results, column
checks, cancellation), the sequencing of each operation's fixed functions, error mapping from the
classifier's five names, the public graph types and constructors, the `cmd/truss-go` CLI, the `local`
package, `check-go-host.py` and the thinness check. Rough size: the I/O half of `truss.go` (about 250
lines), `graph.go` types (about 200), the public API of `apply_batch.go` and `replace.go` (about 120),
`cmd` (108) and `local` (about 2.7k, kept as is). Everything else in the first table, about 2.6k lines
before tests plus the wazero dependency, is deleted.

## Order

1. G11 imports UMF's Go package (SD-039 slices 1 to 3) and adds a `Call`-based test. Nothing is deleted.
2. G12a needs gaps 1 to 5, 8 and 9 and Truss families L0, L1, L2, L4 and the LP grants in the dispatch. It then deletes `weft.go`,
   `umf.go`, `catalog.go`, `catalog_json.go`, the embedded copy and the two build scripts, in one
   change (ADR-015 D11). G12b then removes the validation from `apply_batch.go` and `replace.go` once L5
   gap 6 is met. L4 is on the
   critical path because the Python-prepared catalog cannot go without it. If L4 is not ready, G12a can
   keep the prepared catalog for one release, but then it cannot delete `catalog.go` or
   `build-go-catalog.py`, and ADR-015 D11 says all four go together.
3. The bulk path is decided separately and does not block G12a if the owner picks deletion.

## Not proved

- The line counts and file classes come from reading the sources. No Go test was run for this document.
- SD-039 was read on main of the UMF repository at merge. Its operation names (`core/hello`, the
  classifier) and the Truss crate do not exist yet, so the gaps are written against the design, not
  against code.
- Gap 5 (per-row cost) and gap 10 (memory bounds) need measurement through the real library.
