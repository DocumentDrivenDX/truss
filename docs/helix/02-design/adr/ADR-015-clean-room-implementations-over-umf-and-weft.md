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
      kind: informed_by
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
| Status | **Proposed (draft for owner review)**. The owner stated the intent on 2026-12-23. D1 to D8 and the open questions below still need the owner's ruling |
| Date | 2026-12-23 |
| Decider | Project owner |
| Drafted by | Claude Code agent |
| Supersedes | [ADR-010](ADR-010-thin-hosts-over-weft.md) in full, once accepted |
| Amends | [ADR-003](ADR-003-conforming-implementations-and-shared-contracts.md): its 2026-10-17 Bun-free amendment (no embedded engine) and its 2026-10-15 key-derivation amendment (see Q2). [ADR-013](ADR-013-embedded-go-library.md): the Go runtime copy (D4) |
| Plan | [clean-room-implementations-plan.md](../clean-room-implementations-plan.md) |

## Problem

ADR-010 (accepted 2026-12-03) made Truss one set of installed SQL and PL/pgSQL
routines with thin per-platform hosts over Weft. The owner has now stated a
different intent:

1. Truss has **several clean-room implementations of the database layer**.
2. Truss relies on **UMF and Weft** for complex domain code. Both are Rust and
   can be imported from Python.
3. There is **no JavaScript engine and no Node** in Truss's Python product.
   The first consumer's backend is Python only, with locked modules, and
   cannot carry an embedded engine or a Node toolchain.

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
| TypeScript host (`hosts/typescript`) | about 220 lines | Thin, but needs Node and `weft-wasm` |
| TypeScript packages (`packages/postgresql`, `pg-runtime`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling`, `browser`, `umf-bun`) | about 32k lines | Experimental. Need Bun. `umf-bun` runs UMF's JavaScript under Bun |

Weft did not absorb planning or decoding. The routines are a single
implementation, so nothing independently checks them: an error in a routine
reaches every host, and the Go copy repeats it. The only check that runs on
all hosts is the CONTRACT-015 parity slice, which covers `installation.inspect`.

### What the owner's intent changes

| ADR-010 | This ADR |
|---|---|
| One implementation of storage behaviour (installed routines) | Several independent implementations, each checked against the others |
| Hosts hold no SQL | Each implementation writes its own SQL and routines from the specification |
| Weft owns Truss planning | UMF and Weft own domain semantics. The database protocol belongs to each implementation |
| Hosts never call UMF directly | Implementations call UMF (`umf-core`) and Weft directly. Both are Rust libraries with Python bindings |
| An embedded V8 engine is acceptable (ADR-003 amendment) | No JavaScript engine, Node or Bun at run time in the Python product |
| Four hosts, TypeScript included | TypeScript is retired (D7) |

## Decision

### D1. Truss is a specification; implementations are separate products

Truss consists of:

1. **The specification.** CONTRACT-001 to CONTRACT-016, the JSON schemas and
   ADRs they cite, and the **normative layout**: the DDL for the tables,
   constraints, indexes and guard triggers that every implementation installs
   or verifies byte for byte. The database is where implementations exchange
   data, so they all share one layout. The layout holds only structure and
   checks that must hold whoever writes. It holds no protocol logic.
2. **The conformance vectors.** Language-neutral data. Each vector holds a
   setup, an operation, the expected outcome and the expected canonical
   database state, and cites the contract clause it tests (D5).
3. **Implementations.** Each is a complete realization of the database layer:
   the public API, the request-to-SQL protocol, and any routines it installs.
   It does not share code with another implementation (D2).

No implementation is the reference. If two implementations disagree, the
specification decides. If the specification does not decide, the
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
DDL, the JSON schemas and the vectors. The procedure is internal and is backed
by the evidence above. It is not a legal clean-room claim. All implementations
are authored in one organization and one repository.

### D3. The implementations

| Implementation | Language and package | Driver | Domain libraries | Status under this ADR |
|---|---|---|---|---|
| **Python** | `umf-truss` (`packages/python`) | psycopg 3 | `umf-core` and `umf-weft` (Python bindings) | The shipped product. It keeps its installed routines as its own private routines. It is **not** the reference |
| **Rust** | `truss` crate and CLI (`hosts/rust`, to be renamed) | `tokio-postgres` | `umf-core` and Weft crates, linked | The second implementation. Written clean-room from the specification and vectors |
| **Go** | `truss` Go module (`hosts/go`) | `pgx` v5 | Weft as WebAssembly (ADR-013). Needs a UMF route (Q4) | Experimental. Counts as an implementation only once it stops copying the Python SQL (Q4) |
| TypeScript | `hosts/typescript`, `packages/*` | `pg`, `Bun.sql` | `weft-wasm` | Retired (D7) |

There are two counted implementations first (Python, Rust). Go becomes the
third only if Q4 is answered yes. Two is the smallest number that gives an
independent check. A third resolves ties without the specification owner.

An implementation may install private routines. They go in its own schema
(Q3) and are recorded in its installation marker. Another implementation never
calls them. The layout stays in the `truss` schema (ADR-011).

### D4. UMF and Weft own the domain code; implementations own the database protocol

Domain semantics move upstream and are called in process through the
libraries' Rust or Python bindings. Truss does not reimplement them in Python,
SQL or Go:

| Today in Truss | Moves to | Notes |
|---|---|---|
| UMFK1 key tuples: the Python codec added by PR 136 from UMF CONTRACT-040; `keys.sql`, `key-derivation.sql`, `key-read.sql` | **UMF**: the `umf-core` key-tuple operation, exposed in its Python binding. In-database derivation is either computed by the implementation with `umf-core` inside the transaction, or done by SQL that UMF generates (Q2) | AGENTS.md: UMF owns metadata semantics and SQL generation. Truss's codec stays until UMF exposes the operation, and stays held to UMF's vectors |
| UMF document admission, AcceptanceInput parsing, UMF 0.10 core and `umf.ddd` validation | **UMF** (`read_json_value`, `validate_document`, `execute_adapter('ddd-json-schema-projection', ...)`) | Done in PR 136 |
| Value validation and rendering (`valid_property_value`, `canonical_authored_object_cell` and related routines) | **UMF** record evaluation (prepared evaluator, ADR-014) | ADR-014 Part B gates G1 to G4 still apply |
| Row images: stored JSONB property maps to and from UMF records | **UMF** record codec, if UMF has one; otherwise **Weft** | Q5 |
| Exact value codecs (CONTRACT-010 transport) | **Weft** (a Truss backend operation) | The transport is a Truss wire format, so it belongs to Weft's Truss backend rather than to UMF |
| Group and import planning: request normalization, alias resolution, dependency order, lock sets | **Weft**, as a pure operation that returns a **logical plan as data**, never SQL | Each implementation turns the plan into its own SQL. This keeps the database protocol independent while the planning is shared |
| JSON acceptance parsers for Truss-owned envelopes | The **specification's JSON Schemas**, checked by each implementation's standard JSON Schema validator | No hand-written parsers |
| Query, graph and installation compile/check pairs | **Weft** (unchanged) | |
| `umf.security` policy evaluation for `query_current_*` | **UMF**, once it ships a native evaluator. Until then these calls return `QueryUnavailable('compiler')` | PR 136 |

What remains in each implementation is the **database protocol**: installing
and verifying the layout, migrations, transaction and savepoint custody
(ADR-008, CONTRACT-007), locking (ADR-002), journal and feed writes, catalog
revision steps, turning logical plans into SQL, reading and decoding rows into
the specification's result shapes, and the public API.

A shared logical plan from Weft is a common-mode dependency: an error in Weft's
planner reaches every implementation. That is accepted under the owner's
intent, because Weft has its own tests and vectors. The differential tests (D5)
then cover only how each implementation executes a plan, not the planning
itself (Q6).

### D5. How implementations are checked against each other

1. **Conformance vectors.** Every implementation runs every vector for each
   operation it advertises, on every PostgreSQL version it claims (ADR-012).
   A support claim names the implementation, its version, the driver, the UMF
   and Weft pins, the PostgreSQL version and the vector-set digest.
2. **Differential tests.** A generator builds operation sequences from UMF
   models (valid, invalid and boundary values, every value family, key
   collisions, concurrent writers). Each implementation runs the sequence on
   its own fresh database. The tests compare outcomes and a canonical dump of
   the layout tables. Implementation-private schemas are excluded from the dump.
3. **Interchange.** One implementation writes and another reads, on the same
   database, in both directions. This includes the journal, the feed and the
   history envelopes (ADR-007).
4. **Upstream vectors.** UMF's and Weft's own vectors (for example UMF
   CONTRACT-040 for UMFK1) run against each implementation's use of the
   library, so a pin change that alters behaviour fails in Truss CI.

A disagreement fails CI. It is resolved by a specification change and a new
vector, never by changing one implementation to copy the other.

### D6. Who owns the specification

The **specification owner** role owns the contracts, the normative layout and
the vectors. The project owner decides between proposals. Implementation owners
propose vectors and specification changes. The specification owner reviews
them and does not merge a change that only one implementation can meet. A
vector cites a contract clause, and a contract clause that claims behaviour has
at least one vector. For any given part, the specification owner should not
also implement it (Q7).

### D7. No JavaScript in the Python product; TypeScript and Bun are retired

- **Run time.** The `umf-truss` wheel and its extras depend on no JavaScript
  engine (`mini-racer`, PyMiniRacer, QuickJS or similar). They do not start
  Node, Bun or Deno, or look them up. Run-time checks: PR 136's
  `test_no_javascript_engine.py` and the fresh-venv dependency closure check.
- **Build and test of the Python product.** Building the wheel, running the
  Python tests and running `examples/quickstart.py` need no Node or Bun. A CI
  job checks this on a runner with neither on `PATH`. Generators that write
  files into the wheel (`scripts/build-python-*.ts`) are ported to Python or
  deleted.
- **`packages/umf-bun`.** Deleted. It runs UMF's JavaScript under Bun, which
  `umf-core` replaces.
- **TypeScript portable core and experimental packages** (`postgresql`,
  `pg-runtime`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling`, `browser`).
  Retired: frozen, then removed from the tree. They stay in git history. ADR-001
  D1, D2 and D4 are fully withdrawn. `tests/*.ts` checks that still cover
  specification behaviour become vectors or Python tests first.
- **TypeScript host on Node** (`hosts/typescript`). Retired. It has no consumer.
  The no-Node rule and the no-copy rule would make it a third full
  implementation in a language no consumer asks for. A future JavaScript
  consumer would need a new ADR and a clean-room implementation (Q1).
- **Repository tooling.** After the TypeScript packages are removed, the root
  `package.json`, `bun.lock`, `bunfig.toml` and the CI Bun setup are removed.
  `lint:comments` already runs a Python script.

### D8. Migration

The Python package stays the shipping path throughout. The order is: make the
Python product Node-free (PR 136 and a release), then extract the vectors, then
move domain code upstream, then build the second implementation. The
[plan](../clean-room-implementations-plan.md) gives the stages, sizes and gates.
Mutation APIs on a new implementation stay unexposed until its installed
closure check passes (ADR-011).

## Why We Chose This

### Over keeping ADR-010 (one SQL layer, thin hosts)

That leaves the routines as a single unchecked implementation, and the Go copy
repeats its errors. The owner wants independent implementations as the check.

### Over a full independent implementation per host, domain code included

ADR-010 rejected that for good reason: four copies of UMF semantics and
planning. This ADR moves the domain code to UMF and Weft first. The independent
part is only the database protocol, which is smaller and is the part where
implementations should differ in how they meet the same contract.

### Over keeping TypeScript as a third implementation

There is no consumer, it needs Node or Bun, and it would be a third copy of the
database protocol. Rust gives a CLI and a library from one implementation.

### Over hosts calling UMF only through Weft

`umf-core` is already a Python wheel and a Rust crate. Routing UMF calls
through Weft adds a version pin and a release dependency, and does not reduce
what each implementation has to do.

## Consequences

**Positive**

- The shipped Python product has no JavaScript engine, Node or Bun, at run
  time or at build time.
- Each implementation checks the others, so a routine error no longer reaches
  every host unnoticed.
- UMF and Weft own the domain code, so Truss stops carrying its own UMFK1
  encoder, value validation, codecs and parsers.

**Negative**

- The database protocol is written at least twice. Each specification change
  costs a change, vectors and differential runs in each implementation.
- UMF and Weft releases gate Truss work: the key-tuple operation in `umf-core`'s
  Python binding, the native `umf.security` evaluator, the prepared record
  evaluator, and Weft's logical group and import plan.
- `umf-core` has no macOS x86_64 or Windows wheels, so the Python product's
  platform coverage narrows until UMF publishes them.
- `query_current_*` returns `QueryUnavailable` until UMF ships a native
  `umf.security` evaluator.
- Clean-room authorship takes process: separate checkouts, provenance records,
  a similarity check. It is internal evidence, not a legal claim.

## Validation

| ID | Check | Decides |
|---|---|---|
| V1 | A CI job on a runner with no Node or Bun builds the wheel, installs it with every extra in a fresh venv, finds no JavaScript engine in the closure, runs the Python tests and runs `quickstart.py` | D7 run time and build time |
| V2 | The Python implementation passes every vector, and every vector cites a contract clause | D1, D5 |
| V3 | The Rust implementation passes the same vectors. Its provenance record shows no input outside D2. The similarity check against the Python implementation passes | D2, D3 |
| V4 | Differential and interchange runs between Python and Rust agree on outcomes and canonical dumps for the generated sequences | D5 |
| V5 | No Truss source outside UMF and Weft encodes UMFK1, validates values or parses UMF documents, once the stage-3 gate in the plan passes | D4 |

## Conditions that would reverse or modify this decision

1. UMF or Weft declines an operation in D4. That part then stays in Truss,
   once per implementation, and needs its own vectors. Record it as an
   amendment to this ADR.
2. Rust cannot pass the vectors for reasons in the specification itself. The
   specification is amended. The approach is not reversed.
3. A consumer requires a JavaScript host. That needs a new ADR (Q1).

## Open questions for the owner

Each question gives a recommendation. Accepting this ADR without answering a
question accepts the recommendation.

**Q1. Is the TypeScript host retired, or kept for a non-Python product?**
The no-Node rule as stated covers the Python product. *Recommendation:* retire
the TypeScript host, the portable core and `umf-bun` now (D7). No consumer
needs them, and keeping them would mean a third clean-room implementation.

**Q2. Where are ordinary write keys derived?** ADR-003 (2026-10-15) requires
PostgreSQL to derive UMFK1 bytes from final values after alias and update
resolution, inside the transaction. *Options:* (a) each implementation derives
the key with `umf-core` inside the transaction, after it locks and reads the
current values; (b) UMF generates the PL/pgSQL encoder, and implementations
install that generated SQL; (c) keep Truss's hand-written SQL encoder.
*Recommendation:* (a), which ADR-014 already uses for bulk loads and which
matches the graph-bulk-load direction that PostgreSQL only stores. Ask UMF for
(b) only if a non-host writer must derive keys in the database. Option (c) is
the status quo this ADR replaces.

**Q3. Where do an implementation's private routines live, and can two
implementations write to one database at the same time?** *Recommendation:*
the layout stays in `truss`; private routines go in a per-implementation
schema (for example `truss_py`, `truss_rs`) named in the installation marker;
concurrent writers from different implementations are allowed, and the
interchange tests (D5.3) check them. If concurrent writers are not needed, only
allow one implementation per database and simplify D5.3 to sequential
handover.

**Q4. Is Go a third implementation?** It copies the Python SQL today, and
ADR-013's release process ships that copy. *Recommendation:* keep Go
experimental and do not count it. Rewrite it clean-room only when a Go consumer
needs write support. Until then, label its runtime "derived from the Python
implementation" in its README and release notes.

**Q5. Does UMF own row images?** *Recommendation:* ask UMF for a record
to-and-from-JSONB codec matching CONTRACT-001's property map (missing means
absent, JSON null means explicit null). If UMF declines, put it in Weft's Truss
backend.

**Q6. Should the differential tests also cover planning?** A shared Weft
planner is a common-mode dependency. *Recommendation:* no. Rely on Weft's own
vectors, and add Truss vectors for each planning rule the contracts state. A
second planner would bring back the duplicated domain code this ADR removes.

**Q7. Who holds the specification owner role?** *Recommendation:* a maintainer
role separate from the implementers of the part in question, with the project
owner deciding between proposals. For agent work: a specification session never
edits implementation directories in the same change, and the reverse holds too.

**Q8. Is Bun still allowed as development tooling while the TypeScript
packages are frozen?** *Recommendation:* yes, only until stage 4 of the plan
removes them, and never in the Python wheel's build, test or release path
(V1).
