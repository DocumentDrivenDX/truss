---
ddx:
  id: ADR-011
  type: adr
  activity: design
  status: proposed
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
    - id: ADR-008
      kind: informed_by
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: CONTRACT-016
      kind: informed_by
---

# ADR-011: A simple property-graph profile in a schema the host names

| Field | Value |
|-------|-------|
| Status | **Proposed**; D1, D3 and D5 need an owner decision (see "Owner decisions") |
| Date | 2026-12-07 |
| Decider | Project owner |
| Drafted by | Claude Code agent, from Batten's `graph.Backend` (DocumentDrivenDX/batten PR 26, branch `claude/wb-graph-3a9bc7`) |
| Related | [ADR-002](ADR-002-storage-strategy.md), [ADR-005](ADR-005-complete-group-request-receipts.md), [ADR-008](ADR-008-trusted-embedding-host.md), [ADR-010](ADR-010-thin-hosts-over-weft.md), [CONTRACT-015](../contracts/CONTRACT-015-host-interface.md), [CONTRACT-016](../contracts/CONTRACT-016-property-graph.md), [FEAT-009](../../01-frame/features/FEAT-009-property-graph-profile.md) |

## Problem

Batten (CONTRACT-018 `batten.data.graph/1`) needs a property-graph store on
PostgreSQL 18 (local pgserver, and Lakebase on Databricks). It consumes
`umf-truss` from PyPI. The Batten team relays the owner's position that this use
case is the point of Truss. Batten's `graph.Backend` protocol needs:

- string node and edge ids, a type label, and free-form scalar properties, with
  no UMF catalog to accept first;
- atomic `apply` of `PutNode`, `PutEdge`, `DeleteNode` and `DeleteEdge`, each
  with an `expect` version (None: no check; 0: must not exist; n: at version n);
- idempotent receipts by `receipt_key`, refusing a replay whose changes differ;
- `edges(node, out|in|both, type, limit)` in byte order of the edge id;
- per-entity `history(entity, limit)`, newest first, as `Revision` rows
  (revision, entity, kind, operation, version, actor, at, properties);
- `feed(after_revision, limit)`, whole commits, oldest first;
- a caller-supplied psycopg connection and an installable schema with a
  configurable name and `<schema>_owner` / `<schema>_runtime` roles, sharing the
  application database (Batten ADR-021 uses the same pattern for its own store).

### What `umf-truss` 0.0.56 covers today

Evidence: `packages/python/src/truss/` at tag `v0.0.56` (commit `bad2cbf8`).

| Batten need | Nearest existing surface | Gap |
|---|---|---|
| String node ids | UMF keys in `object_key_bucket`; objects keyed by `bigint` from `truss.id_seq` | A node id is a UMF key of a catalog type; a catalog must be accepted first |
| String edge ids | `truss.edge.id bigint`; no edge keys (`key_tombstone` allows only `key_num = 0` for edges) | **Missing.** Edges have only native numeric ids |
| Free-form type label | One `type_def` / `rel_def` per type, created by catalog acceptance | Every new type is a catalog revision through UMF admission (embedded V8 today) |
| Free-form scalar properties | `props` keyed by catalog property id; unknown names go to `retained` and are reported as unbound (FR-11) | Free-form properties would all be "unknown data"; misuses FR-11 |
| Atomic multi-change apply | `CatalogReferenceAssembly.apply_in_transaction` (`groups.py`: `CreateObject`, `UpdateEdge`, `Delete`, …, `expected_version`) | Exists, but needs catalog definition pins; there is no "put" (create-or-replace); `mutations()` returns `CapabilityUnavailable` |
| `expect` = 0 / n | `expected_version` on update/delete; `KeyAbsent` precondition | Partial: "must not exist" needs a key precondition per type |
| Receipts by key | ADR-005 `RequestIdentity` + `request_receipt` table; `RequestConflict` on changed input | Exists for groups; scope identity is an authority-namespace, not a plain key; retention/expiry rules apply |
| `edges(node, dir, type, limit)` | `page_edges_in_transaction` (`edge_read.py`): one relationship, `outgoing`/`incoming`, order key then native id | No `both`, no "any type", no string-id order |
| `history(entity, limit)` | `NativeHistoryCapability.page_history_in_transaction` (`history.py`): numeric `HistoryEntity`, opaque exact bytes, oldest-first pages | Needs decoding of retained events into post-images; no newest-first; numeric ids |
| `feed(after, limit)` | `NativeFeedCapability.read_feed_in_transaction` (`feed.py`): registered consumer, opaque cursor, xid watermark, acknowledgement | Consumer registration and ack model, not an integer `after`; opaque bytes |
| Receipt visibility | `receipt_visibility.py`: `ReceiptIncluded` for a registered feed consumer | Not needed by Batten |
| Caller connection | `PsycopgHost` + `TransactionHandle`; host owns pool and outer transaction (FR-43) | Covered |
| Configurable schema and roles | Schema fixed: `CatalogReferenceAssembly` refuses `schema != 'truss'` (`catalog_runtime.py:303`); about 70 installed SQL files name `truss.` literally | **Missing** for the whole engine |
| Mutation exposure | AGENTS.md and ADR-010 D5: mutation APIs stay unexposed until installed call, role, ACL and dependency closure is qualified | The protected-admission profile is incomplete ("seven-body installed profile remains missing") |

Mapping Batten onto the UMF engine would need edge keys, a generated UMF
document per graph, free-form properties stored as retained data, a
configurable schema across the whole installed runtime, decoding of history and
feed bytes into revisions, and the protected-admission closure. Each is a large
open item on its own.

## Decision

### D1. A separate, fixed property-graph profile (needs owner decision)

Truss adds a **property-graph profile**: a small fixed layout and a set of
installed routines for nodes, edges, commits and revisions. It does not use the
UMF catalog tables, the UMF admission path or the protected-admission engine. It
installs into its own schema and can coexist with a UMF installation in the same
database.

The profile keeps Truss's observable guarantees:

- No DDL per type: a new type label or property name adds rows only (ADR-002 goal 1).
- Every change is recorded in the same transaction, with the asserted actor and
  the database role (FR-22, FR-23). Recording does not depend on whether the
  consumer reads history.
- Values round-trip exactly as JSON scalars (FR-10, within the JSON value family).
- Endpoint existence and "a node with edges cannot be deleted" are enforced by
  the database (FR-13), not only by the routine.
- The change feed never skips a late commit (FR-25).

It deliberately does not claim UMF typing: type labels and properties are not
validated against a UMF schema, and the enforcement report for a graph is
"no UMF assertions". Binding a graph to an accepted UMF catalog later is
possible without changing the public surface (see "Conditions that would
reverse or modify").

### D2. Semantics live in installed routines; hosts stay thin

All behavior (preconditions, versions, receipts, ordering, history, feed) is in
PL/pgSQL routines installed in the profile's schema. A host call is one
statement that calls one routine with exact text parameters and returns one
JSON text value. This is ADR-010 D1 part 2, "installed database routines", and
keeps the per-host code to an envelope and a result check.

### D3. Weft owns the operation pairs (needs owner decision on release order)

Each graph operation is a CONTRACT-015 operation (`graph.install`, `graph.inspect`,
`graph.apply`, `graph.get_node`, `graph.get_edge`, `graph.edges`,
`graph.history`, `graph.feed`) with a Weft compile/check pair in Weft's
`truss_host` module, as ADR-010 D2 requires. The compile step quotes the
configured schema and role names, binds parameters and emits the single routine
call (or the install statements). The check step verifies shape and maps
outcomes. The Python host is first, then the other three hosts, each with its
own corpus receipt.

Recommended order: the Weft pairs land first, and Truss 0.0.57 requires the Weft
release that carries them (expected `umf-weft` 0.4.59). The alternative, Python
first with a later move to Weft, is faster by one Weft release but is the drift
ADR-010 D3 forbids; it is listed under "Owner decisions".

### D4. One serialized commit counter per graph

`apply` locks the graph's head row (`FOR UPDATE`) before it writes and takes
the next revision as `head + 1`. Because the lock is held to commit, revisions
commit in order with no gaps; a rolled-back apply leaves the counter unchanged.
`feed(after, limit)` can then use the integer revision safely. Writers to one
graph serialize; writers to different graphs do not.

### D5. Mutation exposure is qualified for this profile on its own (needs owner decision)

AGENTS.md forbids exposing mutation APIs before installed call, role, ACL and
dependency closure is qualified. That rule was written for the UMF engine's
protected admission. This ADR proposes that the graph profile satisfy it with
its own, smaller closure check, shipped as a test and as an inspection the host
can run:

- every routine is `SECURITY DEFINER`, owned by `<schema>_owner`, with a pinned
  `search_path`;
- `EXECUTE` is revoked from `PUBLIC` and granted only to `<schema>_runtime`;
- `<schema>_runtime` holds no table, sequence or schema `CREATE` privilege;
- no other role holds privileges on the schema's objects, except grantees the
  installer explicitly tolerates (FR-41);
- the installed routine bodies and their dependencies match the release
  manifest digests.

Until the owner accepts D5, the graph profile's mutation operation stays
unexposed, as for the UMF engine.

## Owner decisions

1. **D1 placement.** Recommended: separate profile. Alternative: map Batten onto
   the UMF engine (needs edge keys, configurable schema for the whole runtime,
   generated catalogs and protected-admission closure first).
2. **D3 release order.** Recommended: Weft pairs first, `umf-truss` 0.0.57 on
   `umf-weft` 0.4.59. Alternative: Python first in 0.0.57, Weft move in a later
   release, recorded as a temporary ADR-010 deviation.
3. **D5 mutation gate.** Recommended: profile-scoped closure qualification as
   above. Alternatives: wait for the full protected-admission profile, or ship
   `graph.apply` as explicitly experimental and unqualified.

## Why We Chose This

### Over mapping Batten onto the UMF engine

It would block Batten on the largest open items in the project (edge keys,
schema configurability across about 70 SQL files, protected admission), and it
would store free-form properties as "retained unknown data", which is what
FR-11 reports as a defect, not as normal data.

### Over a Python-only implementation

Batten needs Python now, but ADR-010 says hosts own no semantics. Putting the
semantics in installed routines makes the Python code an envelope either way;
the only question is whether that envelope is in Weft or in Python (D3).

### Over a sequence-allocated revision with an xid watermark

The existing UMF feed uses `(xid, seq)` and a safe watermark, which needs opaque
cursors. Batten's contract is an integer `after`. A per-graph head-row lock
gives a dense commit-ordered integer at the cost of serializing writers within
one graph.

## Consequences

**Good**: Batten can adopt Truss in one release; the profile works with a
caller-named schema from the start; each host gains it by adding one Weft pair
per operation; the routines are the single implementation.

**Trade-offs**: Two storage layouts in one product. No UMF type checking for
graph data. Writers to one graph serialize. Properties are stored per entity as
one JSON object, with history recording the full post-image per revision, so
the profile is entity-oriented in its physical rows; Truss's
property-oriented logical model applies to the UMF engine, not to this profile.

**Drift signals to watch**: graph semantics appearing in a host instead of a
routine; per-type tables or indexes; a feed revision allocated outside the head
lock; mutation exposed without the D5 check.

## Assumptions

- PostgreSQL 18.6 is the supported engine (current Truss support). Lakebase's
  PostgreSQL version and its role and grant behavior are unverified.
- One writer lock per graph is fast enough for Batten's workloads. Invalidated
  by a measured apply rate that the lock limits.
- Batten's `graph` name maps to a graph inside one schema. Invalidated if Batten
  wants one schema per graph.

## Validation

**Result**: not tested.
**Evidence**: to come from the CONTRACT-016 acceptance cases on pgserver 18.6,
run through Batten's `graph.Backend` test suite (`tests/graph/test_graph.py`)
against a Truss-backed backend.

## Concern Impact

- **Override / deviation**: none of the selected concerns is overridden. The
  profile is a deliberate exception to ADR-002's UMF-catalog storage for a
  surface that has no UMF catalog; ADR-002 is not superseded.

## Conditions that would reverse or modify this decision

1. Batten (or another consumer) needs UMF-typed graph values. Then a graph is
   bound to an accepted catalog and `apply` validates through Weft; the public
   operation set stays the same.
2. The UMF engine gains edge keys, a configurable schema and qualified mutation
   exposure. Then the profile's routines may be reimplemented over the engine
   tables behind the same contract.
