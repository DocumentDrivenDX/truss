---
ddx:
  id: ADR-015
  type: adr
  activity: design
  status: accepted
  authoring:
    home: repo
  links:
    - id: ADR-010
      kind: supersedes
    - id: ADR-001
      kind: supersedes
    - id: ADR-002
      kind: informed_by
    - id: ADR-003
      kind: amends
    - id: ADR-008
      kind: informed_by
    - id: ADR-011
      kind: amends
    - id: ADR-013
      kind: amends
    - id: ADR-014
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: shared-rust-logic-plan
      kind: informed_by
---

# ADR-015: Truss logic is shared pure Rust from UMF; hosts are minimal native I/O

| Field | Value |
|-------|-------|
| Status | **Accepted on 2026-12-25.** Every question was decided by the owner on 2026-12-23. The rule in D1 is the owner's answer. D3, D13 and D14 record the owner's rulings (D13 after the threat model in PR 154), and D15 to D20 record the owner's answers to the remaining questions. D2 follows UMF ADR-010 (UMF PR 354, merged at `3e618b59`, 2026-12-25), whose decision 5 records the Truss storage crate (D3). UMF SD-039 (UMF PR 403, merged) designs the Go interface. UMF PR 405 marked UMF ADR-010 and SD-039 accepted. The D12 edits are made in this change and in Truss PR 168 (CONTRACT-015) and Truss PR 176, which carries the prerequisite-8 document edits (ADR-011 D8, CONTRACT-016, FEAT-009), which merge before it. |
| Date | 2026-12-23; accepted 2026-12-25 |
| Decider | Project owner |
| Drafted by | Claude Code agent |
| Supersedes | [ADR-010](ADR-010-thin-hosts-over-weft.md) in full and the remaining decisions of [ADR-001](ADR-001-language-and-portable-core.md), once accepted |
| Amends | [ADR-003](ADR-003-conforming-implementations-and-shared-contracts.md): its 2026-10-17 Bun-free amendment, its 2026-10-15 key-derivation amendment (D15) and its "Amended by ADR-010" block. [ADR-011](ADR-011-graph-interface-over-umf.md): D8 stays; its routine closure check is re-scoped to the routines and privileges that survive (D13). [ADR-013](ADR-013-embedded-go-library.md): Go reaches the logic through cgo over a C ABI (D11). AGENTS.md: the boundary and decisions in force (D12) |
| Plan | [shared-rust-logic-plan.md](../shared-rust-logic-plan.md) |

## Problem

ADR-010 (accepted 2026-12-03) made Truss one set of installed SQL and PL/pgSQL
routines, with thin per-platform hosts over Weft. Weft was meant to absorb all
other shared computation. It did not. Measured on main at `ed22e8dc8` (PR 136
merged):

| Part | Size | State |
|---|---|---|
| Installed routines (`packages/python/src/truss/_catalog_runtime`, 68 SQL files) | 530 routines in the release baseline (532 by text count), about 60 triggers and 61 tables by text count, about 21k lines | Most of Truss's logic: planning, validation, key derivation, reads, audits |
| Python package (`packages/python/src`, 228 modules) | about 41k lines | Also thick: preparation, codecs, wire formats, planning glue, security, installation |
| Go host (`hosts/go`) | about 12k lines | Embeds a **copy** of the Python package's SQL. Python prepares its catalogs |
| Rust host (`hosts/rust`), TypeScript host (`hosts/typescript`) | about 230 and 150 lines | Thin, over Weft |
| TypeScript packages (`packages/postgresql`, `pg-runtime`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling`, `browser`, `umf-bun`) | about 32k lines | Experimental. `umf-bun` runs pinned bundles of UMF's JavaScript under Bun |
| Weft | a Truss-specific module (`truss_graph`) and Truss compile/check pairs | Truss logic living in Weft |

PR 136 (merged) removed the embedded V8 engine from the Python product, but no
release contains it yet.

The owner's answer, final:

> "Real code" for SQL generation, validation, etc. should all come from UMF via
> Rust. IO code should be native, shaped similar but adapted to platform
> conventions and minimal. The end result: the Truss ABI should be platform
> native and compliant while behaving identically due to shared pure Rust logic.

The first consumer's backend is Python only, with locked modules. It uses
Truss through the Python host and never runs Node or a JavaScript engine.

## Decision

### D1. The rule

1. **All logic is pure Rust, owned by UMF.** Logic means anything that decides
   what happens: SQL generation, validation, planning, key derivation, value
   codecs, row images, parsing, policy evaluation, installation and migration
   steps. Weft supplies generic logical SQL lowering inside that Rust. Truss
   writes no logic of its own in Python, TypeScript, Go, SQL or Rust host code.
   The exceptions are the SQL that must stay in the database: the D10
   enforcement trigger functions, the T, R, F and B routines, the class I
   isolation predicates, and the module-isolation policies (D13). They ship with the Rust logic that installs them.
2. **The logic is consumed through UMF's per-language interfaces**, one per
   language, with no mixing and no second implementation:

   | Host | Interface to the shared logic |
   |---|---|
   | Python | UMF's Python interface: native Rust wheels |
   | TypeScript (Node, Bun) | UMF's TypeScript interface: WebAssembly. No native Node addon |
   | Go | UMF's Go interface: cgo over a C ABI to a static library, JSON in and out (owner decision, D11) |
   | Rust | The crates directly |

3. **Each Truss host is minimal native I/O**: connections, transactions, driver
   calls and platform conventions. The hosts are shaped alike and adapted to
   their platform's idioms. They hold no logic.
4. **Identical behaviour comes from the shared logic.** Shared contract
   fixtures are run through each host's public interface to show it (D6).
5. **"Clean-room" now means independent minimal I/O per platform**, written
   from the contracts and that platform's conventions. It does not mean
   independent logic. There is one implementation of the logic.

This replaces the earlier drafts of this ADR, which proposed several
independently written database layers. That framing, the counted
implementations and their old Q1, are withdrawn.

### D2. Logic and I/O: the boundary

UMF is a data interchange and access library: pure data in, data out. UMF
ADR-010 (UMF PR 354, merged) decides that UMF has no executor, driver loop or
state machine. Ordering belongs to the host, and the host makes each decision
by calling a UMF function. This ADR follows that rule:

- **Each operation is a short, fixed list of named pure functions**, written
  in the contract (CONTRACT-015). For example: `plan`, then `decide`, then
  `interpret`. The host calls them in that order and runs the returned
  statements between them. The list is the same for every host. There is no
  generic step function, no accumulator of prior results, and no loop that
  runs until the logic says stop. Truss's existing Weft compile/check pairs
  already have this shape.
- **One calling convention:** UMF's single dispatch, which takes a named
  operation with JSON in and returns JSON out, in every interface.
- **Native failures are classified by the core.** The host passes the SQLSTATE
  and constraint name to UMF's one native-failure classifier (UMF ADR-010
  decision 4). It only maps the named error that comes back to a platform
  exception type.

| The host owns (I/O) | The shared logic owns (pure functions) |
|---|---|
| Connecting, pooling (or using the caller's pool), TLS, credentials | The statements each function returns, with their parameters |
| Transactions: begin, commit, rollback, and the caller's outer transaction (ADR-008, CONTRACT-007). The logic never commits | Whether to refuse, and with which named error |
| **Sequencing:** calling the operation's fixed functions in contract order, running statements between them, savepoints, retry where the contract allows one | What returned rows mean: decoding, row images, exact values |
| Cancellation and deadlines | Validation, key tuples, planning, lock order |
| Driver calls with text results. Passing SQLSTATE and constraint name to the classifier. Mapping named errors to platform exception types | Classifying native failures. The canonical outcome and error shapes |
| The platform API: naming, async or sync, types, packaging | Installation and migration statements and their checks |

Today, some Truss logic runs a data-dependent loop inside PL/pgSQL (group apply
in `groups.sql` and `operations.sql`, catalog backfill and rebind). These
become fixed functions that return set-based statements covering the whole
batch. They do not become a host-driven loop. D18 sets the cost bar.

### D3. Where the logic lives: UMF, Weft and Truss

- **UMF** owns the logic (D1), in its own pure Rust crate in UMF's workspace,
  outside `umf-core`, registered in UMF's one dispatch. The owner ruled this
  on 2026-12-23. A Truss-owned crate linked into UMF's artifacts would be a
  circular release, and separate Truss artifacts would put two copies of the
  UMF core in one process. UMF ADR-010 decision 5 does the same for the
  `umf.app` interpreter. The one-line addition to UMF ADR-010 decision 5 is:
  "Truss storage access logic is a separate pure crate in this workspace,
  outside `umf-core`, registered in the one dispatch, with its contracts and
  pure fixtures." This includes the
  Truss storage protocol (the layout's statements, planning, key and value
  rules, reads, audits) and the text of the database enforcement triggers
  (D10), which ship with the logic that installs them.
- **Weft** owns generic logical SQL lowering, used inside the Rust logic.
  Weft holds **no Truss-specific logic**. The test is: would Weft have this
  operation if Truss did not exist? Generic query lowering passes. Weft's
  `truss_graph` module, the Truss compile/check pairs, Truss group and import
  planning and the CONTRACT-010 wire codec do not pass. They move into the UMF
  crate first (plan, family L0).
- **Truss** owns the host contracts (CONTRACT-007, CONTRACT-015) and the
  database-backed fixture runs. The four I/O hosts are the per-language host
  runners of D14. Their repository follows UMF ADR-010's open question 2, and
  stage 0 settles it. The storage contracts and
  their pure fixtures move with the code into UMF's workspace. UMF ADR-010
  decision 7 ties each contract rule to fixtures passing in UMF's CI.

### D4. Inventory: what is logic, what moves, what stays

**Installed SQL**, classified by file into **file classes 1 to 7**. They are
numbered so they cannot be confused with D13's privilege classes, which use
letters. The function-by-function list is stage 0 work in the plan.

| File class | Files (examples) | Functions | Triggers | Lines | Disposition |
|---|---|---|---|---|---|
| 1. Layout and storage DDL | `layout`, `migrations`, `*-storage` | 5 | 6 | 160 | **Stays** as the contracted layout. The migration logic that applies it moves (D5) |
| 2. Enforcement triggers and guards | `runtime`, `feed-custody`, `feed-receipts`, `definition-source`, `schema-cache` | 31 | 17 | 1.5k | **Stays** in the database (D10) |
| 3. UMF value and key semantics | `keys`, `key-derivation`, `key-read`, `scalars`, `containers`, `temporal-*` | 72 | 0 | 1.4k | **Moves** to UMF's existing operations (key tuples, record evaluation). Deleted from the database |
| 4. Write planning and orchestration | `plan`, `groups`, `operations`, `owned`, `imports`, `import-batches`, `graph-apply-batch`, `graph-replace`, `graph-copy`, `preconditions`, `catalog-rebind`, `catalog-key-backfill`, `evolution`, `lifecycle` | 249 | 31 | 12.4k | **Moves** to the shared logic as fixed pure functions (D2). The trigger functions in these files are reviewed under D10 |
| 5. Reads and query shaping | `query*`, `read`, `reader`, `graph`, `graph-changes`, `history`, `pages`, `traversal`, `entity-*`, `view`, `lineage`, `feed` | 104 | 9 | 3.7k | **Moves**: queries are generated by the shared logic and lowered by Weft |
| 6. Audits | `group-audit-reader`, `load-audit-*`, `audit-reader-accumulation` | 13 | 0 | 1.6k | **Moves**. Audit queries come from the shared logic; the checks are pure Rust (ADR-014 already uses Weft's `check_storage_facts`) |
| 7. Entry points and privileges | `person-entrypoints`, `managed-grants`, `ownership` | 58 | 0 | 0.6k | **Re-scoped (D13).** The person wrappers (class P) are narrowed to module isolation and read disclosure. The privilege boundary is not only here: see below |

So **at most** about 440 of 530 functions (file classes 3 to 6, 18k of 21k
lines) are logic that moves. The release baseline has 530 routines; the 532 of
earlier drafts was a text count. That is an upper bound: 31 triggers sit in
file class 4 files and 9 in file class 5 files, and the functions they reach stay until stage 0 has the
trigger call closure. What stays in the database is the layout, the enforcement
triggers with their trigger functions, constraints, privileges, and the
routines that D13 keeps.

**The privilege boundary runs through the logic.** The release baseline has
**252 routines declared `SECURITY DEFINER`**, plus **36** in the security
bootstrap that this file-class table does not cover. Most of the 252 sit in files
classed as logic, for example `graph-copy`, `operations`, `groups`, `imports`,
`graph`, `feed` and `query`, not only in `person-entrypoints.sql`. Module roles
reach the tables only through these routines (ADR-011 D8). D13 records the
owner's per-class ruling.

Counting rules differ: a line-start count finds 57 `CREATE TRIGGER`
statements, other patterns find 62 or 63, and table counts vary in the same
way. Stage 0 publishes the counting rule (a catalog query on an installed
database) together with the inventory.

**Python package**, classified by module name (approximate; the
module-by-module list is stage 0 work):

| Class | Modules | Lines | Disposition |
|---|---|---|---|
| Driver, session, transaction custody, processes | 22 (for example `psycopg_host`, `_native_transactions`, `_host_session`, `_native_result_custody`) | 5.9k | **Stays**: this is the Python I/O host, trimmed to D2 |
| Public API facade, errors, utilities | 39 | 4.5k | **Stays**, reduced to the platform API over the shared logic |
| UMF semantics: values, keys, records, temporal, preparation, wire formats | 48 | 6.9k | **Moves** to UMF. PR 136's Python UMFK1 codec is deleted once UMF's Python interface exposes key tuples |
| Write planning and operations: groups, imports, actions, arbitration, graph, bulk | 38 | 9.3k | **Moves** |
| Installation, migration, catalog runtime | 29 | 6.0k | **Moves**. The host only runs the statements |
| Security and access | 37 | 5.2k | **Moves**. Policy evaluation is UMF's `umf.security`; grants become statements from the shared logic |
| Query and read shaping | 15 | 2.7k | **Moves** |

The end state of the Python package is the I/O host and the API: roughly 5k to
10k lines, down from 41k.

### D5. What each host keeps

| Host | Package | Driver | Keeps |
|---|---|---|---|
| Python | `umf-truss` (`packages/python`) | psycopg 3 | The I/O of D2 and the Python API. It ships the current logic until each operation family moves (plan, stage 3) |
| TypeScript | `@documentdrivendx/truss` (`hosts/typescript`) | `pg` on Node 22 or later; `Bun.sql` on Bun | The I/O of D2 and a TypeScript API over UMF's WebAssembly interface |
| Go | `truss` Go module (`hosts/go`) | `pgx` v5 | The I/O of D2 and a Go API over UMF's cgo interface (D11) |
| Rust | `truss` crate and CLI (`hosts/rust`) | `tokio-postgres` | The I/O of D2 and the CLI over the crates |

Every host exposes the same operation set (CONTRACT-015) with platform-idiomatic
names, and the same host CLI. A host passes statements and rows between the
operation's fixed functions unchanged. Code in a host that another host would also need is logic,
and moves.

**Existing TypeScript and Bun code.**

- `packages/umf-bun`: deleted. UMF's TypeScript interface is WebAssembly.
- `packages/postgresql`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling`, `browser`:
  deleted. They are logic or experiments that the shared logic replaces.
- `packages/pg-runtime` (the `pg` text-result adapter): kept only if the
  TypeScript host uses it as its driver adapter. Otherwise deleted.
- `hosts/typescript`: kept and rebuilt on UMF's WebAssembly interface.

**Order of the hosts, by need.** Python first: it ships. Rust next: it needs no
binding work, and it is the natural reference for running fixtures. Go when
UMF's C ABI exists (D11). TypeScript on demand, because neither TypeScript nor
Rust has a named consumer.

### D6. Identical behaviour: shared fixtures through every host

- **One fixture format and fixture runner, from the UMF core.** UMF ADR-010
  decision 4 defines one fixture format, one data-driven fixture runner and one
  comparison
  function in the core. Database cases use the same format and are run by the
  host. Truss uses these rather than defining its own, including for the
  canonical dump comparison.
- **Contract fixtures.** Pure fixtures (no database) live with the storage
  contracts in UMF's workspace and pass in UMF's CI. Database-backed fixtures
  hold a setup, an operation, the expected outcome and the expected canonical
  database state, and cite a contract clause. Each host runs them through its
  public interface on every PostgreSQL version it claims (ADR-012), using the
  core's fixture runner and comparison. This extends CONTRACT-015's parity check from
  `installation.inspect` to all operations.
- **Upstream fixtures.** UMF's and Weft's own fixtures run through each
  interface (native wheel, WebAssembly, C ABI, crates). This is how an
  interface that differs from the core is caught.
- **A support claim** names the host, its version, the driver, the logic's
  contract versions (D9) and the PostgreSQL version. Fixture-set digests belong
  in the support claim, not in the database.

### D7. No JavaScript in the Python product, and a real gate

- The `umf-truss` wheel and its extras depend on no JavaScript engine, and they
  do not start or look up Node, Bun or Deno. `test_no_javascript_engine.py` and
  the `quickstart` job's package closure check (D13) enforce it (both merged with
  PR 136).
- **The CI `python` job must run without Bun or Node.** Today it installs Bun
  and runs on a GitHub-hosted image that ships Node, so it does not show that the
  Python product works without them. Draft PR 153 removes the Bun setup, removes
  the JavaScript runtimes from `PATH`, and fails if any remain. In a local run
  without Bun or Node, the only fast-subset test that needed Bun was the
  canonical wire tree parity check. Its expected outputs are now fixture data.
- The TypeScript host has its own tooling (Node, Bun) and is never a
  dependency of the Python product.

### D8. One writer logic per database

A database is written by one version of the shared logic, named by its
contract versions in the installation marker (D9). Hosts in any language may
write as long as their logic reports the same contract versions, because they
run the same logic. A host whose logic reports different versions refuses to
write. Concurrent writing transactions are still serialized by the writer
exclusion trigger (D10). During migration, the Python host's in-database logic
and the shared logic are not mixed on one database: each operation family
switches over in one release, with a layout migration where the stored form
changes.

### D9. Version skew: contract versions, refused on mismatch

- The shared logic reports its own contract versions through one operation:
  the Truss storage contract version, the UMFK1 contract version, the record
  evaluation contract version and the CONTRACT-010 wire version. UMF provides
  that operation in every interface.
- The installation marker records those versions when the layout is installed
  or migrated.
- A host compares them when it attaches. On a mismatch it refuses writes with
  `LOGIC_CONTRACT_SKEW` and allows reads.
- A contract version changes only with a layout migration, which rewrites
  stored keys if their encoding changed.

Fixture or vector digests are not stored in the database. A new upstream
fixture must not force a migration on every database.

### D10. What the database still enforces

What must survive a faulty or skewed host stays in the layout, as constraints
and enforcement triggers that Truss specifies:

| Family | Triggers (examples) | Enforces |
|---|---|---|
| Append-only records | `runtime_journal_immutable`, `runtime_object_transition_immutable`, `runtime_edge_transition_immutable`, `runtime_key_reservation_immutable`, `runtime_migration_immutable` and the `*_no_truncate` triggers | History, reservations, receipts and catalog sources cannot be changed or deleted |
| Writer exclusion and copy guard | `runtime_graph_write_exclusion`, `runtime_copy_guard`, `runtime_copy_setting` | One graph writer at a time. Bulk copy state (ADR-014) |
| Commit-time completeness | `runtime_object_changed_commit`, `runtime_edge_commit`, `runtime_object_transition_commit`, `catalog_completion` | A changed object or edge has its transition and journal rows at commit (CONTRACT-002) |
| Feed capture | `runtime_feed_object_reservation`, `runtime_feed_edge_reservation`, `runtime_capture_feed_configuration` | Feed reservations are written whoever writes |
| Constraints | primary, unique (including `object_key`) and foreign keys, typed edge endpoints (ADR-002) | Identity and referential integrity |

What moves out of the database: value validation and rendering, and key
derivation (D15). For those, the AGENTS.md enforcement report changes from
"database" to "engine" (the shared logic, the same in every host), with
ADR-014's audit checking stored rows afterwards. A wrong key or an invalid value
written by a faulty host is then caught by the audit, not at write time. The
unique constraint on `object_key` still refuses duplicate keys. Stage 0 counts
which functions the triggers reach, and lists the trigger functions in
file classes 4 and 5 that stay.

### D11. Go

**What the Go host does today** (`hosts/go`):

- It installs a copy of Python's `_catalog_runtime`, staged by
  `scripts/build-go-runtime.py`.
- It does no UMF validation at run time. Python prepares its catalogs ahead of
  time (`scripts/build-go-catalog.py`).
- Its graph operations and `installation.inspect` run as Weft compile/check
  pairs, with Weft as WebAssembly under wazero (Weft `bindings/go` v0.4.62).
- Its experimental bulk path reaches UMF's `umf-prepared-wasm` through about
  560 lines of Truss-written wrapper (`hosts/go/umf.go`).

**Owner decision:** the Go interface uses cgo over a C ABI to the native Rust
core, as a static library, with JSON in and JSON out. WebAssembly is for the
TypeScript interface only. A WebAssembly runtime inside Go and a separate
service were considered and rejected.

| Consequence | Plan |
|---|---|
| A static library for each platform | UMF's release CI builds linux/amd64, linux/arm64 and darwin/arm64 first. It adds darwin/amd64 and windows/amd64 when a consumer needs them. Per-platform `#cgo` directives select the library, which is pinned by SHA-256 |
| Go users need `CGO_ENABLED=1` and a C linker | Stated in the Go module's README. ADR-013's "nothing to install" becomes "a C toolchain and nothing else" |
| Cross-compiling needs a C cross toolchain | One documented cross toolchain (for example `zig cc`) in CI and in the README. Only platforms CI builds are released |
| CI matrix | Truss's Go job runs on every released platform with `CGO_ENABLED=1` |
| Library size against `scripts/size-guard.sh` and the Go module proxy | Libraries are never committed to main. They go on detached release commits (as in ADR-013 D3) or are fetched by digest |
| Two Rust static libraries in one binary can clash on symbols | One library carries the shared logic with Weft linked inside it, so a Go program links one Rust library |

Until UMF's Go interface exists, the Go host is held as it is. It is labelled
"derived from `umf-truss` X.Y.Z, experimental", with the exact Python release.
It keeps its copy of the routines and does not follow Python past the stage
that removes in-database key derivation. Its database is therefore not
interchangeable with a Python-written one after that stage. When the interface
exists, Go moves to it in one change. That change deletes
`scripts/build-go-runtime.py`'s copy, `hosts/go/umf.go`, wazero and the
Python-prepared catalog together.

### D12. Migration and acceptance edits

The Python package stays the shipping path throughout. Its internals move to
the shared logic one operation family at a time, behind unchanged public names,
gated by a differential run of the old path against the new one. The
[plan](../shared-rust-logic-plan.md) gives the stages.

Edits made when this ADR is accepted:

- AGENTS.md: "Boundaries" becomes "UMF owns metadata semantics, SQL generation
  and all logic, in Rust, including Truss's storage access logic in its own
  crate. Weft owns generic logical SQL lowering. Truss owns the host contracts,
  the database-backed fixture runs and minimal native I/O hosts." The sentence
  "Truss consumes UMF and never defines UMF semantics" becomes "Truss consumes
  UMF; Truss storage semantics are specified and implemented in UMF's
  workspace." Also "Decisions in force" (ADR-001, ADR-003, ADR-010, ADR-015).
  The closure rule keeps its meaning and is renamed "routine closure check",
  with the scope D13 gives it.
- ADR-010: superseded. ADR-001: a "Superseded by ADR-015" block. ADR-003: its
  ADR-010 block points here; its 2026-10-17 and 2026-10-15 amendments are marked
  as amended. ADR-011: D8 stays; its routine closure check is re-scoped (D13).
  ADR-008 is not amended. CONTRACT-016 and FEAT-009: the module-role semantics
  of D13, including that membership, not the ability to act as the role,
  decides enrolment. ADR-013 (D11).
- `architecture.md`, PRD FR-57 and the language constraint, `hosts/README.md`,
  and CONTRACT-015 (the host table, the thinness check and the parity scope).

UMF ADR-010, which records the Truss storage crate (D3), is merged (UMF PR 354,
at `3e618b59`). UMF PR 405 marked UMF ADR-010 and SD-039 accepted, and the
D12 edits have landed, so this ADR is accepted. UMF SD-039 (UMF PR 403) is the Go
interface design that D11 follows.
Stage 3 does not start until its prerequisites in the plan are met (D13). It
also relies on two proposed ADRs. It needs ADR-014's audit (Part B gate G1)
accepted before value validation leaves the database, and ADR-013's Go module
shape, as amended by D11, before Go moves to cgo.

### D13. Privileges: keep and re-scope per class (owner ruling, 2026-12-23)

The owner ruled after reading the threat model in draft PR 154
(`security-definer-threat-model.md`). The ruling **keeps and re-scopes**; it
repeals nothing. **ADR-011 D8 stays in force. ADR-008 is not amended.**

**Counts.** The release baseline has **252 routines declared `SECURITY
DEFINER`**. The earlier figure of 256 was a text count that included comments.
On top of those, the security bootstrap (`_security_bootstrap/*.sql`) has **36
definer routines** that were outside that count. The threat model groups them
by privilege role:

| Class | Routines | Ruling |
|---|---|---|
| T. Trigger functions | 13 definers | **Keep.** They keep private tables private whoever does the triggering write |
| R. Registrar and administrator entry points | 12 | **Keep**, as a small fixed set. The shared logic computes a catalog revision; a definer entry point applies it and checks the registrar |
| F. Feed custody entry points | 11 | **Keep.** Custody is a boundary between consumers |
| B. Security bootstrap | 36 | **Keep until stage 0 classifies them.** Each is then ruled as T, R, F or H |
| H. Owner-only internal helpers | 57 | **No change.** The definer flag has no effect, because only the owner calls them. They are deleted with their family (plan, stage 5) |
| P. Person wrappers and M. module originals | 81 and 144 | **Narrow the database boundary to module isolation and read disclosure.** A module writer must not write another module, and a reader must not read a module it is not enrolled in, even over direct SQL. Integrity within a module (correct keys and values) belongs to the shared logic and the V6 audit, not to the database or the host |
| I. Isolation predicates (new) | a small fixed set | **Keep.** Owner-owned `SECURITY DEFINER` functions that the policies call to test module enrolment. They are pinned and covered by the routine closure check |

How P and M are narrowed is designed and measured before L2 (plan, family LP).
L2 is the first family that issues statements from the host. L0 and L1 do not
need the boundary. The threat model's candidate is generic row-level security
policies: one per layout table, not one per type, so they stay within ADR-002.
They are keyed through `type_def.module` to `module_access` and the session's
role memberships.

PostgreSQL evaluates a policy with the privileges of the user running the
query. Granting module roles `SELECT` on `module_access` would disclose every
module's roles. So the policies call the class I predicate functions instead.

The privileges:

- Module roles get no `UPDATE`, `DELETE` or `TRUNCATE` on catalog, journal,
  custody or feed tables.
- A writer may `INSERT` journal and transition rows under the same module
  policy (`WITH CHECK`). The D10 triggers already keep those rows append-only.
- A reader may `SELECT` catalog, journal and transition rows under the same
  module policy.
- Custody and feed tables stay owner-only, behind classes F and T.
- Journal and transition rows are generated by the shared logic and written by
  the host. No new trigger writes them.

The definer flag stays wherever the design keeps an entry point.

So D1's exception covers more than the D10 trigger functions. What stays in the
database as SQL is:

- the T, R, F and B routines;
- the class I predicates;
- the policies.

All of it is generated or shipped by the shared logic (D3). The decisions made
inside these routines stay minimal: identity, enrolment and custody checks.

**Two different closure checks.** This ADR uses two names so they are not
confused:

- **Routine closure check:** ADR-011 D8 and the AGENTS.md rule that a write path
  is exposed only after it passes in CI. It compares routine bodies, owners,
  definer flags, pinned paths, `EXECUTE` ACLs, and the absence of table
  privileges for module roles. Under this ruling it is **kept and re-scoped** to
  the routines and privileges that survive: T, R, F, B, I, and the policies and
  grants of the narrowed P and M boundary. It covers every surviving definer,
  not only the graph interface's. Its "no table privileges for module
  roles" condition becomes "only the data-table privileges and policies that
  the boundary design allows". It names `truss.graph_bulk_load` as part of the
  closure.
- **Package closure check:** the `quickstart` job's check that the installed
  wheel's dependency closure contains no JavaScript or WebAssembly engine (D7,
  V1).

Stage 3's obligations from the threat model are in the plan, under "Stage 3
prerequisites".

### D14. One host runner per language (owner ruling, 2026-12-23)

The Truss Python host and UMF's host-side table engine (UMF ADR-010 open
question 2) are **the same host runner**. A host runner is not the core's
fixture runner (D6). It runs statement programs under
the caller's transaction, calls the core's pure functions in contract order, and
passes native failures to the core's classifier. There is one host runner per
language. The Truss hosts of D5 are those host runners, not a second I/O layer
beside UMF's. Their home repository follows UMF's answer to its open question
2. Its contract is CONTRACT-007 and CONTRACT-015.

### D15. Write keys are derived by the shared logic (owner ruling, 2026-12-23)

The shared logic derives ordinary write keys (UMFK1 bytes) from values the host
has just read under lock, inside the same transaction. This amends ADR-003's
2026-10-15 amendment, which required PostgreSQL to derive them. The in-database
encoder (`keys.sql`, `key-derivation.sql`, `key-read.sql`) and PR 136's Python
codec are deleted when family L5 completes. The ordinary and bulk paths call the
same UMF operation, and the unique constraint on `object_key` stays (D10).
UMF-generated PL/pgSQL, which would keep write-time enforcement at the cost of a
second encoder in SQL, was considered and rejected.

### D16. Go is held until UMF's Go interface exists (owner ruling, 2026-12-23)

The Go host is held as D11 describes. The copied routines are not ported
forward. Go moves to cgo in one change once UMF's Go interface exists.

### D17. The Python host migrates one family at a time (owner ruling, 2026-12-23)

The Python host keeps shipping the in-database logic while it migrates. One
operation family moves per release, behind unchanged public names, with an
old-versus-new differential gate. The two paths are never mixed on one database
(D8).

### D18. Set-based statements, held to ADR-014's bar (owner ruling, 2026-12-23)

Each of an operation's fixed functions returns set-based statements that cover
the whole batch. Before each family switches, it is measured against today's
path, and ADR-014's 0.08 ms-per-document small-change budget is the bar. A
family that misses it keeps one generated set-based statement (reversal
condition 2).

The bar is read per document in grouped writes, against today's path (owner
ruling, 2026-12-25). A family's grouped writes of 10 and 100 documents must add
no more than 0.08 ms per document over today's path for the same group. A write
of one document is not held to 0.08 ms. Its added cost is a known cost of single
writes and is recorded with the family's measurement; LP's policies, for
example, add about 1 ms to a one-document write that takes about 20 ms today.

### D19. Node and Bun only for the TypeScript host (owner ruling, 2026-12-23)

Node and Bun may be used in this repository only by the TypeScript host, its
tests and its packaging. They are never on the Python product's build, test or
release path (V1). The root Bun workspace is removed once the TypeScript
packages in D5 are deleted.

### D20. Weft's graph module moves first, as family L0 (owner ruling, 2026-12-23)

Weft's `truss_graph` module and the Truss compile/check pairs move into the
Truss crate (D3) first, as plan family L0. They are existing sans-I/O Rust,
already reachable from Python, WebAssembly and Go, so the move proves the crate,
the dispatch and all three interfaces before any logic is rewritten. No new
Truss-specific operation is added to Weft.

## Why We Chose This

### Over ADR-010 (installed routines with thin hosts)

The installed routines and the Python package became the logic, and Go copies
it. The owner's rule puts all logic in shared Rust, so the database and the
hosts carry none.

### Over several independently written database layers (this ADR's earlier drafts)

The owner chose one logic, shared, with independent minimal I/O. That avoids
two or three copies of the storage protocol. Truss-specific logic also stays
out of Weft.

### Over Truss-specific operations in Weft

That is a shared Truss core under another name. Weft keeps generic lowering.

### Over a native Node addon for TypeScript

The owner's rule is WebAssembly for TypeScript. That keeps one TypeScript
build for Node and Bun.

## Consequences

**Positive**

- Identical behaviour across Python, TypeScript, Go and Rust, from one logic.
- The Python product has no JavaScript engine, Node or Bun, and the CI gate
  shows it.
- The database keeps only the layout, its enforcement triggers and
  privileges. About 440 installed functions and most of the Python package leave
  Truss.

**Negative**

- An error in the shared logic reaches every host. The fixtures and UMF's own
  tests are the only check. No independent implementation compares against it.
- Moving loops out of PL/pgSQL adds round trips between host and database (D18).
- UMF's WebAssembly interface has a measured first-load cost of about 6 s, which
  every TypeScript process pays once.
- Every Truss logic fix becomes a UMF release, in three interfaces.
- Module isolation and read disclosure stay in the database (D13), so the
  boundary needs a measured design before L2, and some SQL stays installed: the
  T, R, F and B routines and the isolation boundary.
- UMF's scope grows. Its releases gate every Truss operation family, in three
  interfaces (Python wheel, WebAssembly, C ABI) plus the crates.
- Value validation and key derivation are enforced by the engine plus the
  audit, not at write time by the database (D10).
- `umf-core` has no macOS x86_64 or Windows wheels yet, so the Python product's
  platform coverage is narrower.
- `query_current_*` returns `QueryUnavailable` until UMF ships a native
  `umf.security` evaluator.

## Validation

| ID | Check | Decides |
|---|---|---|
| V1 | The CI `python` job runs with no Bun and no Node on `PATH`, and the `quickstart` job's package closure check finds no JavaScript engine | D7 |
| V2 | Every host passes every database-backed contract fixture through its public interface, using the UMF core's fixture runner and comparison | D1, D6 |
| V3 | A host-thinness check finds no SQL text, planning, validation, decoding or SQLSTATE classification in host sources. Hosts call each operation's fixed functions in contract order (extends CONTRACT-015-AC7 to every host) | D1, D2, D5 |
| V4 | UMF's and Weft's fixtures pass through each interface Truss uses | D6 |
| V5 | A host whose logic reports different contract versions from the marker refuses writes with `LOGIC_CONTRACT_SKEW` | D8, D9 |
| V6 | Injected faults are refused by the enforcement triggers: a journal edit, a missing transition row, a second writer. A wrong key and an invalid value are caught by the audit, and only by it | D10 |
| V7 | Once the Go interface exists, Go builds with `CGO_ENABLED=1` on each released platform and links one Rust library | D11 |
| V8 | After each family moves, no Truss source outside the hosts' I/O implements that family | D4 |

## Conditions that would reverse or modify this decision

1. UMF declines to own the Truss storage logic. There is then no buildable way
   to keep one artifact per language (D3). This ADR needs a new decision.
2. An operation's fixed functions cost more round trips than the agreed budget
   (D18). Then that operation keeps one generated set-based statement, still
   with no logic in the host.
