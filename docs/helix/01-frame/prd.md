---
ddx:
  id: truss.prd
  type: prd
  activity: frame
  status: draft
  authoring:
    home: repo
  links:
    - id: truss.product-vision
      kind: informed_by
    - id: truss.concerns
      kind: informed_by
    - id: truss.research-plan
      kind: informed_by
    - id: ADR-001
      kind: informed_by
    - id: ADR-002
      kind: informed_by
kind: product
---

# Product Requirements Document

## Owner decision — a design realized by thin hosts over Weft, 2026-12-03

Truss is a design: contracts, installed database routines and a conformance
corpus. Thin per-platform hosts realize it over Weft. Truss ships four hosts:

- a Rust command-line interface;
- embeddable Python, TypeScript (Bun and Node) and Go modules.

Each host uses its platform's native PostgreSQL driver. Shared computation
(UMF admission, planning, SQL, verification and decoding) belongs to Weft. Logic
that Weft lacks is added to Weft, not to a shared Truss library. A host owns only
its driver adapter, transaction custody and public API shape. [ADR-010](../02-design/adr/ADR-010-thin-hosts-over-weft.md)
records the decision; [CONTRACT-015](../02-design/contracts/CONTRACT-015-host-interface.md)
defines the shared host interface. Python remains the first-release host. The
other hosts follow operation by operation, each with its own evidence.

## Consumer direction — a simple property-graph profile, 2026-12-07 (proposed)

Batten's graph capability (`batten.data.graph/1`) is relayed as the owner's
intended direction for Truss: an application stores nodes and edges with its own
string ids and scalar properties in its own database, with atomic idempotent
writes, history and a commit feed, and without a UMF catalog. FR-58 to FR-64 and
FEAT-009 frame it; [ADR-011](../02-design/adr/ADR-011-simple-property-graph-profile.md)
proposes a separate profile and lists the decisions the owner has not yet made.
Until the owner confirms them, these requirements are proposed.

## Owner decision — validation placement and schema reuse, 2026-10-18

Truss is a trusted application engine under ADR-008. It owns semantic validation; PostgreSQL does not have to independently revalidate every semantic detail of an engine write. Keep database enforcement where it provides high integrity, concurrency or isolation value at low justified resource cost. Requiring all validation, schema interpretation or effect reconstruction to run in PostgreSQL regardless of cost or complexity is not an accepted product requirement.

Reuse an efficient immutable in-memory schema in the application, initialized once for each selected schema revision. Per-record work validates the record's values against that schema; it does not parse or rebuild the schema. Database catalog persistence remains necessary, but a persisted PostgreSQL cache does not satisfy this application-memory requirement.

Cheap database constraints, transactions, uniqueness, typed foreign keys, locking, expected-version and catalog-revision checks remain appropriate. Place each additional check according to its concrete benefit and analyzed resource cost. Report engine enforcement as engine enforcement; direct SQL bypass does not acquire engine guarantees. Exact values, unknown content, authorization, atomic journal production and honest transaction/recovery outcomes remain required. This decision supersedes blanket database-validation or repeated semantic-reconstruction demands in earlier designs, rather than those observable guarantees.

## Owner decision — proportional resource controls, 2026-10-11

Truss selects maintained stock psycopg 3 as the baseline Python PostgreSQL driver. Exact psycopg/libpq versions, execution mode and deployment tuples require qualification; this decision is not a released support claim. The host owns connections, pooling, credentials and outer transactions.

Baseline resource requirements are finite input/value/page/batch sizes, query and lock deadlines, bounded concurrency and Truss-controlled iteration/decoding, conservative application budgets, and measured peak memory on maximum admitted workloads. Bound individual values as well as row counts, including values admitted through supported native write paths. Preserve exact values, atomicity, database authorization, operation-local rollback, caller work and unknown-commit recovery. Cancellation or a timeout alone never establishes rollback or safe connection reuse.

Strict transport accounting is an optional, separately selected profile. Pre-read reservation, frame scanners, exact socket/TLS/parser backing-allocation tracking and per-copy lifetime ledgers are not baseline release prerequisites. Baseline limits do not claim a hard total-process memory ceiling, control of arbitrary native SQL, or protection against a malicious PostgreSQL wire peer. Missing private driver hooks cannot block baseline release unless a documented required semantic or safety guarantee actually depends on them.

Requirements describe consumer outcomes and measured operating limits. A stronger guarantee must name a concrete consumer need, failure scenario, threat model, measurable acceptance criterion and operating cost before it becomes required. A proposal, private component, theoretical risk or stricter test cannot promote itself into a release requirement.

Custom PostgreSQL wire handling, private parser/transport hooks, a driver fork or replacement of the baseline requires an owner-approved ADR with hard documented proof of a deficiency: a minimal reproducer on pinned stock driver/libpq/server builds, actual observed failure of a necessary requirement, and comparison with supported APIs, configuration, bounded SQL/results and simpler adapter remedies. Include maintenance/security ownership, upgrade cost, representative performance and deployment evidence. Lack of introspection or ease of instrumenting a different driver is not proof of deficiency. Existing pg8000/custom-frame experiments remain scoped evidence, not required delivery work or justification to switch.

## Owner decisions — 2026-10-07

The owner selected bounded work for toolkit and protected procedures Truss controls; arbitrary native/bypass work has separately reported database-wide guarantees. Database-enforced graph integrity remains required and every enforcement claim keeps its database/engine/none classification. No rollback-resistant universal native account or custom extension is selected.

Embedded execution supports engine-owned callback transactions and adoption of caller-owned live transactions. Handles are connection/lifetime-bound, not commit-by-string-ID resources. Pending numeric object/edge IDs may be used only within their original transaction; durable external publication requires confirmed outer commit. Unknown commit remains unresolved. Network mutation consumers submit complete atomic batches in one request; no live transaction handle crosses the network, and success acknowledgment follows confirmed commit.

ADR-005 durable complete-result receipts, ADR-006 exact numeric carriers with lossless JavaScript convenience, and ADR-007 reconstructable history are selected. Catalog acceptance uses a separate immutable complete-report home in the same transaction as catalog/journal effects, publishing the head only after report completion. Very short/zero local history retention is allowed subject to required durable handoff and consumer/receipt protections; history unavailable is explicit when required retained/archive evidence is absent. Exact deployment/profile selection and implementation qualification remain separate.


## Owner decision — shipped migrations, 2026-10-09

Truss ships a versioned migration system for occasional changes to its own fixed physical layout, native routines, policy installation and storage/codec protocols. Normal consumer UMF schema evolution uses catalog acceptance and does not require physical migrations. The migration system is a first-release toolkit deliverable: inspect installed version, plan supported upgrades, explicitly apply them with original-attempt recovery, and verify the resulting installation. Consumers can invoke it from deployment/migration orchestration; importing Truss or opening an application connection never applies an upgrade automatically. Supported source/target layout pairs and any downtime requirements are published with the release. Unknown drift, unsupported upgrade/downgrade or incomplete native parity prevents runtime readiness.

## Query and execution ownership — owner direction, 2026-10-11

Truss exposes the full query surface exposed by Weft. Weft owns SQL language coverage, semantics, planning and lowering, and that coverage is expected to evolve. Truss owns the underlying table layout, query execution, actions and other executions. Truss documents the SQL capabilities required to implement its own actions and execution guarantees; it does not maintain a separate SQL feature allowlist or exclusions. Dependency versions and execution evidence qualify integration readiness, not a permanent limit on Weft SQL coverage.

## Summary

truss stores connected data, typed by UMF (DocumentDrivenDX's machine-readable metamodel and schema interchange fabric) schemas, in a fixed set of PostgreSQL tables. A team adds an entity type, property or relationship by publishing a UMF schema revision, never by migrating tables. Every value is kept exactly, every change is journaled in the transaction that made it, nothing the schema does not define is dropped, and for every rule truss reports whether PostgreSQL enforces it, truss enforces it, or nothing does.

The users are data platform engineers who run PostgreSQL and keep evolving, connected domain data in it, and the engineers who embed or reimplement truss in another language or host. Truss is an embeddable storage design with thin Rust CLI, Python, TypeScript and Go hosts; Weft supplies the shared compilation, planning and decoding through a registered Truss backend. The problem is that the usual options hide integrity (JSONB), churn migrations (per-type tables), or need a second database. The approach is a fixed table layout, written down as contracts and verified by a language-neutral conformance corpus, so that more than one implementation can share one database.

The three measures that matter first: every UMF assertion in the corpus carries a verified enforcement status; no value is dropped on import; and single-object reads, single writes and one-to-three hop traversals meet stated latency targets on the supported PostgreSQL versions.

## Problem and Goals

### Problem

Connected, evolving domain data in PostgreSQL forces a choice. Per-type tables turn every new entity or relationship into a migration and a table lock; one measured design took 330 ms to plan a one-hop query at 1,000 types and took an exclusive lock on the object table whenever a type was added (SPIKE-003). Schemaless JSONB or entity-attribute-value tables hide which rules hold, and a graph extension or separate graph database moves the data out of the database the rest of the platform uses. Whichever is chosen, the team cannot see before go-live which of its schema's rules are actually enforced, and a value that fits no known field is quietly lost on import.

Software that sits on the same database has further needs the first three do not meet. It needs a change record that cannot be skipped, even by plain SQL. It needs writes governed by database role grants. It needs a catalog that can change while writes run, without a stale write being accepted. And it needs a layout stable enough that an implementation in another language can share the tables.

### Goals

1. A new type, property, key or relationship is a catalog revision: rows inserted, no DDL, no table rewrite.
2. Every rule in an accepted UMF schema has a machine-readable enforcement status that has been verified against a real PostgreSQL.
3. No value is silently dropped; data that matches no definition is retained and reported.
4. Every change is journaled atomically with its origin, including the database role that made it, and a consumer can read the journal incrementally without missing a change.
5. The layout and its protocols are specified as contracts and a conformance corpus, so a second implementation can interoperate over one database.
6. Reads, writes and short traversals stay fast as the number of types grows.

### Success Metrics

| Metric | Target | Measurement Method |
|--------|--------|--------------------|
| Enforcement transparency (primary) | 100% of UMF assertions in the conformance corpus carry a machine-readable enforcement status (database, engine, none) | Conformance suite on every supported PostgreSQL version |
| No silent loss | 0 values dropped across the import corpus; every unbound value is in the retained-value report | Round-trip tests on the value corpus |
| Evidence-backed claims | 100% of published support claims name the PostgreSQL version and UMF version and link executable evidence | Review of the claims against the evidence index |
| Traversal and fetch (vision) | Single-object fetch and 1 to 3 hop traversal p95 within 2× of a hand-designed schema on the benchmark corpus | Benchmark corpus, same machine and dataset |
| Singleton latency (proposed) | p95 read of one object by id or key at most 1 ms; p95 write of one object, with its journal rows, at most 3 ms; both on a local connection at 1,000,000 objects and 1,000 types, with prepared statements | The benchmark harness; baseline in SPIKE-003: 0.02 ms and 0.09 to 0.17 ms at 200,000 objects |
| Type enumeration (proposed) | p95 listing of all types in the catalog at most 20 ms at 1,000 types | The benchmark harness; not yet measured |
| Catalog independence (proposed) | Planning cost of a read does not change with the number of types: p95 plan time at 1,000 types within 2× of the figure at 10 | SPIKE-003 method; baseline: 0.02 ms for a key lookup and 0.04 ms for a one-hop query at both 10 and 1,000 types |
| Feed freshness (proposed) | A downstream copy reflects a committed change within 10 s at p95 under normal load, and its lag is always readable | End-to-end measurement through a real publisher; the figure is the transport's and has not been measured |
| Adoption | At least 1 production consumer outside the truss maintainers | Reported by the consumer |

The proposed targets are for the owner to agree. Measured baselines come from embedded PostgreSQL 16.2 and 17.9 on a loaded development machine over a local socket (SPIKE-003), so they are indicative, not a guarantee.

### Non-Goals

- truss does not define UMF semantics. It consumes the published model; Truss-owned physical policy may use a separately versioned extension without redefining core meaning (ADR-002 D12).
- truss does not authenticate people or manage accounts. It records an asserted actor and the database role, and an optional layer lets a deployment give roles access per UMF module.
- truss does not provide a user interface or a hosted service.
- truss does not generate per-type tables, and does not make a document the unit of storage.
- truss does not support a second backing database engine in this version; PostgreSQL only.
- truss does not choose retention periods or partition intervals for the journal; a deployment does.

Deferred items are tracked in `docs/helix/parking-lot.md` when it exists.

## Users and Scope

### Primary Persona: Data platform engineer

**Role**: Engineer who runs PostgreSQL for a platform team and maintains UMF or TableSpec schemas for connected domain data.
**Goals**: Evolve the schema by publishing a revision, load existing data without loss, query related records, and know which rules are enforced.
**Pain Points**: Migrations for every new entity, JSONB that hides integrity, no evidence of what is enforced, and data that does not fit the schema being dropped on import.

### Secondary Persona: Implementer or embedder

**Role**: Developer who embeds truss in an application, or builds an implementation in another language, on a database that other tools also use.
**Goals**: Share the tables with other implementations, govern writes by role grants, keep a change record that plain SQL cannot bypass, and run the same layout on embedded PostgreSQL in tests and on a server in production.
**Pain Points**: A layout that is not specified, so a second implementation diverges; locks that stall writers when the schema changes; and per-type structure that cannot be reproduced in another language.

## Requirements

### Must Have (P0)

1. Import UMF documents as an ordered, all-or-nothing catalog revision with a full acceptance report.
2. Store typed objects and edges, with exact values and nothing dropped, in a fixed table set that needs no DDL for catalog changes.
3. Enforce keys, endpoint types and a maximum multiplicity of one in the database.
4. Make every write follow one protocol that detects a catalog change that races with it.
5. Journal every change atomically with its origin, and let a consumer read the journal without missing a change.
6. Report the enforcement layer of every UMF assertion, and verify the report against a real PostgreSQL.
7. Specify the layout, journal, catalog revision and mutation protocol as contracts with a conformance corpus that other implementations can pass.

### Should Have (P1)

1. Traversal of one to three hops and bounded edge listing.
2. Reads and listings that stay fast as the number of types grows.
3. Extension points for a host: its own tables, row-level security, triggers and role grants.
4. A pgserver-based default PostgreSQL runtime for quick local development and testing, plus embedding on a host-supplied PostgreSQL connection.
5. A simple property-graph profile without a UMF catalog, installed into a schema the host names (FR-58 to FR-64; proposed).

### Nice to Have (P2)

1. Declared indexes and extended statistics, within a reported index budget.
2. A turnkey publisher for a particular warehouse; the feed contract itself is P1 (FR-52).
3. Typed views over the graph for tools that expect tables.

## Functional Requirements

### Subsystem: Catalog and revisions

- **FR-1** — A set of UMF documents is accepted as one catalog revision, or rejected as a whole with every reason reported; a rejected set changes nothing.
- **FR-2** — Documents are ordered so a document comes after those it depends on, deterministically, and documents that depend on each other are accepted together.
- **FR-3** — A relationship may name an entity type that no document in the set defines. The import policy decides: reject, create a provisional type that is reported until defined, or skip the relationship and report the loss.

  This is desired product behavior, gated by an upstream-valid unresolved-reference representation. The current UMF local relationship profile rejects missing required endpoints; provisional and skip cannot override that rejection. Neither an external-reference proposal nor a synthetic local stub qualifies this requirement as supported. See CONTRACT-003 and TD-003 for the validity boundary and required owner resolution.
- **FR-4** — A type, property, key or relationship keeps its identifier for as long as its UMF identity is unchanged, and an identifier is never reused, including after the element is retired.
- **FR-5** — A revision that tightens or adds a rule lists every stored object that would violate it before it is accepted, and is rejected if any does.
- **FR-6** — A revision that changes a property's type or cardinality is accepted only with a declared total transform applied in the same acceptance.
- **FR-7** — Accepting a revision creates no table, partition, column or index. Its cost is catalog rows only.
- **FR-8** — Every acceptance produces a compact receipt identifying its revision, original source hashes, UMF versions and applicable storage capability profile. Catalog and history APIs expose definitions and actual changes without duplicating them into the receipt. Exact source bytes and original validation diagnostics have one archival home. New definitions do not require redundant insertion snapshots; changes to existing definitions preserve their before/after history. Preparation retains original schema bytes and validation diagnostics through one shared implementation across public entrypoints. Intermediate inspector transcripts are not required inputs or outputs of normal preparation or registration, and their size cannot cause a valid schema to fail preparation. Existing accepted reports and exact retry semantics remain preserved.
- **FR-47** — Every accepted catalog revision records who or what accepted it: the actor the caller asserted and the database role, which comes from the database and never from the caller.

### Subsystem: Storage, identity and exactness

- **FR-9** — Objects of every type are stored in one fixed table set, and edges in their own table, with typed properties kept in a map keyed by property identifier.
- **FR-10** — Property values round-trip exactly: integers beyond 2^53, decimals with trailing zeros, timestamps with their offset, binary, an explicit null versus an absent property, and strings with any code point except U+0000.
- **FR-11** — A value that matches no definition is retained under its original name and reported; when a later revision defines it, it is re-bound and the re-binding is reported and journaled.
- **FR-12** — An object may hold named keys. A key value is unique within its type, is held in a way the database enforces, and is looked up by its canonical text, which is equal for equal values of the declared type.
- **FR-13** — An edge connects two existing objects of types its relationship allows, and the database refuses any other. Distinct edge identifiers may connect the same relationship, source and target; each edge counts independently toward multiplicity, enforced under concurrent creates. Endpoint-only imports refuse when more than one matching live edge makes selection ambiguous. An object that still has edges cannot be deleted.
- **FR-14** — A maximum multiplicity of one on a relationship is enforced by the database, without a per-relationship index; larger maxima are enforced in the write protocol under the parent lock.
- **FR-15** — Every object/edge identifier comes from one sequence. Committed identifiers are never reused. Precommit identifiers are transaction-scoped provisional values and must not be published as durable external identities before confirmed outer commit; rollback/crash before commit supplies no permanent reservation guarantee.
- **FR-45** — Importing the same records again changes nothing: a record is identified by its type and primary key (an edge by its relationship and endpoints); one that is held or was deleted is skipped; and the import reports what was created, skipped and rejected. A deployment chooses whether a key an object has held stays reserved against a direct create.
- **FR-46** — An imported record keeps the load it came from and the source's own facts (author, time, system), recorded once and never changed, apart from the actor recorded in the journal.

### Subsystem: Mutation and concurrency

- **FR-16** — Every write follows one protocol in one transaction: check the catalog revision, lock the target, check the expected version, validate against the catalog and report every violation, apply the change, and write the journal.
- **FR-17** — Catalog acceptance and writes serialize through the catalog head lock under READ COMMITTED and REPEATABLE READ. If acceptance wins the lock, a writer holding the older revision is refused; if the writer wins, acceptance waits until that writer’s transaction ends. No writer commits against an older revision after a newer acceptance has committed.
- **FR-18** — A catalog acceptance can wait for running writers, sets a timeout, and may be retried; an optional queue keeps it from starving under constant write load.
- **FR-19** — A writer may pass an expected version and the write is refused if it differs; a change that alters no value writes nothing and does not raise the version.
- **FR-20** — Errors are of defined kinds (invalid, endpoint violation, has edges, key conflict, version conflict, catalog changed, retry, not found, unavailable), each with a stated retry rule.
- **FR-21** — Cross-row rules lock the parent object or run serializable; a deferred trigger under READ COMMITTED alone is never reported as database enforcement.
- **FR-51** — A caller can apply several operations as one atomic group that commits or fails as a whole, with one origin and one catalog check; a failure names the failing operation. *(P1)*
- **FR-54** — A caller can give a group a request identifier so that retries within its protected replay lifetime return the complete original ordered results and change nothing, including all-no-op groups and concurrent identical requests. Reusing the identifier with different inputs is refused. After eligible result expiry, retained request identity yields explicit expiry/conflict rather than silently reapplying the group. *(P1)*
- **FR-55** — A caller can run any operation or group inside a transaction it controls, see its effects there, and roll it back; a rolled-back operation leaves no object, edge, key, journal row, tombstone, request record or lock. *(P1)*

### Subsystem: Journal and history

- **FR-22** — Every change to an object or edge writes journal rows in the same transaction, and a failure to write them fails the change.
- **FR-23** — A journal row records the entity, the version, the operation, the property and its old and new value, the catalog revision, and an origin that carries the actor the caller asserted and the database role, which comes from the database and never from the caller.
- **FR-24** — A deployment can require that every change be journaled, including a change made by plain SQL, by having the database write the journal.
- **FR-25** — A consumer can read the journal incrementally, in a stable order, without missing a row that commits late.
- **FR-26** — A record can be reconstructed as of any version from its journal, interpreting each value with the definition in force when it was written.
- **FR-27** — The journal is append-only for every role truss or a host recognizes, is partitioned by time with no default partition, and is trimmed only by dropping whole partitions.
- **FR-52** — Any publisher of the journal to a downstream copy preserves the change feed contract: every committed change included once in a forward scan in a stable order, deletes carrying the old record, catalog revisions before the changes that use them, replayable delivery after restart, and retention that waits for registered consumers. Transport replay may deliver a change again; a downstream copy applies it once using durable deduplication and advances its applied position atomically with its state changes. *(P1)*
- **FR-53** — The lag of a downstream copy is observable: each consumer's position is recorded, and the age of the oldest change it has not applied can be read. *(P1)*

### Subsystem: Reads and traversal

The direct read and traversal requirements below are convenience operations and performance targets. The query integration exposes the full Weft query surface, including future coverage through compatible Weft upgrades; these operations do not define a SQL subset.

- **FR-28** — An object is read by identifier or by key, and the result carries its version and its catalog revision.
- **FR-29** — Objects of one type are listed in keyset pages with a required limit and a marker that says whether more remain; the cost of a page does not depend on the number of other types.
- **FR-30** — The edges of one object are listed, bounded, in a stable order, with the same marker. *(P1)*
- **FR-31** — A traversal of one to three hops from an object returns related objects within the latency target. *(P1)*
- **FR-32** — The types of the catalog can be enumerated, with their properties, keys and relationship endpoints, from one catalog revision.

### Subsystem: Enforcement reporting

- **FR-33** — Every UMF assertion has an enforcement status of database, engine or none, a rule name, and the evidence for it.
- **FR-34** — A statement of what truss supports names the PostgreSQL version and UMF version and links the executable evidence.
- **FR-35** — A database-level guarantee is reported only if the guarantee holds for a caller that bypasses the engine; otherwise it is reported as engine enforcement.

### Subsystem: Conformance and portability

- **FR-36** — The storage layout, the journal, the catalog revision steps and the mutation protocol are specified as contracts that do not depend on a programming language.
- **FR-37** — A conformance corpus, held as data, gives the expected results, state, journal and report for each case; expected SQL is informative only.
- **FR-57** — Truss is available as a Rust command-line interface and as embeddable Python, TypeScript and Go modules. Each host uses its platform's native PostgreSQL driver and exposes the CONTRACT-015 operation set. Each host ships a command-line program with one identical interface, and the same end-to-end corpus cases run against all four for every operation a host advertises. A host contains no UMF interpretation, SQL composition or value decoding of its own; that computation is consumed from Weft (ADR-010).
- **FR-38** — The first-release Python implementation verifies its required behavioral corpus on a named PostgreSQL version against independent expected results and native state/journal/transaction observations. TypeScript maintenance and bidirectional interchange are deferred correctness work; an eventual interchange claim must show each real implementation reads the other's writes in both directions against independent expectations.
- **FR-39** — The layout declares a version, and an implementation refuses a database of a different major version.
- **FR-40** — The layout DDL and its check pass on every supported PostgreSQL version.
- **FR-50** — An implementation reads UMF so that it accepts and rejects the same documents, with the same diagnostics, as the reference validator, shown by corpus cases that give each document's expected diagnostics.

- **FR-56** — Truss’s internal physical layout is described in a versioned UMF artifact and generates reproducible database-bootstrap SQL, with every required physical object accounted for and unsupported generation explicitly reported. The generated layout must pass catalog-parity and behavior checks before replacing the checked SQL baseline.

### Subsystem: Host integration

- **FR-41** — A host may add its own tables, functions, roles, triggers and row-level security in its own schema, and may not change a truss column, key or constraint. The contracts say which are permitted. An installation administrator may explicitly acknowledge exact existing platform grantees under a retained deployment trust policy. Installation and later supported lifecycle/migration operations preserve their native access, identify disallowed grants in a contained refusal, and keep ordinary caller authority and separately protected guarantees explicit. Strict defaults remain; role names alone never prove platform control.
- **FR-42** — Writes can be governed by database role grants: a host can assume a role per transaction, and truss records the assumed role in the journal.
- **FR-43** — truss embeds on a host-supplied PostgreSQL connection and preserves caller transaction ownership. Connection pool provisioning and operation belong to the host. Truss keeps no mutable session dependency across completed transactions and supports parameterized execution without requiring persistent prepared statements. No pooler-specific latency threshold is a product acceptance gate.
- **FR-44** — The layout and its protocols work on an embedded PostgreSQL for development and tests, with the same DDL as a server.
- **FR-48** — A deployment can give database roles read or write access per UMF module, enforced by the database, without changing the layout's tables or constraints; with the layer unused, truss behaves as without it. *(P1)*
- **FR-49** — A relationship may name a type in another module. Such an edge is visible only to a role that can read the relationship's module and both endpoints' modules. *(P1)*

### Subsystem: Property graph profile (proposed)

These requirements describe a profile with no UMF catalog (ADR-011). FR-1 to
FR-21 and FR-26 to FR-35 apply to the UMF engine, not to it; FR-22, FR-23, FR-25,
FR-39, FR-41 and FR-43 apply to both.

- **FR-58** — An application can store nodes and edges, each with a string id it chooses, a type label and scalar properties, in a named graph, without accepting a UMF catalog. A new type label or property name adds rows only. *(P1)*
- **FR-59** — An application can apply up to 100 node and edge puts and deletes as one atomic change, each with an optional expected version (none, absent, or exactly n). A refusal changes nothing and names the first failing change and the reason. A node with edges cannot be deleted, and an edge's endpoints must be existing nodes, enforced by the database. *(P1)*
- **FR-60** — An apply carries a receipt key. Repeating it with the same changes returns the original receipt and changes nothing, including under concurrency; repeating it with different changes is refused. *(P1)*
- **FR-61** — A node or edge is read by id with its version, and the edges of a node are listed by direction (out, in, both) and optional type, bounded, in byte order of the edge id. *(P1)*
- **FR-62** — Every change writes a revision in the same transaction, recording the asserted actor and the database role, and an entity's revisions can be read newest first. *(P1)*
- **FR-63** — Each committed apply has a revision number, dense and in commit order within its graph, and a reader can fetch whole commits after a revision without ever skipping one that commits late. *(P1)*
- **FR-64** — The profile installs into a schema whose name the host chooses, with an owner role and a runtime role that can only call its routines, on a host-supplied connection in a database shared with the application. Installation never runs implicitly, and an inspection reports whether ownership, grants and routines match the release. *(P1)*

### Non-functional requirements: proportional resource control

RES-01 (P0). Publish and enforce practical input, individual-value, page, batch, iteration and concurrency limits and deadlines for supported operations. Refuse unsupported or over-limit work explicitly without truncating meaning. Preserve native integrity, exact values, current authority and transaction safety. Declare the tested workload and exclusions; do not claim a hard total-process memory ceiling from application counters.

RES-02 (P0). Qualify the baseline on maximum admitted workloads and limit/failure boundaries, recording peak process memory, latency and recovery behavior on the actual supported tuple. A regression against a published operating limit requires remediation; a missing private allocation hook does not itself constitute a failure.

RES-03. Use supported maintained infrastructure for PostgreSQL transport. Custom wire handlers, private transport/parser hooks, driver forks or baseline replacement require the documented necessary-deficiency proof, simpler-remedy comparison and owner-approved ADR described above. The baseline release requires no such work when supported APIs satisfy its acceptance cases.

RES-04. Strict transport accounting is optional. Require it only after separate owner adoption of a concrete consumer outcome, threat model and measurable guarantee. Tests and implementation proposals cannot independently strengthen product scope or make optional instrumentation a baseline release gate.

RES-05 (P0). The trusted Truss engine owns semantic validation. A required database check must identify the integrity, concurrency or isolation failure it prevents and justify its cost and complexity on representative workloads. Independent database replay of the engine's complete semantic validation or history construction is not a baseline requirement.

RES-06 (P0). Reuse one immutable application-memory schema per selected revision, with efficient indexed field/type lookup and no schema reconstruction per record. Invalidate or replace the selection when its catalog identity changes; reject a stale write rather than use an old schema. Bound cache memory using declaration counts and sizes, retained copies and measured peak memory. Qualify cold initialization and warm reuse on real schemas and the complete declared stress matrix; report unsupported scope explicitly.

Owner decision — 2026-10-11: the Python release uses practical stock-PostgreSQL input/row/carrier limits, bounded queries and supported deadlines. Remove custom tracing, metrics and exact native allocation/cumulative-work instrumentation from this release. Keep basic safe logging and product correctness, authorization, transaction and retry guarantees.

## Acceptance Test Sketches

Validation-placement acceptance (RES-05/06): document each operation’s statement purpose, cardinality, indexed access, byte copies, retained state and asymptotic cost. Remove redundant replay and quadratic accumulation before calling the audit complete. Load a schema once, process a batch and repeated operations, and verify that schema parsing/index construction does not grow with the record count. Exercise a revision change and a concurrent stale writer, current permission changes, invalid values, key conflicts, journal failure and rollback. Use resource analysis to establish efficiency; qualify correctness and capacity once on the final candidate with Pizza, Northwind, catalog and every unchanged stress workload. Record observed timings without treating repeated timing runs as proof of efficient design. Correct behavior does not require the database to reproduce the complete engine validation or history payload.

Resource acceptance (RES-01–04): exercise each published maximum and one-over input/value/page/batch/concurrency limit, long-running and lock-wait deadlines, large individual values and maximum supported fanout. Observe peak process memory and latency on the pinned supported tuple. Failures preserve prior caller work or retain explicit uncertainty; no truncation, premature pool reuse or blind write retry is permitted. Baseline qualification uses stock supported driver APIs; absence of custom wire hooks and unrun optional strict-profile tests cannot fail release. Review any proposed custom transport against a reproduced necessary deficiency and owner-approved ADR before implementation.

| Requirement | Scenario | Input | Expected Output |
|-------------|----------|-------|-----------------|
| FR-47 | Revision origin | Accept a revision as role `w` with actor `a` | The revision records actor `a` and role `w`; a role sent by the caller is ignored |
| FR-1, FR-8 | Reject a bad set | Two documents, one failing UMF validation | Neither accepted; the report names the failure; no row written |
| FR-3 | Unknown endpoint | A relationship naming a type no document defines, under each policy | Reject; provisional type reported; or relationship skipped and reported as a loss |
| FR-5 | Tightened rule | A revision shortening a text limit, with 3 objects over it | Rejected; the 3 objects listed |
| FR-7 | No DDL | Accept a revision that adds a type, a property and a relationship, with sixteen writers running | No table, partition or index created; writers not blocked beyond the head-row wait |
| FR-10, FR-11 | Exact values and retention | The value corpus plus a field the schema does not define | Every value reads back exactly; the extra field is retained and reported |
| FR-55 | Roll back | Apply a group inside a caller's transaction, read its effects, roll back | The effects were visible inside the transaction; afterwards no row, journal row, tombstone, request record or lock remains |
| FR-54 | Idempotent group | Apply a group with request id `r`, then again, then concurrently twice, then with different inputs | The repeat returns the original results; the concurrent pair applies once; different inputs are refused |
| FR-51 | Atomic group | Apply a create, an update and an edge as one group where the edge's target is invalid | Nothing in the group takes effect and the error names the edge's index |
| FR-52, FR-53 | Feed | Publish through a consumer, restart it from an earlier position, delete a record, accept a revision | The forward scan includes every change once in order; replay after restart may repeat deliveries, but durable downstream deduplication applies each change once; the delete carries the old record; the revision arrives before the first change that uses it; the consumer's lag is readable |
| FR-50 | UMF reading | Run the corpus's UMF cases through a second implementation's reader | Same validity and the same diagnostics, by severity, code and path, as the reference |
| FR-48, FR-49 | Module access | Give role `a` module `sales` and role `b` module `billing`, with a link between them | Each sees only its module; the link is seen only by a role that reads both |
| FR-45, FR-46 | Repeat an import | Import 51 records with source facts, correct one, delete one, import again | Nothing changes, the deleted record stays deleted, each imported record still names its load and source facts |
| FR-12, FR-13 | Keys and endpoints | A second object with the same key; an edge to a missing or wrongly typed object; delete of an object with an edge | Each refused by the database with its error kind |
| FR-17 | Stale writer | A write that read revision N while revision N+1 is accepted, under READ COMMITTED and REPEATABLE READ | When acceptance wins the head lock, the stale write is refused as catalog changed or retry. When the writer wins, acceptance waits for its transaction to end before accepting N+1 |
| FR-22, FR-23 | Journal | Change two properties of one object as role `w` with actor `a` | Two rows with old and new values, the same version, origin actor `a` and role `w`; a forced journal failure leaves the change unmade |
| FR-24 | Plain SQL | Update an object with plain SQL in journal-trigger mode | A journal row is written |
| FR-25 | Late commit | An older transaction still open when a newer one commits | The consumer's read withholds the newer rows until the older transaction ends, then returns both in order |
| FR-29 | Listing | List a type with 3 objects and one with 200,000, at 10 and at 1,000 types | Same page cost; the marker says whether more remain |
| FR-33 | Enforcement report | The corpus model | Every assertion has a status; a rule that only the engine enforces is not reported as database enforcement |
| FR-38, FR-40 | Python corpus on advertised profile | Required Python behavioral corpus and DDL on the named supported profile (currently PostgreSQL18.6) | Required cases and DDL checks pass for that profile; other versions and interchange remain unclaimed |

## Technical Context

This section retains initial spike context; it is not the current release checklist.
The current Python runtime and installation profile are documented in
[the Python package](../../../packages/python/README.md).

- **Language/Runtime**: Python is the first-release public interface under accepted ADR-003 (2026-10-09). ADR-010 (2026-12-03) adds thin Rust CLI, TypeScript and Go hosts over Weft. Weft supplies all shared computation in Rust and consumes UMF's Rust core (UMF ADR-006). The current Python package still embeds UMF JavaScript in V8 until those operations reach it through Weft.
- **Key Libraries**: Weft (Rust, with Python, WASM and C ABI bindings), which consumes UMF's Rust core (ADR-010). At the time of the spikes Truss used UMF's TypeScript library 0.7.0 (ADR-001 D4, superseded).
- **Data/Storage**: PostgreSQL. The adopted layout is one object table with a key table and no per-type DDL (ADR-002). Tested on PostgreSQL 16.2 and 17.9; 18 and managed PostgreSQL services are unverified. The minimum supported version of 16 is proposed.
- **APIs**: none yet. The contracts (`02-design/contracts/`) define the tables and protocols; the query and mutation engines are later.
- **Platform Targets**: Linux and macOS; Bun first, Node support provisional (ADR-001).
- **Scale**: measured at 200,000 objects and 400,000 edges across 10, 100 and 1,000 types (SPIKE-003). No larger size has been measured.

## Constraints, Assumptions, Dependencies

### Constraints

- **Technical**: PostgreSQL only. UMF semantics are UMF's. Values are read as text and parsed exactly. Every layout change that affects a second implementation needs a layout version.
- **Business**: pre-build; no consumer outside the maintainers yet.
- **Legal/Compliance**: none identified.

### Assumptions

- Teams that need this already run PostgreSQL and maintain UMF or TableSpec schemas (owner report; wider validation pending).
- A catalog revision is rare compared with writes, so a brief wait for running writers is acceptable.
- A layout of about 70% more disk than a partitioned one (key table separate) is acceptable (SPIKE-003; reversal condition in ADR-002).

### Dependencies

- UMF core and its TypeScript library, for validation and import.
- A PostgreSQL that supports the version checks and row-level features the contracts name.
- The conformance corpus, which has to be built from SPIKE-002's inputs before any conformance claim.

## Risks

| Risk | Probability | Impact | Mitigation |
|------|-------------|--------|------------|
| Provisional layout points change after a second implementation depends on them | Medium | High | Layout versions; the corpus carries the version; re-pin by a recorded decision |
| The corpus is too thin to catch divergence | Medium | High | Retain independently expected Python behavioral cases for advertised semantics; defer interchange until a second implementation exists; add a relevant case for a behavior change |
| Catalog acceptance starves under constant write load | Medium | Medium | Bounded lock admission and explicit pre-effect refusal; no automatic retry loop |
| Layout is slower than a hand-designed schema at the target scale | Medium | High | Measure the 2× bar at production size; reversal conditions in ADR-002 |
| Measurements are not representative: one loaded machine, two embedded engines, no managed service | High | Medium | Re-run the harness on a quiet machine, on PostgreSQL 18 and on a managed service before fixing the targets |
| Foreign-key and unique checks reveal that a row exists in a hidden row-level-security scope | Low | Medium | Documented in the contracts; the host decides how to report |
| A second implementation's needs leak into truss's tables | Medium | Medium | Extension rules; host cases tagged `x-<host>` |

## Open Questions

- [ ] What scale should truss commit to, if any: the proposal is up to about 10^9 objects, unmeasured above 2×10^5? — blocks the scale and latency targets, ask the owner.
- [ ] Are the proposed absolute latency targets (1 ms read, 3 ms write, 20 ms enumeration) the right bar? — blocks FR-29 to FR-32 acceptance, ask the owner.
- [ ] Which PostgreSQL versions are supported: minimum 16, and 18? — blocks FR-40, ask the owner.
- [ ] Is the unexplained read tail on the edge-limit table at 1,000 relationships a defect? — blocks the multiplicity design in FR-14 being final; re-run SPIKE-003 E1b.
- [ ] How are `json`-like properties represented in UMF core? — blocks FR-10 for that value family, ask the UMF maintainers.
- [ ] Confirm the property-graph profile decisions in ADR-011 (separate profile, Weft-first release order, profile-scoped mutation qualification) and FEAT-009's open questions. — blocks FR-58 to FR-64, ask the owner.

## Success Criteria

- Every first-release Python P0 requirement has a passing acceptance scenario on the advertised PostgreSQL profile (currently18.6); other engine/version support is not implied.
- The required Python behavioral corpus exists and the Python implementation passes it on its named supported profile. A second implementation and full interchange qualification are later deliverables, not first-release gates.
- The enforcement report is verified for every assertion in the corpus, with no assertion unclassified.
- Performance campaigns and proposed latency targets are deferred until a concrete adopter workload requires them; any advertised performance claim must have measurements on its named profile.
- At least one consumer outside the maintainers runs it.

## Portable action plans and frozen-manifest UPDATE — owner direction, 2026-10-13

The owner selects SQL compilation to portable action plans, built against the existing `umf.actions` extension. The first implementation slice is a queued bulk UPDATE over one logical Record type with literal or typed parameter assignments and a frozen work manifest. This is a new governed slice; existing read/compiler or transactional-action evidence does not qualify it.

UMF owns action declarations and reusable plan/manifest semantics; Weft owns SQL meaning, model resolution and compilation; Truss owns qualified mutation execution; the host owns durable queue storage, scheduling and workers. Ashlar may consume committed Truss changes through its existing publication path. A future Ashlar or other action executor requires separate capability and native qualification; multi-backend atomicity is excluded.

- PAP-TRS-01: Execute the first frozen-manifest UPDATE through qualified `umf.actions` invocations over Truss's protected mutation path. Do not implement a competing SQL parser, UMF resolver or action semantic authority.
- PAP-TRS-02: Materialize selected keys, target versions and exact proposed values under one qualified coherent read basis; seal the complete bounded manifest before work becomes runnable. Incomplete selection must not appear as complete reviewed work.
- PAP-TRS-03: Execute bounded atomic batches with explicit partial-job outcomes, current authorization and version/conflict checks. Stale, deleted or key-rebound targets cannot redirect a retained invocation to a different entity.
- PAP-TRS-04: Persist complete batch replay outcomes atomically with graph effects and journal/outbox facts where selected. Original identity lookup/reconciliation must survive worker restart and ambiguous commit acknowledgement; no fresh-token retry may duplicate uncertain work.
- PAP-TRS-05: Host cancellation stops future batch admission; it does not undo committed work or assert rollback for an in-flight unknown outcome. Manifest review/results require their own read authorization.

## Bulk UPDATE contract and story allocation — 2026-10-13

Contracted first slice: `umf.actions.plan/1`, `umf.actions.manifest/1`, `umf.actions.bulk/1`, built against core0.8.0/actions0.1.0 and the existing tx/1 invocation. The first executable subset is required one-valued boolean/integer/string Fields; null/nullable, decimal and other scalar mutation domains are explicit refusals for this proof, not losses of preserved UMF meaning.

| Story | Owned output | Design/test allocation |
| --- | --- | --- |
| US-046 | 5 planned criteria: bulk-update-materialize-frozen-update | TD-046 / STP-046 |
| US-047 | 7 planned criteria: bulk-update-execute-atomic-update-batches | TD-047 / STP-047 |
| US-048 | 8 planned criteria: bulk-update-recover-queued-update | TD-048 / STP-048 |
| US-049 | 5 planned criteria: bounded-action-gateway prerequisite | TD-049 / STP-049 |

The machine-readable bulk allocation is a separate new-slice inventory; planned rows are not passed coverage. Every story/criterion has one primary test allocation and retains its original canonical citation.

These consolidated bulk drafts preserve earlier planning. Current owner amendments
exclude custom instrumentation and mandatory formal/receiver qualification from
release gates; see the explicit scope amendment in CONTRACT-013. Historical
component claims without retained evidence remain unverified. Existing implemented
gateway/authority components must be reused rather than replaced.

## Owner decision — forward migrations to the latest release, 2026-10-21

This decision supersedes the 2026-10-18 withdrawal of predecessor installation
upgrades. Truss supports one application runtime: the latest release. Previous
releases are supported solely by migrating their databases forward to the latest.
There is no obligation to keep older runtimes, APIs, compiler cohorts or source
admission paths operational. Retaining migration recipes and preservation tests
must not create permanent old-runtime compatibility branches.

UMF 0.10.0 is the initial migration baseline; pre-0.10 compatibility is excluded.
The first qualified path starts at Truss v0.0.44 and ends at the migration-enabled
current release. Subsequent releases MUST preserve a forward path from every
installation admitted to this migration lineage. Skipping releases MUST work
through the latest migration tooling, using immutable ordered recipes as needed,
without running intermediate application versions. No age-based migration expiry
or reset requirement is implied. Future source-format changes require explicit
conversion and retained-meaning preservation before release.

Every future release MUST classify changes to installed routines, storage,
privileges, encodings and metadata meaning. It MUST ship and qualify the required
forward path, or prove that the exact existing installation requires no migration.
A release that strands an admitted database MUST NOT ship. Unknown, modified or
unsupported source installations refuse without effects; failure or uncertain
commit must preserve recovery custody. Migration MUST preserve existing data,
accepted source bytes, unknown extension content, identities, history, receipts,
feed continuation and acknowledgments, or provide an explicit verified semantic
conversion. Successful upgrade admits only the latest runtime; old runtimes must
refuse before application effects.

Operators invoke migrations explicitly with administrative authority. Fresh
installation continues to refuse existing data; application startup does not
upgrade, reset or rewrite a database. Live catalog evolution and historical reads
remain supported by the latest runtime. Downgrades and parallel old-runtime
operation are excluded. Recovery uses a forward fix or a tested backup restore;
a restored older database is eligible for migration, not supported old-runtime
operation. Historical release claims retain their original scope.

See the restoration plan for implementation gates. This decision
specifies required behavior; it does not claim that migration tooling is shipped.
