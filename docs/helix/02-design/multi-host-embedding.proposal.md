# Multi-host embedding: Weft plus thin per-host Truss runtimes

Status: decided as [ADR-010](adr/ADR-010-thin-hosts-over-weft.md) on
2026-12-03. ADR-010 and [CONTRACT-015](contracts/CONTRACT-015-host-interface.md)
govern. This document is kept for its inventory of the Python package and the
reasoning behind the decision. Its open questions are answered in ADR-010: there
are four hosts, Python ships first, UMF reaches hosts only through Weft, and
logic moves into Weft.

## Owner direction — 2026-12-03

1. Truss should offer one stable embedding interface to four hosts: Rust,
   Python, TypeScript and Go.
2. Weft is the standardized cross-host layer. It owns query, mutation and
   security compilation and backend lowering, with one Rust compiler exposed
   through per-language bindings. Truss does not build a Rust engine above or
   around Weft, and does not emit SQL that Weft is responsible for.
3. The Truss host layer is **thin per-host code**, not shared Rust. Each host
   implements the Truss contracts natively over its own driver, consumes Weft
   through Weft's binding, and qualifies against the shared corpus.

This is ADR-003's conforming-implementation model applied to more hosts. It
selects no Rust core, so ADR-001 D7 stays unexercised. It needs an ADR-003
amendment naming the hosts; see [Governance changes](#governance-changes).

## What "the stable interface" is

There is no shared Truss binary. The interface that all four hosts share is:

| Layer | Owner | Shared as |
|---|---|---|
| Query, mutation-plan and security compilation; backend lowering; decode instructions; host obligations | Weft | One Rust compiler: `weft-python`, `weft-wasm`, native crate, and a Go binding (to be added) |
| UMF metadata semantics | UMF | Pinned UMF owner implementation (TypeScript today) |
| Storage layout, journal, catalog revision, mutation protocol, change feed, embedding/execution, exact value transport | Truss | CONTRACT-001–014 and their JSON schemas |
| Protected orchestration inside the database | Truss | Installed SQL and PL/pgSQL routines (architecture §CH-02): one installation, called identically by every host |
| Behavior | Truss | Language-neutral conformance corpus with normative expected results |

Each host supplies only:

- the driver adapter (exact text results, savepoints, error classes,
  cancellation);
- connection and transaction custody under CONTRACT-007 and ADR-008;
- execution of Weft's emitted SQL;
- enforcement of Weft's declared obligations and exact decoding;
- the host-idiomatic public API.

## Keeping hosts thin

"Thin" is a target, not today's state. The Python reference host is about 36k
lines (inventory below), and every line of host logic is multiplied by four. The
lever is where logic lives:

- Logic that is the same for every host and is about the database belongs in
  installed routines, which are already shared.
- Logic that compiles meaning belongs in Weft (upstream) or UMF (upstream).
- Only custody, the driver and API shape stay in the host.

The inventory's "pure logic" class (40%, 14.5k lines) is the review list for
this. Each module either moves down into installed routines, moves upstream to
Weft or UMF, becomes a corpus-specified algorithm each host reimplements, or is
Python-specific and stays.

## Inventory of `packages/python/src` (umf-truss 0.0.55)

Measured on 2026-12-03 by classifying each module by host I/O. The
classification is heuristic: driver/psycopg/pg8000 references, SQL text,
cursor/execute calls, embedded-owner calls and process control. Line counts
include comments.

| Class | Modules | Lines | Share |
|---|---:|---:|---:|
| Pure logic | 117 | 14,454 | 40% |
| SQL-composing runtime | 34 | 6,102 | 17% |
| Driver-bound | 51 | 13,888 | 38% |
| Embedded JS owner bridge | 6 | 1,025 | 3% |
| Process/local runtime | 5 | 738 | 2% |
| **Total** | **213** | **36,207** | 223 public names in `truss.__all__` |

The largest mixed modules are `catalog_runtime.py` (1,955 lines, ~211
execute/fetch sites), `psycopg_host.py` (1,031), `_installation_privileges.py`
(793), `action_transport.py` (724), `_load_audit_runtime.py` (618),
`_group_runtime.py` (541), `_native_transactions.py` (534) and
`_native_arbitration.py` (535).

Language-neutral assets already exist as packaged data and are shared by
construction: `_catalog_runtime/*.sql`, `_installation/*`,
`_security_bootstrap/*.sql`, `_inventory_sql/*`, `_migrations/*.json`,
`_report_schemas/*.json` and `_profiles/*.json`.

### UMF semantics need a delivery for each host

Weft consumes supplied UMF modules as JSON and does not validate UMF itself.
Truss's Python host runs UMF's TypeScript owner bundles in embedded V8
(`mini-racer`; `_umf_core10`, `_current_query_owner`,
`_current_disclosure_owner`, `_preparation_sources`). Every thin host therefore
needs the same owner semantics:

- TypeScript runs the bundles natively.
- Python embeds V8, as it does today.
- Go would need an embedded JS engine (for example v8go or goja), which must be
  requalified.
- Rust would need the `v8` crate.

The alternative is an upstream non-JS UMF delivery, which is UMF's decision, not
Truss's. This is the largest per-host cost outside the driver.

### TypeScript today

The TypeScript packages are component-level, about 7,200 non-test lines. The
ADR-003 amendment of 2026-10-13 deferred them. `packages/weft` is the TypeScript
consumer of Weft's standard compiler, through WASM or the pinned executable, and
stays. `umf-bun` and `postgresql` feed the Python build. Cleanup of the rest
waits on the decision below about whether TypeScript is an active host.

## Go host

1. **Weft Go binding.** This is Weft work: a C ABI over the compiler (as
   `weft-runtime` does for the process host), or the WASM build under a Go WASM
   runtime. Proposed upstream to Weft, not built in Truss.
2. **UMF owner delivery for Go.** See above.
3. **Truss Go host.** A pgx driver adapter in text-result mode with
   exact-value qualification like ADR-003's psycopg baseline. It implements
   CONTRACT-007 custody and the public API shape taken from Python's.
4. **Qualification.** Its own corpus receipts on Linux CI per AGENTS.md. No
   claim carries over from Python.

Mutation APIs stay unexposed on every host until installed call/role/ACL
closure is qualified (AGENTS.md, operation-ordinal handoff).

## Governance changes

- **ADR-003 amendment.** Name Rust, Python, TypeScript and Go as conforming
  hosts; record "thin per-host over Weft and installed routines; no shared Truss
  Rust layer"; set the Python first-release priority relative to the other hosts.
- **ADR-001.** Its "Go" alternative rejected Go as the *core language*. A Go
  *host* does not conflict, but the amendment should say so explicitly.
- **Architecture §Truss.** "Python and TypeScript implementations" becomes the
  host list.
- **No ADR-010 Rust core.** The earlier draft of this proposal is withdrawn.

## Open questions for the owner

1. **Python release.** Do the Go/Rust/TypeScript hosts wait for the first
   Python release? Recommendation: yes. Python stays the shipping path.
2. **TypeScript as an active host.** Is it an active host now, or a sanctioned
   future host until a consumer is named? It determines the TypeScript package
   cleanup.
3. **UMF semantics for Go and Rust.** Embedded JS engine per host, or an
   upstream UMF request for a non-JS delivery?
4. **Thinning pass.** Should the 117 pure-logic modules be triaged (move down,
   move upstream, reimplement, stay) before the Go host starts?
