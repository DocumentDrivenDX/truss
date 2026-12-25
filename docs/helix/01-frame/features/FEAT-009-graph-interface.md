---
ddx:
  id: FEAT-009
  type: feature-specification
  activity: frame
  status: draft
  authoring:
    home: repo
  links:
    - id: truss.prd
      kind: informed_by
    - id: ADR-011
      kind: informed_by
---

# Feature Specification: FEAT-009 — Graph interface over UMF

**Feature ID**: FEAT-009
**Status**: Draft; ADR-011 accepted 2026-12-08
**Priority**: P1
**Owner**: Truss maintainers; first consumer Batten (`batten.data.graph/1`)
**Covered PRD Subsystem(s)**: Graph interface
**Covered PRD Requirements**: FR-58 to FR-64
**Cross-Subsystem Rationale**: The graph interface is one workflow (write a
node or edge by its id, read it and its neighbors, follow its history and the
feed) that spans mutation, reads and the journal. Each part is owned by its
subsystem's FRs; this feature owns only the key-addressed, graph-shaped forms.

## Overview

An application that declares its node and edge types in UMF reads and writes
them as a graph: nodes and edges by their own string ids, atomic idempotent
changes with version checks, a node's incident edges, an entity's history and a
feed of committed changes. It uses the same Truss engine, catalog, journal and
enforcement reports as every other Truss data. ADR-011 records the design.

## Ideal Future State

A Batten application ships UMF documents for its graph. Its host accepts them
once at provisioning, then serves `graph.Backend` from Truss on the
application's own connection. Every apply commits whole with a receipt or
changes nothing and names the change and reason. Values are typed and exact.
Edges have ids and typed properties. History and the feed show who changed what.
The same data is available to Weft queries, traversal and enforcement reports,
and to the Rust, TypeScript and Go hosts.

## Problem Statement

- **Current situation**: Truss 0.0.56 stores UMF-typed objects and edges, but
  edges have no key, writes address entities by numeric identity, edge listing
  covers one relationship and one direction, history is encoded bytes and the
  feed needs a registered consumer (ADR-011 table).
- **Pain points**: Batten ships its graph capability over SQLite only (Batten
  ADR-017).
- **Desired outcome**: Batten's `tests/graph/test_graph.py` passes against a
  Truss-backed `graph.Backend` on PostgreSQL 18.6, and CONTRACT-016 acceptance
  passes on the Python host.

## Functional Areas

| Area | User question or job | Feature responsibility |
|---|---|---|
| Edge identity | Give an edge its own id and typed properties | Association relationships stored and addressed by key |
| Writes | Change several nodes and edges safely by id | Key-addressed put and delete in atomic, idempotent groups |
| Reads | What is this node or edge, and what touches it? | Read by key; incident edges by direction and type in key order |
| History and feed | What changed, who changed it, what is new since my last read? | Decoded entity history; feed after a position |

## Requirements

### Functional Requirements by Area

#### Edge identity

GRAPH-01 (FR-58). A UMF relationship with an association record is accepted,
and its edges carry the association record's key and fields.
GRAPH-02 (FR-58). An association edge's key is unique and database-enforced
like an object key, and its endpoints, endpoint types and multiplicity are
enforced as for any edge.

#### Writes

GRAPH-03 (FR-59). A group can put (create or replace) and delete objects and
association edges addressed by type and key, mixed with existing operations,
and commits all or none.
GRAPH-04 (FR-59). Each key-addressed operation carries an expectation: none,
absent, or exactly version n. A refusal names the operation index and the kind
(FR-20).
GRAPH-05 (FR-60). A group with a request id is idempotent under ADR-005; the
result includes each entity's new version and the group's writer revision when it changes data.

#### Reads

GRAPH-06 (FR-61). An object or association edge is read by key, with its values
and version; an edge's endpoints are returned by type and key.
GRAPH-07 (FR-61). A node's incident association edges are listed out, in or
both, for one relationship or all readable ones, bounded, in byte order of key,
with a continuation.

#### History and feed

GRAPH-08 (FR-62). An entity's revisions are read newest first with decoded
values, asserted actor, database role, writer revision and `changed_at`.
GRAPH-09 (FR-63). Committed transactions carry decoded changes with `changed_at` and are read whole after a
position in writer transaction order, never skipping a late commit and without
registering a consumer.

#### Installation and roles

GRAPH-10 (FR-64). The host supplies the connection; installation and catalog
acceptance run at provisioning, never when the application opens a graph; the
application writes as a module writer role and reads as a module reader role.
A caller is enrolled in a module by membership of its reader or writer role,
through any chain and regardless of inherit or set options; a writer is also a
reader (CONTRACT-016, [Module roles and enrolment](../../02-design/contracts/CONTRACT-016-graph-interface.md#module-roles-and-enrolment)).
After family LP the database enforces module isolation and read disclosure
through row-level security policies, while integrity within a module belongs to
the shared logic and the audit.

### Non-Functional Requirements

- **Performance**: no target set (PRD success criteria). Neighborhood listing
  must not scan edges of other nodes; the technical design names its index.
- **Security**: the module-writer write path is exposed only after the scoped
  closure check passes (ADR-011 D8).
- **Resource limits** (RES-01): page sizes 1 to 1,000; group size and value
  bounds as for existing groups. One group's operations are at most 1,048,576
  bytes as JSON, so one string property of up to 1,000,000 bytes is accepted
  beside up to 40,000 bytes of other content, and a larger one is refused
  without truncation (CONTRACT-016 "String property size"). A document body of
  about 300 KB fits.
- **Support claims**: PostgreSQL 18.6, host, driver, Weft version and corpus
  receipt. A server is qualified only by the qualification run and a CI job
  that repeats it (CONTRACT-016 "Qualifying a server"). Lakebase is not claimed
  until qualified.

## User Stories

Not yet written. One per area above, plus "Batten's graph suite passes on a
Truss-backed backend".

## Edge Cases and Error Handling

- **Self-loop**: listed once under `both`.
- **Edge to a node deleted earlier in the same group**: `endpoint_violation`.
- **Node and its edges deleted in one group**: allowed when the edge deletes
  come first.
- **Put with unchanged values**: writes nothing and keeps the version (FR-19).
- **Unknown commit after transport loss**: retry with the same request id.

## Constraints and Assumptions

- PostgreSQL 18.6 tested; 18.x at or above 18.6 admitted (ADR-012).
- The host owns the connection, pool, role and outer transaction (FR-43).
- UMF owns the meaning of records, keys and association records; Truss consumes
  it (AGENTS.md boundaries).

## Dependencies

- **Other features**: FEAT-001 (catalog), FEAT-003 (groups), FEAT-004 (journal
  and feed), FEAT-005 (reads), FEAT-008 (hosts).
- **External**: Weft operation pairs and decoding (`umf-weft` 0.4.63);
  UMF's association record semantics.
- **PRD requirements**: FR-58 to FR-64; FR-13, FR-17, FR-19, FR-20, FR-25, FR-43,
  FR-48, FR-51, FR-54.

## Out of Scope

- Untyped or undeclared property maps (open question 5).
- Feed consumer registration and acknowledgement (unchanged, FR-52, FR-53).
- A configurable schema name (ADR-011 D7).
- Multi-hop traversal and queries: already available through traversal and Weft.

## Open Questions

Resolved by the owner, 2026-12-08 (ADR-011 D6 to D9):

1. Feed positions are opaque strings.
2. The schema stays `truss` for 0.0.57.
3. The write path is qualified by a closure check scoped to the graph
   interface's routines.

Resolved with Batten, 2026-12-08 (owner decisions relayed by the Batten lead
session):

4. Batten node ids are unique across the whole graph and `PutEdge` named
   endpoints by id only; UMF keys are unique per record type. **Endpoints name
   their type**: each Batten node type is its own Truss record type, and edges
   carry their endpoint types.
5. A property not declared in the catalog is **refused**. Batten declares its
   properties in its graph settings schema, so Truss receives declared fields
   only; no free-form property map is needed for 0.0.57.

The owner also confirmed open question 2 for Batten: one Truss installation
in the fixed `truss` schema, beside Batten's own store schema in the same
database. A configurable schema name is not needed for now.

Remaining questions with Batten (recommended answer in brackets; 8 and 9 were
resolved on 2026-12-08):

6. How long are history, feed positions and request receipts retained for
   `feed.read_after` readers? [As the installation's journal retention;
   Batten reads stay within it.]
7. Re-creating a deleted id: the installation's `key_reuse` setting defaults to
   `forbid`. [Batten installations set key reuse to allowed; the re-created
   entity starts a new history.]
8. Batten's store raises the version on an unchanged put; FR-19 does not.
   **Resolved 2026-12-08: follow FR-19; Batten's tests adjust.**
9. Batten's `Revision` lacks `type`, `source` and `target`, so a feed reader
   cannot rebuild edges. **Resolved 2026-12-08: Batten adds them; Truss
   returns them.**
10. Batten's `Backend` is async; the Truss Python API is synchronous. [Batten
    runs calls in its `ConnectionSource` worker thread.]
11. Batten property values include floats and lists of scalars. [Lists are
    many-cardinality fields; floats use the UMF number type the application
    declares, carried exactly by CONTRACT-010.]
12. Lakebase: PostgreSQL version, role creation and `SECURITY DEFINER`
    behavior. [Probe before claiming; 0.0.57 claims pgserver 18.6 only. The
    qualification run (CONTRACT-016) is the probe; it passes in CI on a
    Lakebase-shaped local server and has not yet run on Lakebase.]
