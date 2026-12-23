---
ddx:
  id: ADR-015
  type: adr
  activity: design
  status: proposed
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
      kind: informed_by
    - id: ADR-013
      kind: amends
    - id: ADR-014
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: clean-room-implementations-plan
      kind: informed_by
---

# ADR-015: Truss is a specification with several clean-room database-layer implementations over UMF and Weft

| Field | Value |
|-------|-------|
| Status | **Proposed (draft for owner review)**. The owner stated the intent on 2026-12-23 and clarified it the same day: UMF and Weft have one Rust core with per-language interfaces, and consumers do not mix interfaces. D1 to D11 and the open questions below still need the owner's ruling |
| Date | 2026-12-23 |
| Decider | Project owner |
| Drafted by | Claude Code agent |
| Supersedes | [ADR-010](ADR-010-thin-hosts-over-weft.md) in full and the remaining decisions of [ADR-001](ADR-001-language-and-portable-core.md), once accepted |
| Amends | [ADR-003](ADR-003-conforming-implementations-and-shared-contracts.md): its 2026-10-17 Bun-free amendment (no embedded engine), its 2026-10-15 key-derivation amendment (Q2) and its "Amended by ADR-010" block. [ADR-013](ADR-013-embedded-go-library.md): the status of the Go runtime copy (D3), and Go reaching UMF and Weft through cgo over a C ABI instead of WebAssembly (D11). AGENTS.md: the SQL-lowering boundary (D4) |
| Plan | [clean-room-implementations-plan.md](../clean-room-implementations-plan.md) |

## Problem

ADR-010 (accepted 2026-12-03) made Truss one set of installed SQL and PL/pgSQL
routines, with thin per-platform hosts over Weft. The owner has now stated a
different intent:

1. Truss has **several clean-room implementations of the database layer**.
2. Truss relies on **UMF and Weft** for complex domain code. Each has one
   Rust core with per-language interfaces. Python uses the Python interface
   (native Rust binaries: `umf-core`, `umf-weft`). Bun and Node use the
   TypeScript interface (WebAssembly binaries). Each consumer uses only its own
   language's interface. UMF has no separate hand-written TypeScript
   implementation.
3. The first consumer's backend is Python only, with locked modules. It uses
   Truss **through the Python implementation only** and never runs Node or a
   JavaScript engine. So the Python product has no JavaScript engine and no
   Node. Truss's TypeScript implementation is for other consumers. That
   consumer never runs it.

Since 2026-10-17 the shipped wheel has depended on `mini-racer`, an embedded V8
engine. It ran UMF's JavaScript validator on every `prepare_catalog` call,
computed UMFK1 key receipts, and evaluated `umf.security` policy for current
queries. ADR-003's Bun-free amendment explicitly allowed that engine. Draft
PR 136 removes it. This ADR records the decision that PR 136 is a step toward.

### Why ADR-010 chose one SQL layer and thin hosts

ADR-010 wanted four hosts (Rust CLI, Python, TypeScript, Go) without making
Truss a shared library. It rejected "a full independent implementation per
host" because the semantic code would be written four times: the Python
package alone was 36k lines. Its plan was:

- installed routines are the one implementation of storage behaviour;
- Weft absorbs all other shared computation: UMF admission, group and import
  planning, value transport, and decoding of row images and receipts;
- hosts hold only a driver adapter, transaction custody and an API.

### What happened instead

Measured on main at `9f708c9f7`:

| Part | Size | State |
|---|---|---|
| Installed routines (`packages/python/src/truss/_catalog_runtime`, 80 files) | about 23k lines of SQL | The only implementation of storage behaviour. Includes the UMFK1 encoder (`keys.sql`, `key-derivation.sql`, `key-read.sql`) and value validation and rendering |
| Python package (`packages/python/src`) | about 43k lines of Python | Still thick: group and import planning, value codecs, row images and JSON acceptance parsers are hand-written |
| Go host (`hosts/go`) | about 12k lines of Go | Embeds a **copy** of the Python package's SQL (`scripts/build-go-runtime.py`) |
| Rust host (`hosts/rust`) | about 230 lines | Thin, as ADR-010 intended |
| TypeScript host (`hosts/typescript`) | about 150 lines of source, about 320 with its CLI and Weft loader | Thin, runs on Node with `weft-wasm` |
| TypeScript packages (`packages/postgresql`, `pg-runtime`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling`, `browser`, `umf-bun`) | about 32k lines | Experimental. Need Bun. `umf-bun` runs pinned bundles of UMF's JavaScript under Bun |

Weft did not absorb planning or decoding. The routines are a single
implementation, so nothing independently checks them: an error in a routine
reaches every host, and the Go copy repeats it. The only check that runs on
all hosts is the CONTRACT-015 parity slice, which covers `installation.inspect`.

### What the owner's intent changes

| ADR-010 | This ADR |
|---|---|
| One implementation of storage behaviour (installed routines) | Three counted clean-room implementations (Python, Rust, TypeScript under the recommended reading of Q1), checked against each other |
| Hosts hold no SQL | Each implementation writes its own write SQL and private routines from the specification. Read SQL still comes from Weft (D1, D4) |
| Weft owns Truss planning and SQL lowering | Weft owns read lowering and returns write plans as data. Each implementation lowers write plans itself (D4) |
| Hosts never call UMF directly | Implementations call UMF and Weft directly, each through its own language's interface: native binaries from Python, crates from Rust, WebAssembly from TypeScript. No mixing |
| One UMF and Weft pin through Weft | Each implementation has its own pins. The database records the profiles they must agree on (D9) |
| An embedded V8 engine is acceptable (ADR-003 amendment) | No JavaScript engine, Node or Bun in the Python product (D7) |

## Decision

### D1. Truss is a specification; implementations are separate products

Truss consists of:

1. **The specification.** CONTRACT-001 to CONTRACT-016, the JSON schemas and
   ADRs they cite, and the **normative layout**: the DDL for the tables,
   constraints, indexes and enforcement triggers (D10) that every
   implementation installs or verifies byte for byte. The database is where
   implementations exchange data, so they all share one layout.
2. **The conformance vectors.** Language-neutral data. Each vector holds a
   setup, an operation, the expected outcome and the expected canonical
   database state, and cites the contract clause it tests (D5).
3. **Implementations.** Each realizes the independent layers in the table
   below. It shares no code with another implementation (D2).

Which layers are independent. "Shared spec" means one artifact in the
specification that every implementation installs or reads. "Upstream interface"
means a UMF or Weft operation reached through that language's own interface.
UMF and Weft each have one Rust core with per-language interfaces: native Rust
binaries for Python, WebAssembly binaries for TypeScript (Bun or Node), crates
for Rust, and a C ABI static library through cgo for Go (D11). A consumer uses only its own language's interface and never mixes
them. "Independent" means each counted implementation writes it from the
specification. The TypeScript column shows the recommended reading of Q1.

| Layer | Python | Rust | TypeScript (Q1) | Class |
|---|---|---|---|---|
| Layout DDL, constraints, indexes | spec | spec | spec | Shared spec |
| Enforcement triggers in the layout (D10) | spec | spec | spec | Shared spec |
| Read SQL (query, graph, installation compile/check pairs) | Weft Python interface | Weft crates | Weft TypeScript interface | Upstream interface over one Weft core |
| Write planning (normalization, alias resolution, order, lock sets) | Weft Python interface | Weft crates | Weft TypeScript interface | Upstream interface over one Weft core |
| Exact value transport codec (CONTRACT-010) | Weft Python interface | Weft crates | Weft TypeScript interface | Upstream interface over one Weft core |
| UMF document admission, value validation, key tuples | UMF Python interface (`umf-core`) | UMF crates | UMF TypeScript interface | Upstream interface over one UMF core |
| Write SQL: lowering plans to statements, private routines | own | own | own | Independent |
| Journal, feed and history rows that triggers do not write | own | own | own | Independent |
| Install, verify, migrate | own | own | own | Independent, to the shared layout |
| Statement sequencing, savepoints, locking, error mapping | own | own | own | Independent |
| Row decoding into result shapes | own | own | own | Independent |
| Driver adapter, caller-transaction custody, public API and CLI | psycopg | `tokio-postgres` | `pg` / `Bun.sql` | Independent, per platform |

So Truss's independence covers the storage protocol: installing the layout,
statement sequencing and locking, lowering write plans, writing journal and
feed rows, decoding, and the platform layer. Read compilation, write planning,
value codecs and all UMF semantics are UMF and Weft interfaces over one Rust
core each. They are common-mode: an error in a UMF or Weft core reaches every
implementation, whatever interface it uses. The owner accepts this boundary
knowingly or changes it (Q6).

No implementation is the reference from now on. If implementations disagree,
the specification decides. If the specification does not decide, the
specification owner amends it and adds a vector (D6).

### D2. What "clean-room implementation" means

An implementation is clean-room when all of the following hold:

- **Inputs.** Its implementers work only from the specification, the
  conformance vectors, the public APIs and documentation of UMF, Weft and
  PostgreSQL, and its own source.
- **No copying.** No source, SQL, generated artifact, test or fixture is
  copied, translated, transpiled or generated from another implementation.
  That includes copies made by a build script: the Go runtime copy made by
  `scripts/build-go-runtime.py` does not qualify.
- **Separate authorship.** A person or agent session that wrote part of one
  implementation does not write the same part of another. Agent sessions that
  implement one implementation get a checkout that leaves out the other
  implementations' directories.
- **Evidence.** Each implementation keeps a provenance record. It lists its
  implementers by role, the inputs they used, and the result of a mechanical
  similarity check against the other implementations. A PR fails if it imports
  across implementation directories or if its SQL or code is near-identical to
  another implementation's.

The only shared artifacts are the specification artifacts: the normative layout
DDL with its enforcement triggers, the JSON schemas and the vectors. The
procedure is internal and is backed by the evidence above. It is not a legal
clean-room claim. All implementations are authored in one organization and one
repository.

**Python is grandfathered.** The specification and vectors are extracted after
Python exists, and the normative layout is taken out of Python's
`_catalog_runtime`. Python is therefore not clean-room with respect to the
specification. It is the incumbent the specification was written down from.
The clean-room property is measured for Rust and TypeScript, against Python
and against each other. To limit how much of Python's behaviour leaks into the
specification, vectors are written from the contracts and reviewed by someone
other than the Python implementer (plan, stage 2).

### D3. The implementations

| Implementation | Language and package | Driver | UMF and Weft interface | Status |
|---|---|---|---|---|
| **Python** | `umf-truss` (`packages/python`) | psycopg 3 | Python interfaces (native Rust binaries: `umf-core`, `umf-weft`) | Counted. The shipped product and the first consumer's only path. Grandfathered (D2). Its installed routines become its private routines |
| **Rust** | `truss` crate and CLI (new directory) | `tokio-postgres` | UMF and Weft crates | Counted. Written clean-room |
| **TypeScript** | `@documentdrivendx/truss` (`hosts/typescript`, grown into the implementation) | `pg` on Node 22 or later; `Bun.sql` on Bun | TypeScript interfaces (WebAssembly binaries; `weft-wasm` today) | Counted, under the recommended reading of Q1. Written clean-room. Never part of the Python product |
| **Go** | `truss` Go module (`hosts/go`) | `pgx` v5 | Today Weft as WebAssembly (ADR-013). Target: UMF's and Weft's Go interfaces through cgo (D11) | Not counted. Experimental and derived from Python (below, Q4) |

**The TypeScript question.** The owner has settled that UMF and Weft reach
TypeScript through their TypeScript (WebAssembly) interfaces, and that a
TypeScript consumer does not use another language's interface. The owner has
not settled whether Truss's TypeScript database layer is a separate clean-room
implementation, or a TypeScript interface over a Truss Rust core compiled to
WebAssembly. My reading is the first: a counted clean-room TypeScript
implementation that calls UMF's and Weft's TypeScript interfaces. That is what
the owner's statement that "its TypeScript implementation uses the TypeScript
(WebAssembly) interface" presupposes. The second reading would put UMF and Weft
inside a Truss WebAssembly build as Rust crates, so the TypeScript product
would not use their TypeScript interfaces, and it would add no independent
check. Q1 asks the owner to decide.

There are three counted implementations: Python, Rust and TypeScript. Two is the
smallest number that gives an independent check. With three, a 2-against-1
disagreement points at the likely fault quickly. The specification still
decides.

**Existing code.**

- *Rust.* The current `hosts/rust` (about 230 lines) was written with the
  Python package and Weft in view, so it is not kept. The Rust implementation
  starts in a new directory. `hosts/rust` stays until the new CLI passes the
  CONTRACT-015 parity slice, and is then removed.
- *TypeScript host (`hosts/typescript`).* Kept as the starting point: its
  driver adapter, custody and CLI shape (about 150 lines of source). Its
  `weft-wasm` loader becomes the use of Weft's published TypeScript interface.
  The storage protocol is new code, written clean-room.
- *`packages/pg-runtime`* (the `pg` text-result adapter). Kept as a candidate
  driver adapter if a provenance review (D2) shows it was written from the
  contracts. It predates the Python package (2026-10-08).
- *`packages/tooling`* (the CONTRACT-008 layout migration planner). Kept as a
  candidate on the same condition.
- *The rest of the TypeScript portable core and experimental packages*
  (`packages/postgresql`, `weft`, `weft-bun`, `weft-pg-probe`, `browser`).
  Retired: frozen, then removed. They stay in git history. `postgresql` is an
  inert assembly with no native capability. `weft` and `weft-bun` wrap Weft in
  Truss code, which Weft's own TypeScript interface replaces. `weft-pg-probe` is
  a protocol experiment. `browser` is a prototype that refuses to build. ADR-001's
  remaining decisions are superseded on acceptance.
- *`packages/umf-bun`.* Deleted. It is a Truss-built loader that runs pinned
  bundles of UMF's old JavaScript under Bun. It is not a database-layer
  implementation and not UMF's TypeScript interface. The TypeScript
  implementation depends on UMF's published TypeScript (WebAssembly) interface
  instead.
- *Go.* Not counted while it copies Python's SQL. Once Python's routines become
  private (Q3) and stage 3 of the plan rewrites them, that copy follows a
  private schema nothing promises to keep stable. Its label is therefore
  "derived from `umf-truss` X.Y.Z", naming the exact Python release it was
  copied from, and its release notes say it is experimental (Q4).

An implementation may install private routines. They go in its own schema
(Q3) and are recorded in its installation marker. Another implementation never
calls them. The layout stays in the `truss` schema (ADR-011).

### D4. UMF and Weft own the domain code; implementations own the storage protocol

Domain semantics move upstream. Truss does not reimplement them in Python,
Rust, TypeScript, SQL or Go. Each implementation reaches them through its own
language's interface (Python through native binaries, Rust through crates,
TypeScript through WebAssembly) and never through another language's:

| Today in Truss | Moves to | Notes |
|---|---|---|
| UMFK1 key tuples: the Python codec added by PR 136 from UMF CONTRACT-040; `keys.sql`, `key-derivation.sql`, `key-read.sql` | UMF's key-tuple operation | Where keys are derived is Q2. AGENTS.md: UMF owns metadata semantics and SQL generation. Truss's Python codec stays until UMF exposes the operation in its Python interface, held to UMF's vectors |
| UMF document admission and validation (UMF 0.10 core, `umf.ddd`) | UMF (`read_json_value`, `validate_document`, `execute_adapter`) | Python done in PR 136 |
| Value validation and rendering (`valid_property_value`, `canonical_authored_object_cell` and related routines) | UMF record evaluation (prepared evaluator, ADR-014) | ADR-014 Part B gates G1 to G4 still apply |
| Row images: stored JSONB property maps to and from UMF records | A UMF record codec if UMF provides one, otherwise Weft | Q5 |
| Exact value codecs (CONTRACT-010 transport) | Weft, as a Truss backend operation | A Truss wire format, so Weft's Truss backend, not UMF |
| Group and import planning | Weft, as a pure operation returning a **logical plan as data** | Each implementation lowers the plan to its own SQL |
| JSON parsers for Truss-owned envelopes | The specification's JSON Schemas, checked by a standard validator | No hand-written parsers |
| Query, graph and installation compile/check pairs | Weft (unchanged) | |
| `umf.security` policy evaluation for `query_current_*` | A native UMF evaluator, once shipped. Until then `QueryUnavailable('compiler')` | PR 136 |

Every operation in this table must be available in all three of UMF's or
Weft's interfaces (Python, Rust, TypeScript) before the implementations can
use it. The upstream requests in the plan ask for all three.

**SQL-lowering boundary.** AGENTS.md says "UMF owns metadata semantics and
SQL generation, Weft owns logical SQL lowering, Truss owns their composition".
This ADR amends that for writes. Weft keeps logical SQL lowering for reads and
installation checks. For writes, Weft returns a logical plan as data, and each
implementation lowers it to SQL. If Weft also lowered writes, every
implementation would run the same write SQL, and the independent part would
shrink to statement sequencing and decoding. On acceptance, the AGENTS.md
"Boundaries" sentence reads: "UMF owns metadata semantics and SQL generation.
Weft owns read lowering and write planning. Each Truss implementation lowers
write plans and owns their composition."

What remains in each implementation is the **storage protocol**: installing and
verifying the layout, migrations, statement sequencing, savepoints and locking
(ADR-002, ADR-008, CONTRACT-007), write lowering, journal and feed rows that no
trigger writes, catalog revision steps, row decoding, and the public API.

### D5. How implementations are checked against each other

1. **Conformance vectors.** Each counted implementation runs every vector for
   each operation it advertises, on every PostgreSQL version it claims
   (ADR-012). Go runs them too. A support claim names the implementation, its
   version, the driver, the UMF and Weft interface versions, the profiles of
   D9, the PostgreSQL version and the vector-set digest.
2. **Differential tests.** A generator builds operation sequences from UMF
   models: valid, invalid and boundary values, every value family, key
   collisions, concurrent writers. Each implementation runs the sequence on a
   fresh database. The tests compare outcomes and a canonical dump of the
   layout tables pairwise. Implementation-private schemas are excluded from the
   dump.
3. **Interchange.** On one database, each implementation writes and every other
   reads, for all six ordered pairs. This covers the journal, the feed and the
   history envelopes (ADR-007).
4. **Upstream vectors.** UMF's and Weft's own vectors, for example UMF
   CONTRACT-040 for UMFK1, run against each implementation's interface: Python
   binaries, crates and WebAssembly. A pin change that alters behaviour, or a
   difference between two interfaces of the same core, fails in Truss CI.

A disagreement fails CI. It is resolved by a specification change and a new
vector, never by changing one implementation to copy another.

### D6. Who owns the specification

The **specification owner** role owns the contracts, the normative layout and
its enforcement triggers, and the vectors. The project owner decides between
proposals. Implementation owners propose vectors and specification changes. The
specification owner reviews them and does not merge a change that only one
implementation can meet. A vector cites a contract clause, and a contract
clause that claims behaviour has at least one vector. For any given part, the
specification owner should not also implement it (Q7).

### D7. JavaScript and the Python product

- **Python run time.** The `umf-truss` wheel and its extras depend on no
  JavaScript engine (`mini-racer`, PyMiniRacer, QuickJS or similar). They do not
  start or look up Node, Bun or Deno. Run-time checks: PR 136's
  `test_no_javascript_engine.py` and the fresh-venv dependency closure check.
  These checks cover the Python product's closure only. They do not cover the
  TypeScript implementation's own tooling.
- **Python build and test.** Building the wheel, running the Python tests and
  running `examples/quickstart.py` need no Node or Bun. A CI job checks this on
  a runner with neither on `PATH`.
- **The TypeScript implementation** is its own product with its own tooling:
  Node and Bun, `bun test`, and the npm package. It is never a dependency of
  the Python product, and the first consumer never runs it.
- **Repository tooling.** Node and Bun stay in the repository for the
  TypeScript implementation (Q8). Generators that write into the Python wheel
  (`scripts/build-python-*.ts`) are ported to Python, so the Python product's
  path never needs them.

### D8. Migration

The Python package stays the shipping path throughout. The order is: make the
Python product Node-free (PR 136 and a release), then extract the specification
and vectors, then move domain code upstream, then build the Rust and TypeScript
implementations in parallel. The [plan](../clean-room-implementations-plan.md)
gives the stages, sizes and gates. Mutation APIs on a new implementation stay
unexposed until its installed closure check passes (ADR-011).

Edits made when this ADR is accepted (plan, stage 0), not later:

- AGENTS.md: the "Boundaries" sentence (D4), "Decisions in force" (ADR-001,
  ADR-003 and ADR-010 entries), and the rule that the Python implementation's
  closure holds no JavaScript engine;
- ADR-010: status superseded. ADR-001: a "Superseded by ADR-015" block. ADR-003:
  its "Amended by ADR-010" block is replaced by one pointing here, and its
  2026-10-17 and 2026-10-15 amendments are marked as amended;
- ADR-013: Go status and the cgo interface per D11;
- `architecture.md` ("Thin hosts over Weft"), PRD FR-57 and the language
  constraint, `hosts/README.md`, and CONTRACT-015's host table and parity
  wording ("four hosts" becomes implementations plus the uncounted Go host).

### D9. Version skew between implementations sharing a database

ADR-010 routed UMF through Weft, so there was one pin. Here each implementation
has its own UMF and Weft pins, through a different interface: native binaries,
crates or WebAssembly. On one database, two implementations on different pins,
or two interfaces built differently from the same core, could derive different
key bytes or validate differently. Library versions cannot be compared across
languages, so the database records **profiles**, not versions:

- The installation marker records the UMFK1 profile (UMF contract version and
  UMF's key vector-set digest), the record-evaluation profile, the CONTRACT-010
  codec profile and the Weft write-plan profile.
- Each implementation declares the profiles its pinned libraries pass, measured
  by running the upstream vectors at build time (D5.4).
- Before a write, an implementation compares its profiles with the marker. On
  a mismatch it refuses with `IMPLEMENTATION_PROFILE_SKEW`. Reads are not
  refused.
- A profile changes only through a layout migration. The migration records the
  new profile, and rewrites stored keys if the encoding changed.

This is a loss compared with ADR-010: compatibility now depends on upstream
vectors being complete, and a gap in UMF's or Weft's vectors can let two
implementations disagree silently. Q9 asks whether to freeze encodings per
contract version instead.

### D10. What the database still enforces

AGENTS.md requires reporting, for each UMF assertion, whether the database, the
engine or nothing enforces it. With three writers, "the engine" means "every
implementation, each tested separately". So whatever must survive a faulty
implementation stays in the layout as enforcement triggers. These triggers are
specification artifacts written by the specification owner. They are shared,
so an error in them is common-mode. The families that stay:

| Family | Today's triggers (examples) | Enforces |
|---|---|---|
| Append-only records | `runtime_journal_immutable`, `runtime_object_transition_immutable`, `runtime_edge_transition_immutable`, `runtime_key_reservation_immutable`, `runtime_feed_reservation_immutable`, `runtime_migration_immutable`, `runtime_definition_source_immutable` and the `*_no_truncate` triggers | History, reservations, feed receipts and catalog sources cannot be changed or deleted |
| Writer exclusion and copy guard | `runtime_graph_write_exclusion`, `runtime_copy_guard`, `runtime_copy_setting` | One graph writer at a time. Bulk copy state (ADR-014) |
| Commit-time completeness | the deferred constraint triggers `runtime_object_changed_commit`, `runtime_created_object_commit`, `runtime_edge_commit`, `runtime_object_transition_commit`, `runtime_edge_transition_commit`, `runtime_object_attempt_commit`, `catalog_completion` | A changed object or edge has its transition and journal rows at commit (CONTRACT-002) |
| Feed capture | `runtime_feed_object_reservation`, `runtime_feed_edge_reservation`, `runtime_capture_feed_configuration` | Feed reservations are written whoever writes. So feed reservation is shared spec, not independent |
| Constraints | primary, unique and foreign keys, typed edge endpoints (ADR-002) | Identity and referential integrity |

What moves out of the database: value validation and rendering (stage 3b) and,
under Q2(a), key derivation. For these, the enforcement report changes from
"database" to "every implementation", and ADR-014's audit checks stored rows
afterwards. A faulty implementation can then store a wrong key or an invalid
value. That is caught only by the audit, never at write time. The trigger list
above is reviewed in stage 2, when the layout is split out of `_catalog_runtime`.

### D11. The Go host and a Go interface for UMF and Weft

**What the Go host does today** (`hosts/go`, measured at `9f708c9f7`):

- *Install.* It embeds a copy of Python's `_catalog_runtime` (staged into
  `hosts/go/release/` by `scripts/build-go-runtime.py`) and installs it through
  Weft's `installation.install` operation (`install.go`).
- *Catalog.* It does no UMF document validation at run time. The application
  prepares a catalog bundle ahead of time with the Python package
  (`scripts/build-go-catalog.py` calls `prepare_acceptance`). The Go host then
  sends the prepared bundle to `catalog.accept`.
- *Graph operations.* `graph.apply_batch`, `graph.replace`, `graph.changes`,
  `graph.reset_positions` and `installation.inspect` run as Weft compile/check
  pairs (`compile_truss_*_json`, `check_truss_*_json`). Weft runs in process
  as WebAssembly under wazero, from Weft's published Go package
  (`github.com/DocumentDrivenDX/weft/bindings/go` v0.4.62). **Weft already has
  a Go interface.**
- *Keys and values.* On the ordinary path they are derived and validated by
  the copied PL/pgSQL routines (`derive_catalog_key_tuple` and related).
- *Bulk load (experimental).* Truss's Rust loader compiled to WebAssembly
  (`loader`, feature `go-guest`) and UMF's `umf-prepared-wasm` crate, which CI
  builds from the UMF repository. The Go side of that UMF guest is about 560
  lines that **Truss** wrote (`hosts/go/umf.go`: prepare, evaluate, encode
  key). In effect, it is a Truss-owned Go interface to UMF.

**What Go needs from UMF and Weft under this ADR:**

| Need | From | Exists for Go today |
|---|---|---|
| Read, graph and installation compile/check pairs | Weft | Yes, as WebAssembly (Weft `bindings/go`). Moves to cgo |
| Write plan and CONTRACT-010 codec operations (D4) | Weft | No. They are new operations for every interface |
| Document admission and validation (to stop needing Python to prepare catalogs) | UMF | No |
| Record evaluation and UMFK1 key tuples | UMF | Only through Truss's private wrapper over `umf-prepared-wasm` |
| Row codec (Q5) and `umf.security` evaluation | UMF | No |

**What Go cannot do without a UMF Go interface:**

- prepare or accept a catalog without the Python package;
- write at all once stage 3 removes the in-database key derivation (Q2a) and
  value validation (stage 3b) from the routines it copies;
- use UMF in a way that follows the one-interface-per-language rule, because
  the only route today is Truss's own wrapper.

**Owner decision: the Go interface uses cgo over a C ABI.** UMF and Weft each
expose their native Rust core to Go through a C ABI. Each ships it as a static
library linked through cgo, with JSON in and JSON out. WebAssembly is used only
for the TypeScript interface. This amends ADR-013, which runs Weft as
WebAssembly under wazero in the Go process.

Considered and rejected: WebAssembly under a pure-Go runtime (wazero), and a
separate service process.

**Build and distribution consequences, with the plan for each:**

| Consequence | Plan |
|---|---|
| A static library for each platform | UMF's and Weft's release CI build the libraries for linux/amd64, linux/arm64 and darwin/arm64 first, and add darwin/amd64 and windows/amd64 when a consumer needs them. Each Go module selects its library with per-platform `#cgo` directives. The libraries carry SHA-256 pins |
| Go users need `CGO_ENABLED=1` and a C linker. A plain `go get` without a C toolchain no longer builds, which ADR-013 had avoided | State this in the Go module's README and release notes. ADR-013's "nothing for the user to install" becomes "a C toolchain, and nothing else" |
| Cross-compiling needs a C cross toolchain for each target | Use one documented cross toolchain (for example `zig cc`) in CI and in the README. Release only platforms that CI builds |
| CI matrix | Truss's Go job runs on every released platform against the pinned UMF and Weft Go modules, with `CGO_ENABLED=1` |
| Library size against the Go module proxy limits and `scripts/size-guard.sh` | Static libraries are not committed to main. As with ADR-013 D3's generated runtime copy, they are added only on detached release commits, or fetched by digest |
| Two Rust static libraries in one Go binary (UMF and Weft) can clash on duplicate Rust runtime symbols | UMF and Weft agree on one approach before the first release: a combined library, or symbol prefixing. A CI link test of both libraries together guards it |

**How Go is counted, and what it does until the interface exists.** Go is
not counted (Q4). Until UMF and Weft publish their cgo interfaces, the Go host
stays as it is. It uses Weft's WebAssembly package, the copied routines and
Python-prepared catalogs. It is labelled "derived from `umf-truss` X.Y.Z" with
the exact Python release, and it stays experimental. It keeps a pinned copy of
the routines that still derive keys and validate values in the database. It
does not follow Python past stage 3a or 3b until it can call UMF through UMF's
own Go interface. When the cgo interfaces exist, the Go host moves to them, and
`hosts/go/umf.go` and the wazero dependency are deleted. If Go is later counted,
it is rewritten clean-room on those interfaces, like Rust and TypeScript.

## Why We Chose This

### Over keeping ADR-010 (one SQL layer, thin hosts)

That leaves the routines as a single unchecked implementation, and the Go copy
repeats its errors. The owner wants independent implementations as the check.

### Over a full independent implementation per host, domain code included

ADR-010 rejected that for good reason. This ADR moves the domain code to UMF
and Weft first. The independent part is the storage protocol, which is smaller
and is where implementations should differ in how they meet the same contract.

### Over Weft lowering writes too

That keeps the AGENTS.md boundary unchanged, but all three implementations
would then run the same write SQL. Independence would shrink to custody and
decoding.

### Over hosts calling UMF only through Weft

UMF already publishes its own per-language interfaces over one Rust core, and
the owner's rule is that each consumer uses its own language's interface.
Routing UMF through Weft adds a pin and a release dependency for no gain.

## Consequences

**Positive**

- The shipped Python product has no JavaScript engine, Node or Bun, at run time
  or at build time. The first consumer keeps a Python-only path.
- Three implementations check each other's storage protocol, so a routine
  error no longer reaches every user unnoticed.
- UMF and Weft own the domain code. Truss stops carrying its own UMFK1 encoder,
  value validation, codecs and parsers.

**Negative**

- The storage protocol is written three times. Each specification change costs
  a change, vectors and differential runs in each implementation.
- Read compilation, write planning and all UMF semantics stay common-mode
  through one Weft core and one UMF core (D1, Q6). The enforcement triggers are
  common-mode through the specification (D10).
- Every new UMF or Weft operation is needed in three interfaces (Python, Rust,
  WebAssembly) before the implementations can use it, and in a fourth (Go) if
  Go is to follow (D11).
- Version skew is now possible on a shared database. It is handled by
  profiles, but only as well as the upstream vectors cover them (D9).
- Moving key derivation and value validation out of the database turns write-time
  enforcement into per-implementation enforcement plus an audit (D10).
- UMF and Weft releases gate Truss work: the key-tuple operation in
  `umf-core`'s Python binding, the native `umf.security` evaluator, the prepared
  record evaluator, and Weft's logical write plan.
- `umf-core` has no macOS x86_64 or Windows wheels, so the Python product's
  platform coverage narrows until UMF publishes them.
- `query_current_*` returns `QueryUnavailable` in Python until UMF ships a native
  `umf.security` evaluator.
- Clean-room authorship takes process: separate checkouts, provenance records,
  a similarity check. It is internal evidence, not a legal claim.

## Validation

| ID | Check | Decides |
|---|---|---|
| V1 | A CI job on a runner with no Node or Bun builds the wheel, installs it with every extra in a fresh venv, finds no JavaScript engine in the closure, runs the Python tests and runs `quickstart.py` | D7 |
| V2 | Python passes every vector, and every vector cites a contract clause | D1, D5 |
| V3 | Rust and TypeScript each pass the same vectors. Their provenance records show no input outside D2, and their similarity checks pass | D2, D3 |
| V4 | Pairwise differential runs and all six interchange directions agree on outcomes and canonical dumps | D5 |
| V5 | No Truss source outside UMF and Weft calls encodes UMFK1, validates values or parses UMF documents, once stage 3 of the plan passes | D4 |
| V6 | A write from an implementation with a different profile than the marker is refused with `IMPLEMENTATION_PROFILE_SKEW` | D9 |
| V7 | Injected faults in a test implementation (an edit to the journal, a missing transition row, a second writer) are refused by the enforcement triggers | D10 |
| V8 | Once the cgo interfaces exist, Go builds with `CGO_ENABLED=1` on every released platform and calls UMF and Weft only through their own Go interfaces | D11 |

## Conditions that would reverse or modify this decision

1. UMF or Weft declines an operation in D4. That part then stays in Truss,
   once per implementation, and needs its own vectors. Record it as an
   amendment to this ADR.
2. An implementation cannot pass the vectors for reasons in the specification
   itself. The specification is amended. The approach is not reversed.
3. The cost of three implementations outweighs the check they give. Reduce the
   counted set by a new ADR. Do not let one implementation go stale silently.

## Open questions for the owner

Each question gives a recommendation. Accepting this ADR without answering a
question accepts the recommendation. **Q6 and Q2 matter most**: Q6 decides what
"clean-room" actually buys, and Q2 decides whether the database or every
implementation guarantees key correctness (it drives D9 and D10).

**Q1. Is Truss's TypeScript database layer a separate clean-room
implementation, or a TypeScript interface over a Truss Rust core?** The owner
has settled that UMF and Weft reach TypeScript through their WebAssembly
interfaces, and that consumers do not mix interfaces. This question is still
open. *Options:* (a) a counted clean-room TypeScript implementation that calls
UMF's and Weft's TypeScript interfaces; (b) the Rust implementation compiled to
WebAssembly, behind a TypeScript interface that supplies the `pg` driver,
transaction custody and the API. Under (b), UMF and Weft sit inside Truss's
WebAssembly as Rust crates, so TypeScript adds no independent check. It would
also mean Truss follows UMF's core-plus-interfaces pattern for TypeScript but
not for Python. *Recommendation:* (a). It matches the stated intent of several
clean-room implementations and the rule that a TypeScript implementation uses
the TypeScript interfaces, and it gives a third check. Choose (b) if the cost
of a third implementation (plan, stage 6: 13 to 20 engineer-weeks) outweighs
the check. Either way, `umf-bun` is deleted, the TypeScript portable core is
retired except for the kept candidates in D3, and `hosts/typescript` is the
starting point. It targets Node 22 or later and Bun on servers. The browser is
out of scope.

**Q2. Where are ordinary write keys derived? (matters most)** ADR-003
(2026-10-15) requires PostgreSQL to derive UMFK1 bytes from final values after
alias and update resolution, inside the transaction. *Options:*
(a) each implementation derives the key with UMF, through its own interface,
inside the transaction after it locks and reads the current values; (b) UMF
generates the PL/pgSQL encoder, and every implementation installs it as part
of the layout; (c) keep Truss's hand-written SQL encoder. With (a), key
correctness is per implementation plus the audit (D10), and skew handling
becomes essential (D9). With (b), the database enforces keys at write time, but
the encoder is common-mode and the cross-checks do not test it. It also keeps
the Go host writable without a UMF Go interface (D11). *Recommendation:* (a). It
matches ADR-014's bulk path and the graph-bulk-load direction that PostgreSQL
only stores, and the differential tests then compare key bytes across three
implementations. Choose (b) if write-time key enforcement against a faulty
implementation matters more. Option (c) is the status quo this ADR replaces.

**Q3. Where do private routines live, and can different implementations write
to one database at the same time?** *Recommendation:* the layout stays in
`truss`; private routines go in a per-implementation schema (for example
`truss_py`, `truss_rs`, `truss_ts`) named in the installation marker; concurrent
writers from different implementations are allowed, guarded by writer
exclusion (D10) and profiles (D9), and checked by interchange tests (D5.3). If
concurrent writers are not needed, allow one implementation per database and
test sequential handover instead.

**Q4. Is Go counted?** *Recommendation:* no. Keep it as it is (D11):
experimental, labelled "derived from `umf-truss` X.Y.Z" with the exact Python
release, held at the routines that still derive keys in the database.

**Q5. Does UMF own row images?** *Recommendation:* ask UMF for a record
to-and-from-JSONB codec in its core, exposed in every interface, matching
CONTRACT-001's property map (missing means absent, JSON null means explicit
null). If UMF declines, put it in Weft's Truss backend.

**Q6. Is common-mode through UMF, Weft and the specification acceptable?
(matters most)** All implementations use one Weft core for reads, write
planning and codecs, one UMF core for validation and keys, and the same
enforcement triggers. Errors there are not caught by cross-checking between
Truss implementations. Only UMF's and Weft's vectors, and the Truss vectors,
catch them. Truss's independence covers the storage protocol and the platform
layer. *Recommendation:* accept this. Add Truss vectors for each read-shape,
planning and key rule the contracts state, and run UMF's and Weft's vectors
against each interface Truss uses (D5.4). A second compiler, planner or UMF
would bring back the duplicated domain code that ADR-010 rightly rejected.

**Q7. Who holds the specification owner role?** *Recommendation:* a maintainer
role separate from the implementers of the part in question, with the project
owner deciding between proposals. For agent work, a specification session
never edits implementation directories in the same change, and the reverse
holds too.

**Q8. What may use Node and Bun in this repository?** *Recommendation:* the
TypeScript implementation, its tests and its packaging, and development
scripts for TypeScript. Never the Python wheel's build, test or release path
(V1).

**Q9. Profiles in the database, or frozen encodings?** D9 records profiles in
the marker and refuses writes on a mismatch. The alternative is to freeze key,
evaluation and codec encodings per Truss contract version, so any library that
passes the vectors for that version is compatible. *Recommendation:* use
profiles (D9). They catch an upstream change that the vectors miss, at the
cost of a migration when a profile changes.
