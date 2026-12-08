---
ddx:
  id: CONTRACT-016
  type: contract
  activity: design
  status: draft
  authoring:
    home: repo
  links:
    - id: FEAT-009
      kind: informed_by
    - id: ADR-011
      kind: informed_by
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: CONTRACT-007
      kind: informed_by
    - id: CONTRACT-010
      kind: informed_by
---

# Contract: Property-graph profile

**Contract ID**: CONTRACT-016
**Type**: library/protocol (installed routines plus CONTRACT-015 operations)
**Version**: `truss-graph/0.1` (draft); operations added to `truss-host/0.2`
**Related**: [ADR-011](../adr/ADR-011-simple-property-graph-profile.md), [FEAT-009](../../01-frame/features/FEAT-009-property-graph-profile.md), [CONTRACT-015](CONTRACT-015-host-interface.md), [CONTRACT-007](CONTRACT-007-embedding-and-execution.md)

## Purpose

Define the property-graph profile: what is installed, the operations every host
exposes, their inputs, results and refusals, and the acceptance cases. The first
consumer is Batten's `graph.Backend` (`batten.data.graph/1`).

## Scope and Boundaries

- In scope: installation into a named schema with owner and runtime roles;
  nodes and edges with string ids, type labels and scalar properties; atomic
  apply with version preconditions and receipts; edge listing; per-entity
  history; whole-commit feed.
- Out of scope: UMF typing, graph query languages, traversal beyond one hop,
  cross-graph edges, consumer registration and acknowledgement (the UMF feed,
  CONTRACT-006), retention and trimming of revisions and receipts (FEAT-009 open question 5).
- Owning system: Truss owns the routines and this contract. Weft owns the
  compile/check pairs (ADR-010 D2). Hosts own custody (CONTRACT-007).

## Normative Surface

### Names and limits

| Element | Rule |
|---|---|
| `schema` | PostgreSQL identifier, `[a-z_][a-z0-9_]{0,47}`; quoted by Weft. Roles are `<schema>_owner` and `<schema>_runtime` unless the installer names others |
| `graph` | `[a-z][a-z0-9-]{0,62}` |
| node / edge id | `[A-Za-z0-9._:-]{1,128}`, stored `COLLATE "C"` so order is byte order |
| type label | `[a-z][a-z0-9-]{0,62}` |
| property name | `[a-z][a-z0-9_-]{0,62}` |
| property value | JSON `null`, string (no U+0000), boolean, number, or a list of those; no nested objects, no NaN or infinity |
| properties object | at most 65,536 bytes as canonical JSON |
| `receipt_key` | `[A-Za-z0-9._:-]{1,128}` |
| `actor` | 1 to 1,024 characters, no U+0000 |
| changes per apply | 1 to 100 |
| list `limit` | 1 to 1,000 |

Numbers travel as their JSON text and are stored as PostgreSQL `jsonb`
numerics. The value is exact; an exponent form may come back in plain decimal
form (`1e2` → `100`). Integers keep every digit. This is the exact-transport rule
of CONTRACT-010 for the JSON number family.

### Installed objects

Installation creates, in one transaction, under an advisory lock:

- schema `<schema>`, owned by `<schema>_owner`;
- the tables, owned by `<schema>_owner`. The logical content is: per graph a
  head row with the last revision; per node `(graph, id, type, properties,
  version, live)`; per edge the same plus `(source, target)`; per commit
  `(graph, revision, receipt_key, changes_sha256, change count, actor, database
  role, asserted time, database commit time)`; per change one revision row
  `(graph, revision, seq, kind, id, operation, version, type, source, target,
  properties)`. Physical columns and indexes are fixed by the profile's layout
  version, never by data;
- the routines, `SECURITY DEFINER`, owned by `<schema>_owner`, with
  `search_path` set to `pg_catalog, pg_temp`;
- a marker row with the layout version and the release manifest digest.

Grants after installation:

- `EXECUTE` on the public routines to `<schema>_runtime` only; revoked from
  `PUBLIC`;
- `USAGE` on the schema to `<schema>_runtime`; no table, sequence or `CREATE`
  privilege;
- nothing else, except grantees the installer lists as tolerated (FR-41).

The database enforces: unique `(graph, id)` per kind; an edge's source and target
reference live nodes of the same graph (foreign keys); a node with live edges
cannot be removed (`ON DELETE RESTRICT`); unique `(graph, receipt_key)`; unique,
dense `(graph, revision)`. Whether roles are created by installation or must
already exist is FEAT-009 open question 7.

### Operations

All operations follow the CONTRACT-015 protocol: one compile, one routine call
in the operation savepoint, one check. Results use the CONTRACT-015 outcome
envelope. Python names are given; other hosts use their idiom.

#### `graph.install` — `install_graph_schema`

- **Input:** `{"schema", "owner_role"?, "runtime_role"?, "tolerated_grantees"?: [..]}`.
- **Effect:** creates the installed objects above. Re-running on an identical
  installation returns `unchanged`. A different layout major version, or a
  schema that exists but is not this profile, is refused (`installation_conflict`).
- **Value:** `{"outcome": "installed" | "unchanged", "layout_version", "manifest_sha256"}`.
- Runs as the provisioning identity. Never runs implicitly when a host opens a
  graph (PRD, shipped migrations decision).

#### `graph.inspect` — `inspect_graph_schema`

- **Input:** `{"schema"}`. Reads `pg_catalog` and the marker only.
- **Value:** `{"present", "layout_version", "manifest_sha256", "closure": "verified" | "drift", "drift": [..]}`.
  `closure` is the ADR-011 D5 check: ownership, `SECURITY DEFINER`, pinned
  `search_path`, the grant set, and routine body digests against the manifest.

#### `graph.apply` — `apply_graph_changes`

- **Input:** `{"schema", "graph", "receipt_key", "actor", "asserted_at", "changes": [..]}`.
  `asserted_at` is an RFC 3339 timestamp with offset. Each change is one of:
  - `{"op": "put_node", "id", "type", "properties", "expect"?}`
  - `{"op": "put_edge", "id", "type", "source", "target", "properties", "expect"?}`
  - `{"op": "delete_node", "id", "expect"?}`
  - `{"op": "delete_edge", "id", "expect"?}`

  `expect` is absent (no check), `"0"` (the entity must not be live) or a
  positive integer string (the live version must equal it).
- **Behavior**, in order, all in the caller's transaction:
  1. Lock the graph head row `FOR UPDATE`, creating the graph on first use.
  2. Look up `receipt_key`. If it exists and its `changes_sha256` equals the
     digest of this input's `changes`, return the original receipt with
     `replayed: true` and change nothing. If the digest differs, refuse
     `receipt_conflict`.
  3. Apply the changes in order. Later changes see earlier ones. Put replaces
     type, properties and (for an edge) endpoints, and sets
     `version = previous + 1`; the first put of an id gives version 1.
     Delete makes the entity not live and records its last properties.
  4. Allocate `revision = head + 1`, write the commit row and one revision row
     per change, and advance the head.
- **Digest:** `changes_sha256` is SHA-256 of the canonical `jsonb` text of the
  `changes` array, computed by the routine.
- **Value:** `{"receipt_key", "revision", "changes", "replayed"}`. `revision` is a
  decimal string.
- **Refusals** (nothing is changed; `detail.index` names the first failing change):

  | `code` | `detail.reason` | When |
  |---|---|---|
  | `precondition_failed` | `version` | `expect` does not match |
  | `precondition_failed` | `missing` | delete of an entity that is not live |
  | `precondition_failed` | `has_edges` | delete of a node with live edges |
  | `precondition_failed` | `endpoint` | an edge endpoint is not a live node |
  | `receipt_conflict` | — | step 2 digest mismatch |
  | `invalid_request` | field name | a name, id, limit or change outside the rules |
  | `invalid_value` | property name | a value outside the rules or properties too large |

#### `graph.get_node` / `graph.get_edge` — `get_graph_node`, `get_graph_edge`

- **Input:** `{"schema", "graph", "id"}`.
- **Value:** `{"found": false}` or `{"found": true, "node": {"id", "type", "properties", "version"}}`;
  an edge adds `source` and `target`. Only live entities are found.

#### `graph.edges` — `list_graph_edges`

- **Input:** `{"schema", "graph", "node", "direction": "out" | "in" | "both", "type"?, "limit", "after_id"?}`.
- **Value:** `{"edges": [..], "next_after_id": id | null}`. Live edges whose
  source (`out`), target (`in`) or either (`both`) is `node`, filtered by `type`
  when given, ordered by edge id in byte order, at most `limit`. A self-loop
  appears once. `after_id` continues after that id; Batten uses the first page
  only.

#### `graph.history` — `graph_history`

- **Input:** `{"schema", "graph", "kind": "node" | "edge", "id", "limit", "before_revision"?}`.
- **Value:** `{"revisions": [..]}`, newest first by `(revision, seq)`, at most
  `limit`. Each revision is `{"revision", "seq", "kind", "id", "operation":
  "put" | "delete", "version", "type", "source"?, "target"?, "properties",
  "actor", "database_role", "asserted_at", "committed_at"}`. For a delete,
  `properties` is the last live image.

#### `graph.feed` — `graph_feed`

- **Input:** `{"schema", "graph", "after_revision", "limit"}`.
- **Value:** `{"revisions": [..], "last_revision"}`: every revision row of the
  first `limit` commits with `revision > after_revision`, oldest first by
  `(revision, seq)`. `limit` counts commits, so a commit is never split.
  Because revisions are allocated under the head lock (ADR-011 D4), a reader
  never sees revision n+1 before revision n has committed.

### Custody

- The host supplies the connection and the outer transaction; it never begins,
  commits, rolls back or retries it (CONTRACT-007, FR-43).
- `graph.apply` results are pending until the caller commits. A replay after an
  unknown commit outcome uses the same `receipt_key`.
- Callers use `<schema>_runtime` (for example `SET ROLE` in the transaction);
  the routines record `session_user` and `current_user` as the database role.

## Precedence and Compatibility

- `truss-graph/<major>.<minor>` versions the layout and routines; a host refuses
  an installation of a different major (FR-39). Minor versions add operations
  or optional fields.
- The operations join `truss-host` as a minor version (`truss-host/0.2`).
- CONTRACT-007 wins on custody; CONTRACT-010 on value transport.
- The UMF engine's CONTRACT-001 to CONTRACT-014 do not apply to this profile.

## Error Semantics

| Condition | Outcome | Retry | Recovery |
|---|---|---|---|
| Precondition fails | `refused` / `precondition_failed` | after re-read | read the entity, rebuild the change |
| Receipt key reused with other changes | `refused` / `receipt_conflict` | no | use a new key |
| Malformed input | `refused` / `invalid_request` or `invalid_value` | no | fix the input |
| Schema absent or other major version | `refused` / `installation_conflict` | no | install or migrate |
| Caller lacks `EXECUTE` (SQLSTATE `42501`) or `P1403` | `refused` / `authorization_denied` | no | grant `<schema>_runtime` |
| Lock wait exceeds the operation deadline | `error` / `deadline` | yes, same receipt key | retry in a new transaction |
| Transport lost or commit unknown | `error` / `transport_lost` | yes, same receipt key | replay returns the original receipt if it committed |
| Malformed routine result | `error` / `execution_obligation` | no | report a defect |

Batten maps `receipt_conflict` to its `precondition_failed`, and `deadline` and
`transport_lost` to `unavailable`.

## Examples

```json
{"protocol": "truss-host/0.2", "operation": "graph.apply", "input": {
  "schema": "app_graph", "graph": "catalog", "receipt_key": "r-1",
  "actor": "user:alice", "asserted_at": "2026-12-07T10:00:00Z",
  "changes": [
    {"op": "put_node", "id": "svc:a", "type": "service", "properties": {"name": "A"}, "expect": "0"},
    {"op": "put_node", "id": "svc:b", "type": "service", "properties": {"name": "B"}},
    {"op": "put_edge", "id": "dep:a-b", "type": "depends-on", "source": "svc:a", "target": "svc:b", "properties": {}}]}}
```

```json
{"outcome": "ok", "value": {"receipt_key": "r-1", "revision": "1", "changes": 3, "replayed": false}}
```

## Acceptance

Tests cite these IDs with `@covers`.

- **CONTRACT-016-AC1** Install creates the schema, roles' grants and marker;
  `graph.inspect` reports `closure: verified`; a second install is `unchanged`.
- **AC2** `<schema>_runtime` cannot select or modify any table directly
  (`42501`); `PUBLIC` cannot execute any routine.
- **AC3** A three-change apply whose third change fails leaves no node, edge,
  commit, revision or head change, and names index 2.
- **AC4** `expect` absent, `"0"` and `"n"` behave as specified for create,
  replace and delete, including delete of a missing entity.
- **AC5** Replay with the same key and changes returns the original receipt with
  `replayed: true`; two concurrent identical applies commit once; changed
  changes are `receipt_conflict`.
- **AC6** `graph.edges` returns `out`, `in` and `both` (self-loop once), with and
  without type, in byte order of id, bounded by `limit`.
- **AC7** History is newest first, includes deletes with the last image, and
  records actor and database role.
- **AC8** Two concurrent applies to one graph get consecutive revisions in
  commit order; a rolled-back apply leaves no gap; `graph.feed` never returns a
  later revision while an earlier one is uncommitted; `limit` counts commits.
- **AC9** Two installations with different schema names in one database are
  independent.
- **AC10** Inside an open caller transaction, applied changes are visible to
  reads in that transaction, and rollback removes them.
- **AC11** Integers beyond 2^53, decimals and strings round-trip exactly.

## Non-Normative Notes

Batten's `Backend` maps directly: `apply` → `graph.apply`; `get_node`/`get_edge`;
`edges` → `graph.edges` (first page); `history("node:<id>", limit)` →
`graph.history`; `feed(after, limit)` → `graph.feed`. Batten's `Revision.entity`
is `"<kind>:<id>"`; its `at` is `asserted_at`.
