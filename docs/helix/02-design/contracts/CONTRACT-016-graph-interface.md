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
    - id: ADR-005
      kind: informed_by
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-006
      kind: informed_by
    - id: CONTRACT-007
      kind: informed_by
    - id: CONTRACT-010
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
---

# Contract: Graph interface over UMF records and relationships

**Contract ID**: CONTRACT-016
**Type**: library/protocol (CONTRACT-015 operations over the Truss engine)
**Version**: `truss-graph-interface/0.1` (draft); operations join `truss-host/0.2`
**Related**: [ADR-011](../adr/ADR-011-graph-interface-over-umf.md), [FEAT-009](../../01-frame/features/FEAT-009-graph-interface.md), [CONTRACT-015](CONTRACT-015-host-interface.md), [CONTRACT-006](CONTRACT-006-change-feed.md), [CONTRACT-007](CONTRACT-007-embedding-and-execution.md)

## Purpose

Define the graph-shaped operations a host exposes over an accepted UMF catalog:
key-addressed writes, reads by key, neighborhood listing, decoded history and a
feed read after a position. The first consumer is Batten's `graph.Backend`. The
operations are general engine features; nothing here is specific to Batten.

## Scope and Boundaries

- In scope: association relationships as edges with identity; key-addressed put
  and delete inside groups; object and edge reads by key; neighborhood listing;
  decoded entity history; feed after a position.
- Out of scope: catalog acceptance (CONTRACT-003), the registered feed with
  acknowledgement (CONTRACT-006), multi-hop traversal and Weft queries (they
  work unchanged on the same data), a configurable schema name (ADR-011
  D7).
- Owners: UMF owns the meaning of records, keys and association records. Weft
  owns planning, SQL and decoding. Truss owns the layout, the installed routines
  and this contract. Hosts own custody (CONTRACT-007).

## Normative Surface

### Catalog shape the interface relies on

| Graph concept | UMF element | Rule |
|---|---|---|
| Graph | One or more accepted UMF documents | Identified by the document ids the caller names |
| Node type | Record with a primary key | Addressed by `(document_id, module_id, record_id)` and its primary-key values |
| Edge type | Relationship with an `associationRecord` that has a primary key | Addressed by `(document_id, module_id, relationship_id)` and the association record's primary-key values |
| Properties | Declared fields of the record or association record | CONTRACT-010 exact transport; validated by the accepted catalog |

A relationship without an association record keeps today's behavior and is not
addressable by edge key.

### Association edges

- An association edge is one edge row and one object of the association record
  type, written in the same transaction. The object holds the edge's key and
  values; its version is the edge's version.
- Creating, updating or deleting an association edge creates, updates or deletes
  both, with one journal history for the edge.
- Endpoint existence, endpoint types, multiplicity and "a node with edges cannot
  be deleted" are enforced as for any edge (FR-13, FR-14).

### Key-addressed group operations (`group.apply`)

The group input (`truss-group-input`) gains four operations. They may be mixed
with the existing ones; later operations see earlier ones.

| Operation | Fields | Effect |
|---|---|---|
| `put_object` | `type` (document, module, record), `key` (values), `values`, `expected` | Create the object with these values, or replace its declared values. Fields not in `values` become absent |
| `put_edge` | `relationship`, `key`, `source` and `target` (each a record and key values), `values`, `expected` | Create the association edge, or replace its values and endpoints |
| `delete_object` | `type`, `key`, `expected` | Delete the object |
| `delete_edge` | `relationship`, `key`, `expected` | Delete the association edge |

`expected` is `any` (no check), `absent` (no live entity has this key) or
`{"version": "n"}` (the live entity is at version n). A delete of a missing
entity is refused `not_found` whatever `expected` says.

Group requests keep ADR-005 semantics: a `RequestIdentity` with the same
`request_id` and identical input returns the complete original result and
changes nothing; a different input is refused `request_conflict`. The result
reports, per operation, the entity's identity, key, new version and outcome
(`created`, `changed`, `unchanged`, `deleted`; a put whose values and
endpoints equal the live ones is `unchanged` and keeps the version), and the
group's `revision`, an opaque writer transaction identifier. Several groups
in one transaction can share it. A wholly unchanged group has an empty
revision and produces no feed changes. Replay preserves the original
revision. Obtain resume positions from `feed.read_after`.

### Reads

Current-state reads run in the caller's transaction, including a read-only transaction, and see its uncommitted writes.

Resolving a type or relationship takes no row lock only in a read-only transaction. There, `group_type_reference` and `group_relationship_reference` call `read_type_reference` and `read_relationship_reference`, which read `schema_head` and `module_access` with no `FOR SHARE`, because PostgreSQL rejects that lock (SQLSTATE 25006). A graph read in a read-write transaction still takes `FOR SHARE NOWAIT` through the locking routines, and a write does too. Weft calls the locking names; it does not need a new function name.

Graph reads accept READ COMMITTED only. REPEATABLE READ and SERIALIZABLE are refused `authorization_denied` (SQLSTATE 0A000, catalog authorization requires READ COMMITTED) before any row is read. Under READ COMMITTED a catalog acceptance can commit between the statements of one read. A read-only read records the catalog revision on its first catalog statement. Edge, neighbourhood, feed and history compare it with `schema_head` at the end of the row read, and only while the transaction is read-only. An empty setting counts as unset, so a later read-write read or write on the same connection is not refused. When the recorded revision differs, the read raises SQLSTATE 55P03 (`catalog changed`). Weft 0.4.59 is unchanged and classifies that SQLSTATE by the statement that raised it. `edge.read_by_key` and `edges.neighborhood` are `busy` with detail `55P03`. `feed.read_after` is `catalog_changed` with detail `55P03`. `history.revisions` is `history_unavailable` with reason `observation` when the events statement raises it. If the acceptance commits before the object statement, `object.read_by_key` returns the complete current value, including the new field. A change during the object or key statement itself still raises 55P03 and is `invalid` with detail `observation`. If the acceptance lands after a feed page and an events call then raises, the feed is `invalid` with detail `history_unavailable:observation`. The read does not return Ok with a field that belonged to neither revision. Retrying is the caller's choice. In a read-only transaction, a neighbourhood read over all relationships looks up each definition_pin after the rows, so if a relationship's definition changes in between, the edges carry the newer pin with the rows read before the change.

| Operation (Python name) | Input | Value |
|---|---|---|
| `object.read_by_key` (`read_object_by_key`) | type, key | `found` with key, values, version and catalog revision; or `not_found` |
| `edge.read_by_key` (`read_edge_by_key`) | relationship, key | `found` with key, source and target (type and key), values and version; or `not_found` |
| `edges.neighborhood` (`list_incident_edges`) | node (type and key), `direction` (`out`, `in`, `both`), optional relationship, `limit` 1 to 1,000, optional continuation | Association edges incident to the node, ordered by relationship id, document id, module id, then the edge key's canonical text in byte order, each with relationship, key, endpoints, values and version; a self-loop appears once; a continuation when more remain. An optional byte budget (default 8 MiB) ends a page early with a continuation; a budget too small for one edge is refused `invalid` |

`edges.neighborhood` lists only relationships the caller's role may read
(FR-48, FR-49).

Values in every read are the caller's readable projection, as for the engine's
other reads: a field declared in a module the caller cannot read is left out of
`values`, and is never altered or lost in storage. Version tracking across
chained operations in one group assumes the writer can read every field of the
entities it changes.

### Decoded history (`history.revisions`, `entity_revisions`)

- **Input**: an object (type and key) or an association edge (relationship and
  key), `limit` 1 to 1,000, optional continuation.
- **Value**: revisions newest first. Each has `version`, `operation` (`create`,
  `update`, `delete`), the values after the change (for a delete, the values
  before it), the asserted actor, the database role, `changed_at`, and the writer
  transaction identifier `revision`.
- Revisions come from the retained journal (ADR-007) below the snapshot
  watermark. They exclude pending writes. When required history is not
  retained, the result is `history_unavailable`, never a partial list.

### Feed after a position (`feed.read_after`, `read_feed_after`)

- **Input**: `after` (a position issued by Truss, or none for the beginning),
  `limit` (transactions, 1 to 1,000), optional document ids to filter.
- **Value**: complete committed transactions after `after`, in writer transaction
  order, each with its position and its changes (entity, key, operation, version,
  values after or last values for a delete, actor, database role,
  `changed_at`), and `next`, the position to resume from. A transaction is never split.
- Ordering and completeness follow CONTRACT-006: a reader resuming from a
  position never skips a transaction that committed late.
- A position is an opaque string (ADR-011 D6). A transaction's `position`
  resumes immediately after that transaction. The page's `next` resumes after
  the scanned range and can advance on an empty page. A page that reaches the
  end of the range stops just past the last committed writer below the reader's
  snapshot xmin, and never behind `after`: PostgreSQL can reissue higher xids,
  up to that xmin, after a crash. Reuse positions with the same document filter
  and installation. A writer revision cannot be supplied as `after`, and neither
  can a query's `QueryReadPosition.completedBeforeXid`: it is a lower bound on
  what the query saw, not a feed position.
- This read registers nothing and acknowledges nothing; retention is the
  installation's (FEAT-009 open question 6).

### Change time

`changed_at` is a UTC timestamp with microsecond precision sampled by the
database during the write. For an object create or update, history uses the
new row image's `updatedAt` and the feed uses the semantic journal row's `at`.
Both are write-time samples and may differ. Deletes use the delete journal
row's `at` while reporting the previous values. A composed association edge
uses the later clock value of its two component images, with the delete
journal time in place of each deleted component's previous update time.
Times need not increase in feed order, and are independent of commit time.

Python results expose `changed_at`. The legacy read attributes
`Revision.committed_at` and `FeedChange.at` alias it. Weft 0.4.59 keeps the
legacy operation-pair field names and reads `updatedAt` from history images.
For deletes the graph-only history response projects the delete clock into
that slot for Weft (including for association feed changes). Retained journal
bytes and the general history API preserve the original before-image.

## Implementation notes (2026-12-08, updated 2026-12-11)

- Every operation is a Weft compile/check pair (`truss-host/0.2`, Weft
  CONTRACT-020, umf-weft 0.4.59): Weft plans the statements over the installed
  routines below and decodes their results; `truss.graph.GraphInterface` and
  `truss.graph_closure` only build the input, run Weft's statements under the
  host's custody (`host_operations.run_operation_in_transaction`) and decode
  the outcome. History and feed read an entity's retained events in one call
  (`graph_entity_events`). The notes below describe the behaviour Weft
  implements.
- The operations use the engine's key read, group, history and journal
  routines, plus installed routines
  in `_catalog_runtime/graph.sql`: `graph_original_request` (a writer reads its
  own retained request by request id), `graph_read_after` (the feed read),
  `graph_edge_by_key`, `graph_incident_edges` and `graph_association_partner`
  (finds an edge's association object, or the reverse, from the transaction
  that created it), each with a `person_` wrapper that admits callers through
  `require_person_invocation`.
- An integer given for a decimal field is sent as the same exact decimal, the
  kind the engine stores, so the planner's comparison with the live values
  matches the engine's and chained versions stay exact.
- Keys are resolved before the group runs, so a retry can translate to different
  group input. The graph request's digest is carried in the asserted origin
  (`truss.graph.request`); a request id with a retained receipt is replayed
  through `recover_group_request` when the digests match and refused
  `request_conflict` otherwise.
- A position is `truss-graph-feed/0.1:<next xid>`, never above the reader's
  snapshot xmin. The group result's `revision` is its writer transaction id
  (empty when every operation in the group was unchanged). Feed transaction
  positions and page continuations are independently issued below or at the
  reader's snapshot xmin.
- Values are checked against the reader catalog before the group runs so a
  refusal names the operation and field; undeclared fields are refused
  (FEAT-009 open question 5, resolved 2026-12-08: Batten declares its
  properties).
- Association edges: catalog acceptance admits a relationship with an
  `associationRecord` when the record's primary key is one required string
  field, the relationship is independent and directed, and the record is used by
  that relationship only and is no relationship's endpoint. The edge row stores
  the association object's key in `order_key`; the indexed pair
  (`rel_type_id`, `order_key`) is the edge key. At group finish
  `runtime_association_validate` checks every touched `(rel_type_id, key)` pair
  across before and after edge and association-object transitions and requires
  0 edges + 0 objects or 1 edge + 1 object; otherwise the group fails
  `invalid`. The catalog enforcement report lists this as engine-enforced rule
  `relationship.association_record`.
- `put_edge` becomes two group operations (the association object, then the
  edge row; on an existing edge an update of each, with an endpoint change only
  when an endpoint moves); `delete_edge` deletes the edge row, then the object.
  An edge's version is the object version plus the edge row version minus one,
  so it starts at 1 and an unchanged put keeps it. `put_edge`, `delete_edge`,
  `edge.read_by_key` and `edges.neighborhood` all report the edge row's
  identity.
- `delete_object` on a node with live association edges, counting edges added
  or removed earlier in the same group, is refused `has_edges` before the group
  runs. The engine refuses the same delete without an operation index, and for
  plain (non-association) independent edges the graph layer reports that as
  `invalid`.
- `edge.read_by_key` and `edges.neighborhood` use the installed routines
  `graph_edge_by_key` and `graph_incident_edges`; the neighborhood is ordered by
  relationship id, document id, module id, then edge key in byte order, a
  self-loop appears once, unreadable edges are omitted, and the continuation is
  an opaque token over the last `(documentId, moduleId, relationshipId, key)`.
- An edge's result identity is its edge row; `record_identity` is its
  association object. `entity_revisions(edge_type=…, key=…)` (or the identity
  returned when it was written) gives one history: the object's and edge row's
  journal events merged per transaction: within one transaction an edge has at
  most a create, one update and a delete revision, in that order. The journal
  does not record which graph operation wrote an event, so every update between
  a create and a delete in one transaction is one revision with the state after
  the last of them, and its version can be more than one above the previous
  revision (a put that moves an endpoint and changes values advances both
  halves). Each revision carries the object's values and both endpoints by node
  key. An edge delete advances both, so its version is two above the last update.
  An edge with no retained events yet (for example, written in the caller's open
  transaction) has an empty history, as a node does. The feed reports an
  association edge with the same revisions, as edge changes with the same
  version, values and endpoints, and never reports its record object or edge row
  separately. The journal still
  holds two physical streams.
- Every read returns exact values (CONTRACT-010): strings as `TextValue`
  `string`, never a host `str`, so a node read, an edge read, history and the
  feed compare equal. Decimals and timestamps keep their exact text and offset.
- Acceptance coverage: `test_graph_interface_native.py` (AC1–AC10 and AC12, including
  catalog evolution, orphan prevention, chained operations, multi-module
  isolation, AC6 omission of unreadable relationships, and object, edge,
  neighbourhood, history and feed reads in a read-only transaction),
  `test_graph_acceptance_native.py` (AC1 enforcement report for a bounded
  association, AC5 concurrent identical requests, AC6 across two relationships,
  AC9 rollback, AC10 decimal, timestamp with offset and integer beyond 2^53) and
  `test_graph_closure_native.py` (AC11).
- Known gaps: relationship multiplicity counts edge rows, not distinct
  endpoints; the import path, traversal and query still refuse association
  relationships; `history.revisions` reads retained committed history below
  `pg_snapshot_xmin` and does not include uncommitted writes in the caller's
  open transaction. History of a deleted entity is read by the identity returned
  when it was written. An edge's history pairs its two journal streams through
  the transaction that created the edge; if retention has trimmed that
  transaction, the edge's history is `history_unavailable`, and a feed page
  containing a later change to that edge is refused `invalid`
  (`history_unavailable:association pair`) rather than reported without its
  values or endpoints. `feed.read_after` checks read access to every module of
  the selected documents, retired modules included, because retained facts of
  retired modules are still reported; a reader without access to a retired
  module is refused `authorization_denied`.
- Scoped closure check (ADR-011 D8): `truss.graph_closure.inspect_graph_closure`
  takes the static call closure of the packaged release's routine definitions
  from the graph entry routines (`GRAPH_ENTRY_ROUTINES`: the person wrappers the
  operations call, plus `read_history`, which the history read calls directly)
  and from every routine the release's triggers, indexes, constraints, column
  defaults, policies and rules name. For each routine it checks that the
  installed definition equals the release baseline, that the routine is owned by
  the installation owner with a pinned `search_path`, and that EXECUTE is held
  only by the owner, by PUBLIC where the release grants the person wrapper to
  PUBLIC, and by module roles where the release grants their class; each given
  module role must hold every grant its class has. The given roles must have no
  CREATE on `truss` and no table or sequence privilege there. A native test
  records the routines the operations actually run (`track_functions`) and
  requires them to lie inside the closure. The person wrappers are
  PUBLIC-executable by design and admit a caller only through
  `require_person_invocation`; the check does not re-derive that admission, nor
  does it qualify the full protected-admission profile, other mutation entry
  points or accepted publication. `truss.graph` stays unexported from the
  `truss` package.

## Precedence and Compatibility

- CONTRACT-007 governs custody, CONTRACT-010 value transport, ADR-005 request
  receipts and CONTRACT-006 feed ordering.
- New group operations are a minor version of `truss-group-input`; existing
  operations are unchanged.
- New host operations join `truss-host/0.2`.

## Error Semantics

| Condition | Outcome | Retry |
|---|---|---|
| `expected` version does not match | `refused` / `version_conflict`, with the operation index | after re-read |
| `absent` but the key is live | `refused` / `key_conflict`, with the index | after re-read |
| Delete or versioned put of a missing key | `refused` / `not_found`, with the index | no |
| Node with edges deleted | `refused` / `has_edges`, with the index | after deleting the edges |
| Edge endpoint missing or of a type the relationship refuses | `refused` / `endpoint_violation`, with the index | no |
| Value refused by the catalog | `refused` / `invalid`, with the index and field | no |
| Same request id, different input | `refused` / `request_conflict` | no |
| Catalog changed during the write | `refused` / `catalog_changed` (FR-17) | yes |
| Role lacks access (SQLSTATE `P1403`) | `refused` / `authorization_denied` | no |
| Transport lost, commit unknown | `error` / `transport_lost` | yes, same request id |
| Another group writer holds the installation writer lock (SQLSTATE `55P03`) | `refused` / `busy` | yes |
| Relationship multiplicity violated | `refused` / `multiplicity`, with the index when known | after re-read |
| Receipt for the request id has expired | `refused` / `request_expired` | no |
| History not retained | `history_unavailable` | no |

The codes are FR-20 kinds. Group writers are serialized per installation and a
second concurrent writer is refused `busy` at once, never queued (ADR-002
admission without internal retries). Batten maps `version_conflict`, `key_conflict`,
`not_found`, `has_edges`, `endpoint_violation` and `request_conflict` to its
`precondition_failed`, `invalid` to `invalid_value`, and `catalog_changed`, `busy` and
`transport_lost` to `unavailable`.

## Mapping for Batten's `graph.Backend` (non-normative)

| Batten | Truss |
|---|---|
| `GraphSpec.node_types` / `edge_types` | Record ids / association relationship ids in the graph's UMF documents |
| `PutNode(id, type, properties, expect)` | `put_object` with key `{"id": id}`; `expect` None → `any`, 0 → `absent`, n → version n |
| `PutEdge(id, type, source, target, …)` | `put_edge`; endpoints addressed by type and key; each Batten node type is its own record type (FEAT-009 open question 4, resolved 2026-12-08) |
| `DeleteNode` / `DeleteEdge` | `delete_object` / `delete_edge` |
| `apply(…, receipt_key, actor, now)` | `group.apply` with `RequestIdentity(request_id=receipt_key)` and an asserted origin carrying `actor` and `now` |
| `Receipt.revision` | The group result's `revision`: its writer transaction id, empty when every operation was unchanged. Groups in one transaction share the writer revision |
| `get_node` / `get_edge` | `object.read_by_key` / `edge.read_by_key` |
| `edges(node, dir, type, limit)` | `edges.neighborhood` |
| `history(entity, limit)` | `history.revisions` |
| `feed(after, limit)` | `feed.read_after`; `after` is a `next` position returned by an earlier `feed.read_after` (or the start), never a `Receipt.revision` |

## Acceptance

Tests cite these IDs with `@covers`.

- **CONTRACT-016-AC1** A catalog with a record keyed `id` and an association
  relationship keyed `id` is accepted; its enforcement report covers the
  association's key, endpoints and multiplicity.
- **AC2** `put_object` with `absent`, `any` and a version creates, replaces and
  refuses as specified; replacing makes omitted fields absent.
- **AC3** `put_edge` creates the edge row and association object together;
  reading by key returns endpoints by key; deleting removes both and leaves one
  edge history.
- **AC4** A three-operation group whose third operation fails changes nothing
  and names index 2.
- **AC5** Replay with identical input returns the original result; concurrent
  identical requests apply once; changed input is `request_conflict`.
- **AC6** `edges.neighborhood` returns `out`, `in` and `both` (self-loop once),
  for one or every relationship, in byte order of key, bounded, with
  continuation, and omits relationships the role cannot read.
- **AC7** `history.revisions` is newest first with decoded values, actor and
  database role, writer revision and original write-time samples, including a delete.
- **AC8** `feed.read_after` returns whole committed transactions in writer transaction
  order. An earlier writer that commits late holds the feed frontier at a safe
  position. Resuming there returns both writers, regardless of their change
  clocks.
- **AC9** Inside an open caller transaction, writes are visible to current-state
  reads. Rollback removes them with no journal row, receipt or key left.
- **AC10** Exact values (integers beyond 2^53, decimals, timestamps with offset)
  round-trip through put, read, history and feed.
- **AC11** The scoped closure check (ADR-011 D8) passes on a fresh installation
  for the module reader and writer roles and their caller, every routine the
  graph operations run lies inside the closure it inspects, and a widened grant,
  a table privilege, a missing module grant or an altered routine is reported.
- **AC12** `object.read_by_key`, `edge.read_by_key`, `edges.neighborhood`,
  `history.revisions` and `feed.read_after` succeed in a read-only transaction
  and return the committed object, edge, incident edge, revision and feed page.
  The feed reports an edge change as the edge type. When the catalog head
  changes between the statements of one of these reads, the edge and
  neighbourhood refuse as `busy` (detail `55P03`), the feed refuses as
  `catalog_changed` (detail `55P03`), and history is `history_unavailable`
  (reason `observation`). The object read returns the complete current value.
  A later read-write read and write on the same connection still succeed.
