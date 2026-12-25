---
ddx:
  id: ADR-011
  type: adr
  activity: design
  status: accepted
  authoring:
    home: repo
  links:
    - id: truss.prd
      kind: informed_by
    - id: FEAT-009
      kind: informed_by
    - id: ADR-002
      kind: informed_by
    - id: ADR-005
      kind: informed_by
    - id: ADR-007
      kind: informed_by
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-006
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: CONTRACT-016
      kind: informed_by
---

# ADR-011: A graph interface over UMF records and relationships

| Field | Value |
|-------|-------|
| Status | **Accepted — owner decision 2026-12-08**; D6 to D9 record the selected options |
| Date | 2026-12-08 |
| Decider | Project owner |
| Drafted by | Claude Code agent, from Batten's `graph.Backend` (DocumentDrivenDX/batten PR 26, branch `claude/wb-graph-3a9bc7`) |
| Related | [ADR-002](ADR-002-storage-strategy.md), [ADR-005](ADR-005-complete-group-request-receipts.md), [ADR-007](ADR-007-complete-historical-record-envelopes.md), [ADR-010](ADR-010-thin-hosts-over-weft.md), [CONTRACT-006](../contracts/CONTRACT-006-change-feed.md), [CONTRACT-015](../contracts/CONTRACT-015-host-interface.md), [CONTRACT-016](../contracts/CONTRACT-016-graph-interface.md), [FEAT-009](../../01-frame/features/FEAT-009-graph-interface.md) |

## Problem

UMF plus Truss is meant to be a complete, usable graph interface. Batten's
`batten.data.graph/1` (Batten CONTRACT-018) is the first consumer that needs it
as one: an application declares UMF node and edge types and then reads and
writes nodes and edges by their string ids. Batten's `graph.Backend` protocol
needs:

- `apply(changes, receipt_key, actor, now)`: `PutNode`, `PutEdge`, `DeleteNode`,
  `DeleteEdge`, each with an `expect` version (None: no check; 0: must not
  exist; n: at version n), atomic, idempotent by receipt key, refusing a replay
  whose changes differ;
- `get_node(id)`, `get_edge(id)`;
- `edges(node, out|in|both, type, limit)` in byte order of the edge id;
- `history(entity, limit)`, newest first, as revisions with version, actor, time
  and properties;
- `feed(after, limit)`, whole commits, oldest first;
- a caller-supplied psycopg connection on the application's database (Batten
  ADR-021: one database per Databricks app, shared with the application).

Batten's SQLite store is untyped only because it has no UMF backend; its
contract says values are typed by UMF and that `node_types` and `edge_types`
name UMF types.

### What UMF and Truss 0.0.56 already provide

Evidence: UMF `spec/metamodel/umf.yaml` (relationship fields, including
`associationRecord`); Truss `packages/python/src/truss/` at tag `v0.0.56`
(commit `bad2cbf8`).

| Batten need | UMF + Truss today | Status |
|---|---|---|
| Node type, typed properties | UMF record; values in `object.props` by catalog property id | Covered |
| Node string id | UMF primary key (for example `id`); database-enforced key buckets; `lookup_key_in_transaction` | Covered within one record type |
| Edge type | UMF relationship; `rel_def`, `rel_endpoint` | Covered |
| Edge string id and edge properties | UMF `relationship.associationRecord`: a record whose fields and key describe the edge. `rel_def.assoc_type_id` exists in the layout | **Missing in the runtime**: native graph correspondence refuses association relationships (`_native_graph_correspondence.py:57`); groups cannot create or address them |
| Atomic multi-change apply | `CatalogReferenceAssembly.apply_in_transaction` (`groups.py`: create, update, delete, `expected_version`, `KeyAbsent`) | Covered, but addressed by numeric identity or alias, not by key |
| `expect` None / 0 / n on a put | Create and update are separate operations; no create-or-replace | **Missing**: key-addressed put and delete |
| Receipts refusing a changed replay | ADR-005 `RequestIdentity`, `request_receipt`, `RequestConflict` | Covered. Batten's `Receipt.revision` carries the writer revision (D6). |
| Endpoints exist; node with edges not deletable | Foreign keys with `ON DELETE RESTRICT` (FR-13) | Covered |
| `edges(node, both, any type, limit)` by id order | `page_edges_in_transaction`: one relationship, one direction, order key then native id | **Missing**: neighborhood listing across relationships and directions, ordered by edge key |
| `history(entity, limit)` newest first, decoded | `page_history_in_transaction`: exact encoded event bytes, oldest first; `reconstruct_in_transaction` | **Missing**: decoded revision view, newest first |
| `feed(after, limit)` by integer | CONTRACT-006 feed: registered consumer, opaque `(xid, seq)` cursor, acknowledgement | **Missing**: a stateless read after a position; positions are not dense integers |
| Caller connection, caller transaction | `PsycopgHost`, `TransactionHandle` (FR-43) | Covered |
| Schema and roles | `install_in_transaction(owner_role, registrar_role, …)`; per-module reader and writer roles (`configure_module_access_in_transaction`) | Roles covered; schema name fixed to `truss` (`catalog_runtime.py:303`, about 70 installed SQL files) |
| Write path for an ordinary application role | Group apply runs for module writer roles | **Not qualified**: AGENTS.md requires installed call, role, ACL and dependency closure before mutation is exposed |
| Runs on Databricks / Lakebase | Catalog preparation runs UMF validation in process through `umf-core` (Rust); no JavaScript runs; group apply's `bun_executable` argument is unused | Lakebase unqualified; catalog acceptance can run at provisioning time instead of on the app host |

## Decision

### D1. Batten's graph is a UMF catalog served by the Truss engine

There is one storage engine. A Batten graph is a set of UMF documents the
application supplies and Truss accepts as a catalog revision:

- a node type is a UMF record with a primary key `id` of type string;
- an edge type is a UMF relationship whose `associationRecord` is a record with
  a primary key `id` and the edge's fields;
- node and edge properties are the records' declared fields, typed and
  validated by UMF.

Catalog acceptance is a provisioning step (Batten's `--provision`), never run
when the application opens a graph.

### D2. Edges with identity are association relationships

An edge of an association relationship is stored as an edge row plus one object
of the association record type, created, versioned and deleted together in the
same transaction. The edge's string id is that object's key, held in the
existing key buckets. The edge's version is the association object's version.
This uses the layout's existing `rel_def.assoc_type_id` and object keys; whether
it needs further layout columns is a technical-design question.

Implementation (2026-12-08): no new columns. The edge row's `order_key` holds the
association object's key, indexed with `rel_type_id`, and the pairing is checked
at group finish. Because an endpoint move changes only the edge row, the edge's
version is the association object's version plus the edge row's version minus
one (CONTRACT-016 implementation notes).

### D3. Writes addressed by key

Group input gains key-addressed operations: put a node or edge by type and key
(create when absent, replace declared values when present) and delete by type and
key, each with an expected version of none, absent, or exactly n. They are
planned in Weft (`group.apply`, ADR-010 D2) and executed by the existing
installed group routines; a put is a create or an update at plan time, so the
journal and receipts stay as they are.

### D4. Reads Batten needs, added to the engine

- **Neighborhood listing**: the edges incident to one node, outgoing, incoming
  or both, across every relationship visible to the caller or one named
  relationship, ordered by the edge's key in byte order, bounded, with a
  continuation.
- **Decoded history**: an entity's revisions, newest first, each with version,
  operation, the asserted actor, the database role, writer revision, `changed_at`
  and the decoded values after the change (for a delete, the last values).
  Decoding is a Weft operation over the retained events (ADR-007).
- **Feed after a position**: complete committed transactions after a position in
  writer transaction order, with `changed_at` on each change. The reader neither
  registers nor acknowledges positions. It never skips a transaction that
  commits late (FR-25), reusing CONTRACT-006 ordering. The
  registered feed with acknowledgement (FR-52, FR-53) is unchanged.

### D5. Hosts stay thin

Each new operation is a CONTRACT-015 operation with a Weft compile/check pair
and installed routines (ADR-010). Python ships first; the other hosts follow
operation by operation with their own receipts.

### D6. Feed positions are opaque strings

`feed.read_after` issues opaque resume positions under the safe snapshot
watermark in CONTRACT-006. The writer revision on a group result or a history
entry identifies the producing transaction. Several changes or groups can
share it. An all-unchanged group has an empty writer revision, and replay
preserves the original revision. Batten's `feed(after)` takes a feed position
and `Receipt.revision` carries the writer revision.

### D6a. Graph times record the change (owner decision, 2026-12-11)

`changed_at` is the database wall-clock time sampled during the write. The
transaction can remain open after that sample. Feed order and resume use
positions, independently of the clock. CONTRACT-016 specifies the timestamp
sources and compatibility fields.

### D7. The schema stays `truss` for 0.0.57

The graph interface uses the fixed `truss` schema, one installation per
application database (Batten ADR-021 gives each application its own database).
The application names the owner role at installation and the module reader and
writer roles through module access. A configurable schema name is later work,
not a 0.0.57 requirement.

### D8. The module-writer write path is qualified by a scoped closure check

The AGENTS.md rule (installed call, role, ACL and dependency closure before
exposing mutation) is met for the graph interface by a closure check scoped to
the installed routines that its operations call, for a module writer and reader
role:

- each routine's owner, `SECURITY DEFINER` setting and pinned `search_path`;
- `EXECUTE` grants: only the installation's owner and the configured module
  roles, nothing for `PUBLIC`;
- no direct table, sequence or schema `CREATE` privilege for the module roles;
- each routine body and its dependencies against the release manifest digests.

The check ships as a test and as an inspection a host can run. It qualifies the
graph interface's write path only; it does not qualify the full
protected-admission profile, other mutation entry points or accepted
publication. Until the check passes in CI, the new write operations stay
unexposed.

Implementation (2026-12-08): `truss.graph_closure.inspect_graph_closure`,
qualified by a native test that runs in CI. The person wrappers the release grants
to `PUBLIC` keep that grant: they admit a caller only through
`require_person_invocation`, so "nothing for `PUBLIC`" applies to every other
routine in the closure. Routine bodies are compared with the packaged release
baseline (`_migrations/<target>.json`), which the release manifest digests pin
(CONTRACT-016 implementation notes).

#### Re-scope (ADR-015 D13, 2026-12-24)

D8 stays in force. The check is renamed the **routine closure check**, to
distinguish it from the package closure check (the quickstart job's check that
the wheel's dependency closure has no JavaScript or WebAssembly engine).

When family LP ships (plan, family LP, whose design document is
`lp-privilege-boundary.md`), its scope becomes every surviving `SECURITY
DEFINER` routine of privilege classes T, R, F, B and I, not only the graph
interface's closure, plus the row-level security policies and the table grants
of the narrowed P and M boundary. For each routine it still compares the body
digest against the release baseline, the owner, the definer flag, the pinned
`search_path` and `row_security` setting, and the `EXECUTE` ACL.

- "No direct table, sequence or schema `CREATE` privilege for the module roles"
  becomes: module roles still hold no table or sequence privilege of their own.
  They reach the policed tables only through membership of the installation's
  data reader and data writer roles, and each table's ACL equals the fixed ACL
  that the LP design grants to those two roles. Nobody but the owner has
  `CREATE` on the schema.
- For each policed layout table it checks that row-level security is enabled
  and not forced, that no other table has a policy, and that each policy's
  expression matches the baseline.
- It names `truss.graph_bulk_load` as part of the closure. That table stays
  owner-only, because `runtime_bulk_restore_surface` runs DDL text stored there.

Until LP ships, the graph-scoped check (`inspect_graph_closure`) is what runs in
CI and gates the graph write path. ADR-008 is not amended.

### D9. 0.0.57 scope

0.0.57 carries D2 to D8 for the Python host on PostgreSQL 18.6 (pgserver), on
the Weft release that adds the operation pairs (`umf-weft` 0.4.60).
Lakebase is probed and reported, not claimed. The Rust, TypeScript and Go hosts
follow operation by operation.

Rejected options: a dense commit counter (serializes all writers); a
configurable schema first (blocks 0.0.57 on about 70 installed SQL files);
waiting for the complete protected-admission profile, or shipping the write
path as experimental.

## Why We Chose This

### Over a separate untyped graph store

An earlier draft of this ADR proposed one. It would be a second storage engine
without UMF typing, contradicting Batten's own contract and Truss's purpose, and
every later need (traversal, query, enforcement reporting) would have to be
built twice.

### Over Batten generating per-edge relationships without identity

Plain relationships identify an edge by relationship and endpoints, and FR-13
allows parallel edges, so an endpoint pair is not an identity. UMF already
models edge identity and properties as an association record.

### Over a dense commit counter by default

A counter every writer must lock serializes the whole installation. The
existing feed already gives safe writer transaction order with an opaque position.

## Consequences

**Good**: One engine, typed by UMF, with enforcement reports, history, feed,
traversal and Weft queries over the same data Batten writes. Association
relationships, key-addressed writes, neighborhood reads and decoded history are
general engine features, not Batten-specific code.

**Trade-offs**: Batten must supply UMF documents and accept a catalog revision
when its types change. Association support touches catalog acceptance, groups,
history and reads. With D6, Batten's `feed(after: int)` and
`Receipt.revision: int` become strings.

**Drift signals to watch**: graph semantics in a host; Batten-only tables or
routines; a second key mechanism for edges outside the key buckets; untyped
property maps.

## Assumptions

- A Batten application can state its node and edge types as UMF records and
  association relationships. Invalidated by a Batten type that UMF cannot
  express.
- Batten node ids are unique within a node type. Batten's SQLite store makes
  them unique across the graph; FEAT-009 open question 4 covers the difference.
- Group apply needs no embedded JavaScript at write time. To confirm by test
  before Lakebase work.

## Validation

**Result**: not tested.
**Evidence**: CONTRACT-016 acceptance cases on pgserver 18.6, and Batten's
`tests/graph/test_graph.py` run against a Truss-backed `graph.Backend`.

## Concern Impact

- **No concern impact**: this extends the selected design (ADR-002 storage,
  ADR-005 receipts, ADR-007 history, ADR-010 hosts) and overrides none of it.
