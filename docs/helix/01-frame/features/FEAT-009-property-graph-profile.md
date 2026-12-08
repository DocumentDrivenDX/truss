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

# Feature Specification: FEAT-009 — Simple property-graph profile

**Feature ID**: FEAT-009
**Status**: Draft; ADR-011 owner decisions pending
**Priority**: P1
**Owner**: Truss maintainers; first consumer Batten (`batten.data.graph/1`)
**Covered PRD Subsystem(s)**: Property graph profile
**Covered PRD Requirements**: FR-58 to FR-64
**Cross-Subsystem Rationale**: None; single subsystem. It reuses host
integration (FEAT-008, CONTRACT-015) without changing it.

## Overview

An application stores nodes and edges with its own string ids, type labels and
scalar properties in a schema it names, on its own PostgreSQL connection, with
atomic idempotent writes, edge listing, per-entity history and a commit feed. It
needs no UMF catalog. This is the surface Batten's `graph.Backend` calls
(ADR-011 records why it is a separate profile).

## Ideal Future State

A Batten application declares `graph_data`; its host installs the profile once
into the application database (`<schema>`, `<schema>_owner`,
`<schema>_runtime`) and then calls Truss on the connection it already has. Every
`apply` either commits whole with a receipt or changes nothing and says which
change failed and why. A retry with the same receipt key is safe. A downstream
reader follows the feed by an integer revision and never misses a commit. The
same operations are available from the Rust CLI, TypeScript and Go hosts.

## Problem Statement

- **Current situation**: `umf-truss` 0.0.56 stores UMF-typed objects and edges
  in a fixed `truss` schema. Edges have only numeric ids, every type needs a
  catalog revision, the feed needs consumer registration, and the mutation API
  is not exposed (ADR-011 gap table).
- **Pain points**: Batten cannot use Truss for its graph capability and ships it
  over SQLite only (Batten ADR-017).
- **Desired outcome**: Batten's `tests/graph/test_graph.py` passes against a
  Truss-backed `graph.Backend` on PostgreSQL 18.6, and the CONTRACT-016
  acceptance cases pass on the Python host.

## Functional Areas

| Area | User question or job | Feature responsibility |
|---|---|---|
| Installation | Put the graph store into my database under my names | Install, inspect and verify the profile in a named schema with owner and runtime roles |
| Writes | Change several nodes and edges safely | Atomic apply with version preconditions and idempotent receipts |
| Reads | What is this node or edge, and what touches it? | Get by id; list edges by direction and type in byte order |
| History and feed | What changed, who changed it, and what is new since revision n? | Per-entity revisions; whole-commit feed |

## Requirements

### Functional Requirements by Area

#### Installation

GRAPH-01 (FR-64). The profile installs into a caller-named schema, owned by
`<schema>_owner`, with routines callable only by `<schema>_runtime`, in one
transaction, on a connection the caller supplies. Re-installing an identical
installation changes nothing.
GRAPH-02 (FR-64). Several installations with different schema names can share
one database, alongside a UMF installation.
GRAPH-03 (FR-64). An inspection reports the installed layout version and whether
ownership, grants and routine bodies match the release (ADR-011 D5).

#### Writes

GRAPH-04 (FR-58). A node has a string id, a type label, free-form scalar
properties and a version; an edge adds a source and a target node. A new type
label or property name needs no catalog revision and no DDL.
GRAPH-05 (FR-59). `apply` takes 1 to 100 put and delete changes and commits all
or none. A refusal names the index of the first failing change and the reason
(version, missing, has edges, endpoint).
GRAPH-06 (FR-59). Each change may carry an expected version: none, absent, or
exactly n.
GRAPH-07 (FR-60). `apply` with a receipt key already used for the same changes
returns the original receipt and changes nothing; with different changes it is
refused. Concurrent identical applies commit once.

#### Reads

GRAPH-08 (FR-61). A node or edge is read by id, with its version.
GRAPH-09 (FR-61). The edges of a node are listed by direction (out, in, both)
and optional type, bounded, ordered by the byte order of the edge id.

#### History and feed

GRAPH-10 (FR-62). Every change writes a revision row in the same transaction,
whether or not the consumer reads history, recording the actor the caller
asserted and the database role.
GRAPH-11 (FR-62). An entity's revisions are read newest first, bounded.
GRAPH-12 (FR-63). Revisions are numbered per graph by commit, densely and in
commit order; the feed returns whole commits after a given revision, oldest
first, and never skips a commit that was in flight.

### Non-Functional Requirements

- **Performance**: no target is set (PRD success criteria defer performance
  campaigns until a consumer workload needs them). Writers to one graph
  serialize; that cost is measured before any claim.
- **Security**: the runtime role can only call routines; it cannot read or write
  tables directly. The routines are not a boundary against a caller who holds
  the owner role (ADR-008).
- **Resource limits** (RES-01): the CONTRACT-016 limits on ids, properties,
  changes per apply and page size are enforced and refused explicitly.
- **Support claims**: name PostgreSQL 18.6, the host, the driver and the corpus
  receipt. Lakebase is not claimed until qualified.

## User Stories

Not yet written. Stories follow once ADR-011's owner decisions are made: one per
area above, plus "Batten backend passes its graph suite on Truss".

## Edge Cases and Error Handling

- **Delete then re-create an id**: the version continues from the last version
  (proposed; open question 4).
- **Put with identical content**: a new version and revision are written
  (proposed, matching Batten's SQLite store; open question 6).
- **Self-loop edge**: appears once in `both`.
- **Edge to a node deleted earlier in the same apply**: refused `endpoint`.
- **Node delete and its edges' deletes in one apply**: allowed when the edge
  deletes come first.
- **Unknown commit after transport loss**: retry with the same receipt key.

## Constraints and Assumptions

- PostgreSQL 18.6 only, as for the rest of Truss.
- The host owns connection, pool, role assumption and the outer transaction.
- Type labels and properties are not validated against UMF.

## Dependencies

- **Other features**: FEAT-008 (host integration, CONTRACT-015 protocol).
- **External services**: Weft `truss_host` operation pairs (ADR-011 D3);
  pgserver 18.6 for local qualification.
- **PRD requirements**: FR-58 to FR-64; FR-22, FR-23, FR-25, FR-39, FR-41, FR-43.

## Out of Scope

- UMF-typed graph values and enforcement reports beyond "no UMF assertions".
- Multi-hop traversal and graph query languages (use the UMF engine and Weft).
- Feed consumer registration, acknowledgement and lag (FR-52, FR-53 stay with
  the UMF feed).
- Revision retention and trimming (open question 5).
- Migration of data between the profile and the UMF engine.

## Open Questions

Owner decisions (ADR-011):

1. D1 placement: separate profile (recommended) or the UMF engine?
2. D3 release order: Weft pairs first with `umf-weft` 0.4.59 (recommended), or
   Python first?
3. D5 mutation gate: profile-scoped closure qualification (recommended), wait
   for full protected admission, or ship apply as experimental?

Behavior (recommended answer in brackets):

4. After a delete, does a re-created id continue its version or restart at 1?
   [Continue, so `history` never has two version 1 rows; Batten's SQLite store
   restarts and would change.]
5. How long are revisions and receipts kept, and who trims them? [Kept for
   the installation's life in 0.0.57; trimming is a later feature.]
6. Does a put with unchanged content write a revision? [Yes, as Batten's store
   does; FR-19's no-op rule applies to the UMF engine.]
7. Does installation create `<schema>_owner` and `<schema>_runtime`, or must they
   exist? [Create them when absent, as `NOLOGIN`, if the installing identity can;
   otherwise require them.]
8. Batten's `Revision` lacks `type`, `source` and `target`, so a feed reader
   cannot rebuild edges. Should Batten add them? [Yes; Truss returns them.]
9. Batten CONTRACT-018 says values are typed by UMF; this profile is untyped. Is
   untyped acceptable for `batten.data.graph/1`? [Yes for version 1.]
10. Batten's `Backend` is async; the Truss Python API is synchronous over
    psycopg. [Truss stays synchronous; Batten runs calls in its
    `ConnectionSource` worker thread.]
11. Lakebase: PostgreSQL version, whether the provisioning identity may create
    roles and `SECURITY DEFINER` functions. [Probe before claiming; 0.0.57 claims
    pgserver 18.6 only.]
12. Is Batten's `graph` name a graph inside one schema? [Yes.]
13. Is `asserted_at` from the caller's clock acceptable alongside the database
    commit time? [Yes; both are returned.]
