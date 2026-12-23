---
ddx:
  id: ADR-010
  type: adr
  activity: design
  status: accepted
  authoring:
    home: repo
  links:
    - id: ADR-001
      kind: informed_by
    - id: ADR-003
      kind: informed_by
    - id: ADR-008
      kind: informed_by
    - id: truss.prd
      kind: informed_by
    - id: CONTRACT-007
      kind: informed_by
    - id: CONTRACT-012
      kind: informed_by
---

# ADR-010: Truss is a design realized by thin per-platform hosts over Weft

## Proposed for supersession by ADR-015 — 2026-12-23

[ADR-015](ADR-015-clean-room-implementations-over-umf-and-weft.md) (proposed)
would replace this ADR. It replaces one SQL layer with thin hosts by several
clean-room database-layer implementations over UMF and Weft, and it removes
JavaScript from the Python product. This ADR stays in force until the owner
accepts ADR-015.

| Field | Value |
|-------|-------|
| Status | **Accepted — owner direction 2026-12-03** |
| Date | 2026-12-03 |
| Decider | Project owner |
| Drafted by | Claude Code agent |
| Related | [ADR-001](ADR-001-language-and-portable-core.md), [ADR-003](ADR-003-conforming-implementations-and-shared-contracts.md), [ADR-008](ADR-008-trusted-embedding-host.md), [CONTRACT-007](../contracts/CONTRACT-007-embedding-and-execution.md), [CONTRACT-012](../contracts/CONTRACT-012-weft-storage-handoff.md), [CONTRACT-015](../contracts/CONTRACT-015-host-interface.md) |
| Supersedes | ADR-001 D1, D2 and D4 as the Truss implementation language decision; ADR-001 D6/D7 Rust-core route; ADR-003's single-Python-implementation priority (its conformance model is kept) |

## Problem

Truss today has a 36k-line Python package (213 modules) and about 7k lines of
component TypeScript. Neither is a thin wrapper:

- UMF semantics run as pinned JavaScript bundles inside embedded V8
  (`mini-racer`).
- Weft is used only for read compilation (`compile_truss_runtime_json`, engine
  read/page check pairs).
- Catalog acceptance, group and import planning, exact value codecs, row images,
  custody and transport are all hand-written Python.

The owner wants Truss available to four hosts: a Rust CLI and embeddable Python,
TypeScript and Go modules, each on its platform's native database driver. The
owner also does not want Truss to become a shared library. Two upstream facts
make that achievable:

- **UMF has moved its executable semantics to Rust.** UMF ADR-006 ships a Rust
  CLI, Python, Node/Bun and WASM bindings, and forbids hidden JavaScript fallbacks.
- **Weft is the standard cross-host Rust compiler.** It has Python (`weft-python`)
  and WASM (`weft-wasm`) bindings, a process host (`weft-runtime`) and a
  registered Truss PostgreSQL backend. It already exposes "compile → host
  executes → check" pairs (`compile_engine_read_json` / `check_engine_read_json`,
  `compile_table_operation_json` / `check_table_operation_json`).

## Decision

### D1. Truss is a design, not a library

Truss consists of four parts, none of which is a shared executable library:

1. **Contracts:** CONTRACT-001 to CONTRACT-015 and their schemas.
2. **Installed database routines:** SQL and PL/pgSQL, installed once per
   database and called identically by every host.
3. **Conformance corpus:** language-neutral data with normative expected results.
4. **Thin hosts:** one per platform.

### D2. Weft owns all shared computation

Any deterministic computation that more than one host needs belongs in Weft. It
is exposed as a versioned JSON operation, either a compile/check pair or a single
pure function. This covers:

- query, mutation, bulk and security compilation (already Weft's);
- UMF document admission and catalog acceptance planning, consumed by Weft from
  UMF's Rust core, never reimplemented;
- group, import and bulk request planning;
- exact value transport encode/decode (CONTRACT-010);
- result verification, and decoding of row images, acceptance reports and
  receipts.

Where Weft lacks such an operation, the work is done in Weft (in a Truss backend
module), not in a Truss package. Weft consumes UMF; hosts never call UMF directly.

### D3. Hosts are thin and own only platform concerns

A host owns only:

- its native driver adapter, with exact text results, savepoints, error classes,
  cancellation and deadlines;
- connection and transaction custody under CONTRACT-007 and ADR-008. The host
  never commits, rolls back or retries the caller's outer transaction;
- running the SQL Weft emits and passing the rows to the matching Weft check;
- the platform-idiomatic public API and the loading of the Weft binding.

A host does not interpret UMF, compose SQL, plan operations or decode values
beyond Weft's instructions. Logic in a host that another host would also need is
drift and moves to Weft.

### D4. The four hosts

| Host | Package | Driver | Weft binding |
|---|---|---|---|
| Rust CLI | `truss` binary (cargo) | `tokio-postgres` | Weft crates linked directly |
| Python | `umf-truss` | psycopg 3 (ADR-003 baseline) | `weft-sql` wheel (`weft-python`) |
| TypeScript (Bun, Node 22+) | `@documentdrivendx/truss` | `Bun.sql`, `pg` | `weft-wasm` |
| Go | `truss` Go module | `pgx` v5 (text results) | Weft C ABI (`weft-ffi`, to be added in Weft) through cgo |

[ADR-013](ADR-013-embedded-go-library.md) (proposed) changes the Go row: Weft runs as
WebAssembly inside the Go process, because a cgo library cannot simply be imported by another
project (condition 2 below).

The interface shape is defined once in [CONTRACT-015](../contracts/CONTRACT-015-host-interface.md).
Every host exposes the same operation set with platform-idiomatic naming. A
support claim names the host, driver, PostgreSQL version and corpus receipt; no
claim carries over from one host to another.

### D5. Migration

The existing Python package stays the shipping path. Its internals move into
Weft operation by operation behind unchanged public names, with the Python suite
passing at each step. New hosts implement only operations whose shared
computation already lives in Weft. Mutation APIs stay unexposed on every host
until installed call, role, ACL and dependency closure is qualified (AGENTS.md,
operation-ordinal handoff).

## Why We Chose This

### Over a shared Truss Rust core above Weft that emits SQL steps

That design makes a second compiler and turns Truss into a shared library. The
owner rejected it on 2026-12-03.

### Over a shared Truss Rust layer beside Weft

That layer would still be a Truss shared library. The owner chose thin
per-host code.

### Over a full independent implementation per host (ADR-003 as is)

That multiplies the semantic code by four. The Python package alone is 36k
lines, and every algorithm would need four qualified copies.

### Over hosts calling UMF directly as well as Weft

That gives each host two upstream semantic dependencies with separate version
pins. Weft already consumes UMF, and one binding per host keeps hosts thin.

## Consequences

**Positive**

- One implementation of every algorithm, in Weft, with Weft's existing binding
  and packaging pipeline.
- The V8/`mini-racer` dependency has left Python (ADR-003 amendment of
  2026-12-23): UMF validation runs in `umf-core`, not embedded JavaScript.
- New hosts are small: a driver adapter, custody and API shape.

**Negative**

- Weft's scope grows to cover Truss planning and decoding. Weft releases now gate
  Truss features.
- Go needs a new C ABI binding in Weft, built with cgo per platform.
- Moving Python internals into Weft is a long strangler migration. Until it
  finishes, the Python package is thicker than D3 allows.

## Assumptions

- Weft's owners accept Truss operations as a Weft module. The same organization
  owns both repositories; if this changes, see "Conditions that would reverse".
- UMF's Rust core (UMF ADR-006) covers the admission and value operations
  Truss's embedded JavaScript owners provide today. This is to be confirmed
  operation by operation in slice 4.
- Every target driver can return text results for Weft-emitted SQL that casts
  each column to `text`.

## Concern Impact

- `typescript-bun` stops being the Truss language-runtime concern. It applies to
  the TypeScript host only.
- `rust-cargo` becomes active for the Rust CLI host and for Truss work in Weft.
- Go host practices are added under a `go` concern for the Go host.
- `modularity-and-encapsulation`: the host dependency rule (hosts import only
  their driver and the Weft binding) is checked mechanically.

## Validation

| ID | Check | Decides |
|---|---|---|
| V1 | Each host passes the same first corpus slice (installation inspection and object read) on PostgreSQL 17.11 | D3/D4 are feasible for all four hosts |
| V2 | A line-count and import audit shows no host contains UMF interpretation, SQL composition or value decoding | D3 thinness |
| V3 | Weft's Go binding loads and round-trips one compile/check pair from Go on Linux | D4 Go route |

## Conditions that would reverse or modify this decision

1. Weft's owners decline Truss planning operations. Truss then needs its own
   shared crate, which needs a new ADR.
2. A cgo binding proves unworkable for Go consumers. The fallback is Weft's WASM
   build under a Go WASM runtime.
