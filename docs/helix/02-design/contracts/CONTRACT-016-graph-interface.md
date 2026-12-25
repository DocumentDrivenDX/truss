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
    - id: ADR-013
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
**Version**: `truss-graph-interface/0.1` (draft); operations accept `truss-host/0.2` and `0.3`; those of copy stores need `0.3`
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

### Module roles and enrolment

A caller is enrolled in a module when `session_user` is a member of the module's
reader or writer role in `module_access`, directly or through any chain of
memberships, regardless of each membership's `inherit_option` and `set_option`.
Membership, not the ability to act as the role, decides enrolment. Writer
enrolment admits reads too. A host that connects through one pooled login gets a
per-login boundary; per-end-user authorization is the host's (ADR-008).

After family LP (ADR-015 D13; plan, family LP) the same enrolment rule is
evaluated by the class I predicates that the row-level security policies call.
Table privileges are still checked by PostgreSQL against `current_user`: they
come from membership of the installation's data reader and data writer roles,
which module roles join. So a member whose membership does not inherit needs
`SET ROLE` to the module role for host-issued statements. That does not widen
enrolment, which is still computed from `session_user`. Superusers and
`BYPASSRLS` roles, including the superuser connection a local `LocalPostgres`
store hands its installer, get no boundary from the policies. A failed enrolment
check is `authorization_denied`.

### Reads

Current-state reads run in the caller's transaction, including a read-only transaction, and see its uncommitted writes.

Resolving a type or relationship takes no row lock only in a read-only transaction. There, `group_type_reference` and `group_relationship_reference` call `read_type_reference` and `read_relationship_reference`, which read `schema_head` and `module_access` with no `FOR SHARE`, because PostgreSQL rejects that lock (SQLSTATE 25006). A graph read in a read-write transaction still takes `FOR SHARE NOWAIT` through the locking routines, and a write does too. Weft calls the locking names; it does not need a new function name.

Graph reads accept READ COMMITTED only. REPEATABLE READ and SERIALIZABLE are refused `authorization_denied` (SQLSTATE 0A000, catalog authorization requires READ COMMITTED) before any row is read. Under READ COMMITTED a catalog acceptance can commit between the statements of one read. A read-only read records the catalog revision on its first catalog statement. Edge, neighbourhood, feed and history compare it with `schema_head` at the end of the row read, and only while the transaction is read-only. An empty setting counts as unset, so a later read-write read or write on the same connection is not refused. When the recorded revision differs, the read raises SQLSTATE 55P03 (`catalog changed`). Weft 0.4.60 classifies a revision change in `edge.read_by_key`, `edges.neighborhood`, or `history.revisions` as `busy` with detail `55P03`. A revision change during the feed page statement is `catalog_changed` with detail `55P03`. If the acceptance commits before the object statement, `object.read_by_key` returns the complete current value, including the new field. A change during the object or key statement itself is `busy` with detail `55P03`. A catalog lock in a later feed events statement is also retryable. The read does not return Ok with a field that belonged to neither revision. Retrying is the caller's choice. In a read-only transaction, a neighbourhood read over all relationships looks up each definition_pin after the rows, so if a relationship's definition changes in between, the edges carry the newer pin with the rows read before the change.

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
`Revision.committed_at` and `FeedChange.at` alias it. Weft keeps the
legacy operation-pair field names and reads `updatedAt` from history images.
For deletes the graph-only history response projects the delete clock into
that slot for Weft (including for association feed changes). Retained journal
bytes and the general history API preserve the original before-image.

### String property size (`group.apply`)

The limit on a string property is the limit on the group that carries it. Weft turns the
operations of one `group.apply` (Python `GraphInterface.apply`) into the group input, JSON
in UTF-8, and that input is at most 1,048,576 bytes (CONTRACT-004, the semantic input limit).
The catalog documents passed with the call do not count. Everything else in the group
does: every operation, key, field name and value, and an envelope of about 1.1 KB.

- **Unit.** A string counts as its bytes inside a JSON string: each character as its UTF-8
  bytes, except that `"`, `\` and the control characters (line end, tab and the rest) take two
  bytes, or six for the control characters with no short escape. So
  1,048,576 ASCII letters, 524,288 two-byte characters, or 524,288 quotes each make one value of
  1,048,576 bytes.
- **Guarantee.** A string property of up to 1,000,000 bytes, counted that way, is accepted when
  the rest of the group is under 40,000 bytes. Markdown is mostly line ends and printable
  characters, so a document body of 300,000 bytes counts about 310,000 and fits with room to spare.
  The largest single ASCII value measured in a one-operation group with a short key is
  1,047,467 bytes; that figure is observed, not promised.
- **Over the limit.** The group is refused `invalid` with detail `resource`. Nothing is written,
  no operation index is given, and the caller's transaction stays usable.
- **Far over the limit.** Weft refuses a call whose own request is over its request bound (about
  8 MiB) before Truss sees it. Python returns `Error(ExecutionFailure('execution_obligation',
  'invalid_request: …'))` rather than `GraphRefused`. Nothing is written and the transaction
  stays usable.
- **Reads.** Object, edge, neighborhood, history and feed reads return a 300,000-byte value whole
  with their default page budgets (8 MiB for neighborhood and feed), and an object read returns a
  1,000,000-byte value whole (AC21). A neighborhood page ends early with a continuation when the
  next edge would pass its budget. A feed transaction whose changes together pass the feed budget,
  which several large groups in one transaction can make, is not covered by AC21.
- **Copy stores.** `graph.apply_batch` and `graph_replace` count each item on its own: at most
  1,048,576 bytes as `jsonb::text` writes it ("One item", AC17).

A body larger than the limit must be split by the application or stored outside the graph and
referred to by a property; Truss does not split values (RES-01: no truncation).

### Qualifying a server

A server, such as a managed PostgreSQL service, is qualified for the graph interface only when the
qualification run passes on it and a CI job runs it again (AGENTS.md: a support claim needs a CI
test). The run is `packages/python/tests/graph_qualification.py`. It takes an installer login to a
fresh database (`TRUSS_QUALIFY_ADMIN_URI`) and an ordinary person login (`TRUSS_QUALIFY_PERSON_URI`),
plus the platform roles to tolerate (CONTRACT-008), and writes one JSON receipt:

| Step | Checks |
|---|---|
| `server` | PostgreSQL 18.x at or above 18.6 (ADR-012); no `truss` schema yet; records the installer's attributes and the enabled event triggers |
| `install` | Fresh installation with the tolerated grantees, confirmed by a new transaction |
| `roles`, `catalog`, `module_access` | Module reader and writer roles; the person registers the qualification catalog as registrar and then writes as a module writer only |
| `closure` | The scoped closure check (ADR-011 D8, AC11) passes for those roles and the person |
| `write`, `replay` | Two nodes (one with a 300,000-byte body) and one association edge in one group; replay of the same request returns the original result |
| `reads` | Object, edge, neighborhood, history and feed reads return the body exactly |

The receipt names the server version, the installer's attributes, the event triggers and the
versions of Python, psycopg, libpq, `umf-truss` and `umf-weft`. The run does not drop what it
creates; use a disposable database.

CI runs it on every pull request against a local PostgreSQL 18.7 shaped like Lakebase: an installer
with `CREATEROLE`, no superuser and membership in the platform's superuser-like role, and
superuser-owned `ddl_command_end` triggers that grant the platform's gateway, superuser, reader and
writer roles on every new object, as recorded in CONTRACT-008 (2026-12-10). That proves the run
and the managed-service install path; it does not qualify Lakebase. **Lakebase is not qualified**
until the run passes on a real Lakebase database and a CI job repeats it there. ROADMAP lists the remaining steps.

### Copy stores

**Status:** installation, catalog validation, write guards, position reset, SQL replace and the SQL changes reader are implemented.
Copy-store admission requires a Weft wheel with the fixed-body check ([ADR-013](../adr/ADR-013-embedded-go-library.md) D1).
A *copy store* is an installation with `key_reuse` `"allow"`; every other one is an *ordinary store*. A
copy store keeps its graph in the usual object, edge and key tables. Instead of a journal it has
`truss.graph_copy_item`, one row for each item. In an ordinary store the routines below refuse
and the two new tables are not used. Its one other change is that `key_reuse` is now fixed.

#### Option and tables

- `install_in_transaction` takes `key_reuse`, `"forbid"` (default) or `"allow"`, and refuses any
  other value before it runs SQL. It passes the value as the transaction setting
  `truss.install_key_reuse`, and so does every other installer. The new file `graph-copy.sql` is
  installed just before `feed.sql`, which copies the settings. Its first statement stores the value.
- Afterwards an `UPDATE` or `DELETE` of the `key_reuse` row and a `TRUNCATE` of `truss.setting`
  are refused `55000`.

`truss.graph_copy_state` has exactly one row from installation on, with the key `singleton` true:

| Column | Meaning |
|---|---|
| `epoch uuid` | From `gen_random_uuid()`, at installation and at each reset |
| `scopes jsonb` | `{"<type id>":"<scope property id>"}`, one entry for each node type |
| `modules jsonb` | `[{"documentId":…,"moduleId":…,"write":true}]`, every module a caller needs |
| `last_replace_xid xid8` | Greatest xid of a successful copy write, including no-ops. Null before the first write |
| `write_xid xid8` | Top-level xid of the most recent successful copy write or the active writer while the guard is open |
| `writing boolean` | True while a copy writer is applying its checked plan. Initially false |

`truss.graph_copy_item` has one row for each key that was ever stored:

| Column | Meaning |
|---|---|
| `kind text`, `type_id int`, `key_sha256 bytea` | Primary key. `node` or `link`; the record or relationship id; SHA-256 of `key_bytes`, generated by PostgreSQL |
| `key_bytes bytea` | The result of `derive_catalog_key_tuple` for the key |
| `live boolean` | False after a delete |
| `object_id bigint`, `edge_id bigint` | The rows of a live item; `edge_id` only for a link |
| `version bigint` | 1 for a new item, then one more for each change |
| `xid xid8` | Transaction that wrote this row last |
| `item text` | Exactly what `graph_changes` sends for this key now |

A change replaces the row, so a copy store has no history. The index `graph_copy_item_xid` on
`xid` supports reads from a position.

#### Catalog

The vocabulary `truss.graph`, version `0.1.0`, is owned by Truss. A record with it is a node type,
and the named field holds its scope. `hosts/go/testdata/docs.umf.json` is a complete catalog when
its `vocabularies` is `{"truss.graph": {"version": "0.1.0"}}` and the `extensions` of its record
`Document` is exactly this:

```json
{"truss.graph": {"scope": {"module": "docs", "element": "Document-project"}}}
```

In a copy store a trigger after `UPDATE` of `truss.schema_head`, named to run after
`runtime_type_schema_capture`, locks the state row and refuses `0A000` when `last_replace_xid` is
set. So the catalog is fixed after the first committed graph write, whether Replace changes data
or a batch write is a no-op. Otherwise it reads the current documents and
refuses `22023` with the qualified record or relationship and the violated rule in DETAIL unless
all of this holds:

- Every record is either a node type, with the extension, or the association record of exactly one
  relationship, without it. It has exactly one key, the primary key.
- The extension has the version and shape above. The scope field is the first field of the
  primary key, required, a string, with cardinality `one`.
- Every relationship is directed and independent, has an association record, and has only node
  types as source and target. The primary key of its association record is one required string.

It then stores `scopes` and `modules`. `modules` has the modules of all node types, relationships
and association records, with `write` true, and the `value_readers` of their types in
`runtime_type_schema`, which include the owners of nested items. A module that only owns values has
`write` false. A link belongs to the scope of its source. An acceptance that changes nothing does
not update `schema_head` and stays allowed. An
ordinary store ignores the vocabulary.

#### One writer

One trigger function, `runtime_copy_guard`, with `ENABLE ALWAYS` triggers before `INSERT`, `UPDATE`,
`DELETE` and `TRUNCATE`, protects these tables. In a copy store it refuses `0A000`:

| Tables | Refused |
|---|---|
| `object`, `edge`, `object_key_bucket`, `key_bucket_guard`, `graph_copy_item` | `TRUNCATE` always. Other writes unless `writing` is true and `write_xid` is the current transaction |
| `object_key_reservation_bucket`, `runtime_object_attempt`, `runtime_create_group`, `record_source`, `runtime_import_source`, `journal` | Always. The journal and its installed partitions each have a statement guard. Creating another partition requires installing its statement guard in the same transaction |
| `graph_copy_state` | Everything but these four changes of its row, each with no other column changed |

1. `epoch`, while `writing` is false: the reset.
2. `scopes` and `modules`, while `last_replace_xid` is null: catalog acceptance.
3. A writer opens the guard by setting `writing` to true, assigning its top-level xid to
   `write_xid` and advancing `last_replace_xid` to the greater of its old value and that xid.
4. The active writer closes the guard by clearing `writing` with the same `write_xid`.

Both writers open the guard before their first write and close it after their last. An error
undoes both. A later writer takes the writer lock and sets its own xid before it can write
through a stale flag. A separate row trigger refuses physical graph rows written by nested
trigger statements. The writer explicitly deletes the object key before deleting its object. No role but the owner has a privilege
on any of these tables or on a partition, which the closure check already requires. So no other
routine can write the graph, also not in the same transaction. One that refuses earlier with an
error of its own keeps it. In an ordinary store only the two new tables are guarded, and refuse
every write.

`runtime_create_commit_check` and `runtime_object_commit_check` get one first statement: in a copy
store, return. The condition is the fixed setting, so it never holds in an ordinary store, whose
checks stay as they are. `graph_replace` compares its own result before it returns, so nothing
depends on when constraints are checked or on savepoints.

`object.read_by_key`, `edge.read_by_key` and `edges.neighborhood` work as in an ordinary store.
Everything that reads history or the feed is refused `0A000` with the message `this store keeps no
history`, before any result and before a checkpoint moves. One small function does it. It is called
first in the two shared ones, `runtime_feed_authorize` and `runtime_history_entity`, and in the
reads that use neither: `graph_read_after`, `graph_association_partner`,
`query_object_attribution`, the installed override of `runtime_read_mutation_group_audit`,
`page_mutation_group_audit`, `read_import_load_chunk` and `page_import_load_audit`.
The five feed source custody routines also call it first, before checking their inputs or
looking up a custody record. Installation skips the historical attempt timestamp backfill
for copy stores because they have no retained attempts.

#### Routines

All are `SECURITY DEFINER` with the settings of the routines in `graph.sql`, and take
`expected_release text, expected_digest text` last. Each has a `person_` wrapper with the same
arguments and result, granted to `PUBLIC` as the others are.

| Routine | Result | Wrapper mode | `EXECUTE` on the routine |
|---|---|---|---|
| `truss.graph_replace(original_set bytea, original_options bytea, …)` | `bytea` | `write` | Module writer roles |
| `truss.graph_changes(after_position text, …)` | `SETOF text` | `read` | Module reader and writer roles |
| `truss.graph_reset_positions(…)` | `bytea` | `registrar` | Registrar role; checks `runtime_person(true)` |

Results are UTF-8 JSON; counts and versions in them are decimal strings. After a refusal or a
raised error nothing is written. The transaction stays usable: a refusal is a normal return, and
the host rolls back to its savepoint after either (Weft CONTRACT-020 §14).

| The routine gives | Condition | The host reports |
|---|---|---|
| `{"outcome":"refused","reason":…}` | The tables below | `refused` with the reason as code and the other members as detail |
| `P1403` | A module right is missing | `refused`, `authorization_denied` |
| `55P03` | A catalog or grant row is locked, or another writer is active during a reset | `refused`, `busy` |
| `0A000` | Other release or digest; an ordinary store; not `READ COMMITTED`; `fsync` off for a replace or reset | `error` with the SQLSTATE |
| `22023` | Input without the shape below; options over 1 MiB | The same |
| `25001` | `graph_changes` in a transaction that has a transaction id | The same |
| `55000` | What `graph_replace` stored is not what it was given | The same |

`graph_reset_positions` takes the writer lock and locks the state row without waiting. It turns
`synchronous_commit` on, stores a new `epoch` and returns `{"outcome":"reset"}`. It leaves
`source_epoch` alone and works before the first replace.

**Duties of the program that owns the transaction and the server.** Truss cannot check these.

- `synchronous_commit` stays on until a replace or a reset has committed. Otherwise a crash can undo
  a graph that a reader has already copied, while its position still looks valid.
- After a restore, copy, rollback or promotion, a reset commits before anyone may call
  `graph_changes` or `graph_replace` on that database.
- Package `local` does both. It pins the setting on its server and connections, and resets under
  its start lock before it serves. It resets as a login that has the registrar role, is not a
  superuser and is never given to the caller.

#### One item

A *cell* is a CONTRACT-010 value in the form that `object.props` stores. A *type* is
`[document id, module id, record or relationship id]`. A *key* is the array of primary-key cells
in key order. `values` holds the other fields by name. A field without a value is left out; an
explicit null is `{"kind":"null"}`. There are four items:

```json
{"node": {"type": ["docs","docs","Document"], "key": [{"kind":"string","text":"alpha"},{"kind":"string","text":"a.md"}],
          "values": {"title": {"kind":"string","text":"A"}}, "version": "1"}}
{"link": {"type": ["docs","docs","links"], "key": [{"kind":"string","text":"l1"}],
          "source": {"type": ["docs","docs","Document"], "key": [{"kind":"string","text":"alpha"},{"kind":"string","text":"a.md"}]},
          "target": {"type": ["docs","docs","Document"], "key": [{"kind":"string","text":"beta"},{"kind":"string","text":"b.md"}]},
          "values": {"kind": {"kind":"string","text":"cites"}}, "version": "1"}}
{"deletedNode": {"type": ["docs","docs","Document"], "key": [{"kind":"string","text":"alpha"},{"kind":"string","text":"a.md"}]}}
{"deletedLink": {"type": ["docs","docs","links"], "key": [{"kind":"string","text":"l1"}]}}
```

Two spellings can be one key: the decimals `1.0` and `1.00`, or the integers `0` and `-0`. A key
keeps the spelling of its row in `graph_copy_item`, also when that row is a delete. `graph_replace`
uses it in the item, in the ends of links, in a delete and in the key fields of the object. So a
new spelling alone is no difference, and a copy that finds rows by the text of the key never holds
one key twice.

The *size* of an item is the number of UTF-8 bytes of the whole item as `jsonb::text` writes it.
That text is stored and sent. The limit is 1,048,576 bytes.

#### `graph_replace`

`original_set` is the complete set. `nodes` and `links` hold the content of the items above,
without `version`:

```json
{"interfaceVersion": "truss-graph-replace/0.1.0",
 "scopes": [{"name": "alpha", "nodes": [{"type": [], "key": [], "values": {}}],
             "links": [{"type": [], "key": [], "source": {}, "target": {}, "values": {}}]}]}
```

`original_options` is `{"remove": ["gamma"], "allowEmpty": false}`. Both documents are JSON objects
with all these members, and without repeated or other ones. The set carries exact cells.
Numeric cell text is a JSON string. A bare JSON number anywhere in the set is a shape error.

**Checks, in this order.** The first that fails ends the call. It finds everything that is wrong, as
`{"outcome":"refused","reason":…,"total":"3","scopes":[…],"nodes":[{"type":…,"key":…}],"links":[…]}`.
`total` and the three lists are always there. For `invalid` each node and link also has `"fields"`,
a list of names. The names `type`, `key`, `source` and `target` also identify
invalid parts of the item itself.

**At most 100 entries are listed**, over the three lists together: first scopes, then nodes, then
links, each in the order of the set, and stored scopes by name in byte order. Each scope name and each
type and key is listed and counted once. `total` is the number of entries before the cut. `fields`
has at most the first five names in byte order; `total` does not count names.

This always fits in the 48 MiB that Weft accepts as results. Everything listed is in this set, or
for stored scopes was in an earlier one, so it is at most 16 MiB, or 4/3 times that with the spaces
of `jsonb::text`. Only names of missing fields come from the catalog: 4,096 bytes each, six times
that when escaped. With 100,000 bytes for the rest, base64 and its line ends written as `\n`:

(4/3 × 16,777,216 + 100 × 5 × 24,580 + 100,000) × 4/3 × 78/76 < 50,331,648 bytes.

| # | `reason` | Condition | Lists |
|---|---|---|---|
| 1 | `too_large` | `original_set` is over 16,777,216 bytes, checked before it is parsed | nothing |
| 2 | `busy` | `pg_try_advisory_xact_lock(1953658227,1735549296)` is false | nothing |
| 3 | `second_replace` | `write_xid` is the current transaction | nothing |
| 4 | `invalid` | An unknown type; a key or value that the catalog refuses; a field that is undeclared, or required and missing, or a key field in `values`; an end of a type that the relationship does not allow (`fields` has `source` or `target`); a link key outside 1 to 2,688 UTF-8 bytes, the bound for the edge key index; a key whose `key_bytes` would be over 1,048,576 bytes in `object_key_bucket` | nodes, links |
| 5 | `duplicate` | A scope name twice in `scopes`, or also in `remove`; a node type and key twice; a link type and key twice, in any scopes | scopes, nodes, links |
| 6 | `wrong_scope` | The scope field of a node, or of the source key of a link, is not the name of its scope | nodes, links |
| 7 | `empty` | A scope without nodes; or no scopes while `allowEmpty` is false | the scopes |
| 8 | `unlisted_scope` | A stored scope is neither in `scopes` nor in `remove` | scopes |
| 9 | `missing_end` | An end of a link is not in the set | links |
| 10 | `multiplicity` | A node has fewer links of a relationship than its minimum or more than its maximum, counted as `runtime_graph_validate_object_qualified` counts | nodes |
| 11 | `too_large` | An item is over the limit, with the version it would get | nodes, links |

After check 2 it locks `schema_head` `FOR SHARE NOWAIT` and the copy-state row
`FOR NO KEY UPDATE NOWAIT` before it reads the graph. It then requires,
once and not for each item, `runtime_module_writer` for every module with `write` and
`runtime_can_read` for the others. Values are made canonical with `canonical_authored_object_cell`
and checked with `valid_property_value`; keys are checked and encoded with
`derive_catalog_key_tuple`. Two keys are equal when these bytes are equal. A name in `remove` that
is not stored is ignored.

**Differences.** An item is compared with the live row of its key in `graph_copy_item`, without the
version. The row is found by its hash, and a row with other `key_bytes` raises `55000`. The item is
created, changed or unchanged. A live row whose key is not in the set is deleted. A
key that returns is a new item, with new object and edge ids and version 1.
A link's finished endpoints use the retained spelling of each matched node's key. For a node
whose key has no stored row yet, they use the spelling of that node in the set.

The private `runtime_graph_replace_check` takes the original set and options, the native actor
OID issued by `runtime_person(false)`, then the release and digest. It returns the refusal or
`outcome: checked` with the pinned catalog revision and planned items, including unchanged
items. Besides the finished item text it carries the native type, key number, hex key bytes,
canonical properties by property id, resolved endpoints and any current row ids needed by the writer.
This step never opens the state row's write guard.

**Writing:**

1. Set `synchronous_commit` to `on` and open the shared copy writer guard. This also happens
   when nothing differs.
2. New objects and their keys, then new edges.
3. Changed objects, then changed edges. A changed link keeps its ids, also when its ends change.
4. Deleted links, each with its edge row before its object. Then deleted nodes.
5. `graph_copy_item`: one row for each item that differs. A deleted one gets its delete item.
6. The comparison below. Then `writing` is cleared before the successful return.

Every normal refusal happens before opening the write guard. Once it is open a failure raises
and rolls back the whole operation, including the state change.

New nodes come before links and deleted nodes last, because the edge table checks its ends at once.

| Row | Content |
|---|---|
| `object` | `ver` is the item's version, `rev` the catalog revision; `retained`, `root_id` and `root_type` are null |
| `edge` | `order_key` is the text of the link's key; `ver` stays 1; `props` is `{}` |
| `object_key_bucket` | One for each object. `namespace_bytes` and `key_bytes` as `lookup_key_at_profile` builds them, `original_context_bytes` is `{"profile":"truss-graph-copy-key/0.1"}`. A missing `key_bucket_guard` row is added; its `generation` is not used |

No row is written to `edge_limit`, `key_tombstone` or the tables that the guard always closes.

**The comparison** takes the expected differences, as they were computed before the first write, and
raises `55000`, so that nothing is stored, unless all of this is true:

- The rows of `graph_copy_item` with this `xid` are exactly the expected ones, by `kind`, `type_id`
  and `key_bytes`. In each, `live`, `version` and `item` are as expected, also in a delete.
  The table generates its hash from `key_bytes`.
- For each live one, the item built again from `object`, `edge` and the catalog is the same text.
  Its object has exactly one row in `object_key_bucket`, with the expected key number, namespace
  and key bytes.
- For each delete, the old object, edge and key row are gone.
- The numbers of all `object`, `edge` and `object_key_bucket` rows are what the live rows of
  `graph_copy_item` need.

The result is `{"outcome":"replaced","created":"2","changed":"0","deleted":"0","unchanged":"0"}`,
where a link counts once.

#### `graph_changes`

After the checks for the raised errors it runs one statement, `RETURN QUERY SELECT * FROM
truss.graph_changes_answer(after_position, <role id of the caller>)`. That gives either the answer
or one refusal row, the first that applies:

| `reason` | Condition |
|---|---|
| `authorization_denied` | For some module in `modules`, the caller is not a member, directly or through other roles, of its reader or writer role in `module_access`. This is the rule of `runtime_can_read_qualified` |
| `not_ready` | `last_replace_xid` is null |
| `start_over`, with `"detail":"malformed"` | `after_position` has not the form below |
| `start_over`, with `"detail":"epoch"` | Its installation or epoch is not the current one |
| `start_over`, with `"detail":"future"` | Its transaction exceeds the position this snapshot would return |

The answer is rows `{"part":"1","items":[…]}`, numbered without gaps from 1, then one last row
`{"position":"…","parts":"1","items":"4"}` with the totals. With no items there are no part rows.
An item over 262,144 bytes is alone in its part. The others are grouped by the total size of the
items before them, divided by 262,144 and rounded down.

- **Position**: `truss-graph-copy/0.1:<installation id>:<epoch>:<xid>`, where `<xid>` is
  the lesser of `pg_snapshot_xmin(pg_current_snapshot())` and `last_replace_xid + 1`. A crash can
  let PostgreSQL reuse transaction numbers above the durable copy-write high-water mark. The position is opaque
  to callers.
- **Without `after_position`** (null): `item` of every live row, no deletes.
- **With it**: `item` of every row with `xid >= <xid>`. The transaction of the old position is
  included. So each key comes once, as it is now or as a delete, whatever happened in between.

**What a copy must allow for.** Items come in no promised order: a link can come before its ends,
and a node can be deleted before its links. A delete can name a key that the copy never had. Only
the complete answer, applied to the graph of its `after_position`, is a graph that was committed.
So a copy has one row for each type and key, no foreign key from a link to its ends, and shows
nothing of an answer before all of it is applied.

**One moment.** `truss.graph_changes_answer(after_position text, person oid) RETURNS SETOF text` is
`LANGUAGE sql STABLE` with a `BEGIN ATOMIC` body of one `SELECT`. Nobody but the owner may execute
it. It reads only `graph_copy_state`, `graph_copy_item`, `catalog_runtime_installation`,
`module_access`, `pg_auth_members` and `pg_roles`. It calls no Truss function, and only functions of
`pg_catalog` that are on the list of the check below. That list has no `has_…_privilege` and no `to_reg…`
function, because they read the newest catalog and not the snapshot. It locks no rows, so it
works in a `READ ONLY` transaction. Besides it, `graph_changes` and its wrapper call only
`require_person_invocation`, `runtime_person` and `runtime_current_installation`.

#### Admission

- `person-entrypoints.json` gets the three wrappers, with the arguments, mode and result above,
  volatility `v`, and `set` true for `graph_changes` only. `catalog_runtime.py` grants the routines
  where it grants the others. The copy-store admission step adds the three wrappers to
  `GRAPH_ENTRY_ROUTINES` and checks the reset routine's registrar grant. The registrar is supplied
  separately from the module roles. The Python adapter issues a second Weft inspection for reset's
  explicit call closure, with the registrar ACL in a separate role slot. The main inspection checks
  the implicit routines for all writes.
- A copy store qualifies only when both fixed definitions, `graph_changes` and `graph_changes_answer`,
  are installed with the digests below. The check gets them in the member `fixed_body` (Weft
  CONTRACT-020 §13), which needs `truss-host/0.3`. Without it, a check that names
  `person_graph_changes` as an entry fails.
- Weft's `graph.closure.inspect` also checks the body of `graph_changes_answer`. PostgreSQL keeps the body as
  a parsed tree, `pg_proc.prosqlbody`, with the object id of every table, view, function, aggregate
  and operator in it. The check takes these ids from the tree and compares them with two fixed
  lists: the six relations above, and the built-in functions and operators. It fails, and names the
  object, for any other one. Each Truss relation must be an ordinary table owned by the
  installation owner, with no inheritance, partitions, row policies or rules.
  `pg_roles` is the one view allowed.
- These lists, and the SHA-256 of the definitions of `graph_changes` and `graph_changes_answer`, are
  declared in the runtime declaration `_catalog_runtime/graph-closure.json`: hand-written host data,
  digest-pinned by the runtime manifest, which the closure host reads and passes to Weft. Nothing
  generates or regenerates the declaration and `regenerate-migration-baseline.py` does not
  change it, so a new baseline cannot hide a change. The definitions are read with `search_path`
  set to `pg_catalog, pg_temp`, because PostgreSQL prints a parsed body differently under another.
- Each digest is passed with its signature: the name and the argument types only, as `format_type`
  prints them, so `graph_changes(text, text, text)` and `graph_changes_answer(text, oid)`. These are
  not the identity arguments of the baseline, which include argument names. Functions and
  operators in the lists have the same form, and all names there have their schema.

#### Bounded write for copy stores

`graph.apply_batch` puts or deletes a bounded set of nodes and links in one caller-owned
transaction. Each qualified, canonical key can occur once. Puts replace all declared values
and, for a link, both endpoints. Omitted keys are untouched. Each link must end at live nodes in
the resulting graph, and each surviving endpoint must satisfy its catalog multiplicity at every
commit. A batch can use nodes committed by earlier batches or put in the same batch. This
operation shares Replace's exact values, retained key spelling, versions and item format.
See the [batch write proposal](../graph-copy-batch-write.md) for the wire shape, ordered
checks, authorization and work bounds.

ApplyBatch and Replace share the copy writer lock and write guard. At most one successful graph
write of either kind is allowed per transaction. Both writers use `write_xid` to detect a
second write, including Replace's existing `second_replace` check. Both writers advance
`last_replace_xid` as a durable high-water mark and write each changed item's actual xid.
The catalog freezes and Changes becomes ready after the first committed graph write.
During a multi-batch load each Changes answer describes a committed graph, including any
committed subset of the load.

A refusal comes back as a bounded UTF-8 object with `outcome`, `reason`, `diagnostics`
and `truncated`. Each diagnostic identifies a request array and a zero-based index.
Validation diagnostics name up to five fields in byte order. Multiplicity diagnostics
identify the affected relationship and its source or target side. The reply is capped
at 64 KiB and 100 entries. Native authorization and lock errors retain Replace's SQLSTATE
mappings. The wrapper calls `require_person_invocation` in write mode and uses the complete
copy-catalog grants.

The installed copy-store closure checks the Batch wrapper, its reachable routines and
implicit trigger routines. Admission also compares the installed guard attachments,
copy-state and item columns, and key, endpoint and xid indexes to the pinned release.
Changes keeps its fixed-body check. The caller-facing operation requires a Weft
compile/check pair that calls `person_graph_apply_batch` once under the host savepoint
and checks the bounded result. Weft v0.4.62 ships that pair under protocol
`truss-host/0.3`; the request carries the four arrays and Weft injects
`interfaceVersion` into the stored batch.

#### Bulk-load audit back-check (experimental)

`truss._bulk_load_audit.audit_bulk_load(connection, *, release_input, receipt=None,
limit='128', umf_root=None)` pages the records a bulk load stored out through Weft's
`records.read` program and feeds every checked page into the record-audit bridge
(CONTRACT-020 sections 14.7 and 14.8), compares the five written tables against
the caller-held initial-load receipt the PR 99 driver produced at commit time, and --
since A1s -- projects the whole physical store into bounded normalized facts and checks
them through the storage-fact bridge (`weft-storage-facts/0.1`, CONTRACT-020 section
14.9). The dependency pin is `umf-weft==0.4.63`, the first published distribution carrying
`records.read`, the record-audit bridge and `check_storage_facts`; an unsupported
bridge refuses with a named reason before any SQL is issued.

The structural projection lives in `truss._bulk_load_audit_storage`: per-relation counts,
duplicate key groups, the ten companion anti-joins evaluated in both directions, guard
digest hashes, every column the loader writes, key spellings and edge end types, each
invariant traceable to its documented source. Backend-specific SQL stays at this Python
adapter boundary; Weft's pure checker owns the fact schema and the invariants, so the
same checker runs on any conforming backend. Facts carry id-only digests bounded to eight
examples per companion group and never quote stored payloads or key bytes. Structural
checks always run over the whole store regardless of the record page limit. The report
states receipt coverage explicitly: `complete` only when a present receipt proved the
whole-load item count, otherwise `absent` -- a receipt-less audit cannot verify
whole-record removal and says so, while companion failures remain findings in either
case. `BulkLoadAudit.clean` additionally requires zero storage-fact findings.

The entry point opens a read-only REPEATABLE READ transaction on an idle host-owned
connection. Catalog and document context, every page and every count come from that
one snapshot. The transaction commits or rolls back, and the audit restores the
connection's original autocommit setting. Refusals -- bridge missing or unsupported, invalid
options or receipt, unreadable snapshot, malformed page -- raise named reasons; dirty
records are findings inside the returned report, never exceptions. The receipt
comparison applies to an unmodified load: a written table the receipt does not carry
was never COPYed and expects zero rows, and any drift makes the pass mismatched even
when every stored record audits clean, so drift stays distinct from dirt.

Since F3a the entry point takes a session-level shared advisory lock on the worker
barrier in autocommit before opening its transaction. If begin already holds the
exclusive barrier, the audit waits before taking its snapshot, which then sees any
committed loading state. If the audit acquires the barrier first, begin waits for
the audit to finish. The audit releases its session lock after commit or rollback.
If a barrier command fails with an uncertain outcome, the audit closes the session
to clear any lock.

Within that snapshot the audit reads `truss.schema_head` with the caller's privileges,
then calls `truss.runtime_bulk_reader_admit()`. The gate takes its transaction-level
shared hold on the same barrier and checks durable state. A `loading` generation
refuses with `BULK_READ_BUSY` (SQLSTATE 55P03) before any record page, count or
structural query. Stores with neither the gate function nor the state table retain
their pre-gate behavior. An installation with only one of the two refuses with
`BULK_AUDIT_READER_GATE_MISSING`.

A caller without the catalog head read privilege receives the ordinary catalog
permission error before the gate runs. A role that can read the catalog head and
execute the gate learns the active generation number from an audit's busy refusal.
A successful audit does not expose a settled generation number. The gate runs as
its owner and is revoked from PUBLIC, so the audit does not require direct read
access to `truss.graph_bulk_load`. A role granted direct `EXECUTE` can also invoke
the SQL gate directly, which raises the loading refusal or returns the settled
generation number (NULL when no generation exists). The audit still requires its
ordinary catalog and storage privileges to produce a report. Dedicated role grants
remain follow-on work: F3v qualified the gate through the definer wrappers only and
left every direct grant decision open.
The former bypass surface is closed by the post-F3v follow-on (branch
`easel/bulk-records-read-gate`): `host_operations.run_operation(connection,
'records.read', ...)` and the custody entry point
`host_operations.run_operation_in_transaction(host, tx, 'records.read', ...)` now
pass through `truss._bulk_read_gate` before any program statement runs, so backend
callers -- bare connections and host custody alike -- reach the same gate the audit
reaches. An idle
connection has the gate module own the whole sequence -- probe the installed gate
halves, take the session-level shared worker barrier, then open one REPEATABLE READ
READ ONLY transaction whose first statements pin the snapshot after the barrier hold,
re-check the catalog-head privilege read and admit through
`truss.runtime_bulk_reader_admit()` inside that snapshot. A durable `loading`
generation refuses with `BULK_READ_BUSY` (SQLSTATE 55P03) and no generation detail:
unlike an audit's busy refusal, the refused direct caller never learns which
generation is active, and the server error is not chained either. A connection
already inside a caller-owned transaction -- bare or adopted -- always refuses
`records.read` with `BULK_READ_BARRIER_REQUIRED`, after running the caller's own
catalog-head privilege read inside one savepoint so neither a permission error nor
the refusal aborts the caller's transaction: an EXECUTE-only caller still meets the
ordinary permission error first and never learns a load is running. If the caller's
transaction is already aborted, the gate returns `BULK_READ_BARRIER_REQUIRED`
without running authorization SQL or changing the transaction state. No
database-visible state licenses this shape, because every such state is forgeable by
the session owner: a GUC (set by SQL or even by a startup-packet option), an
advisory hold visible only in `pg_locks`, and a hold taken inside the transaction
may postdate the snapshot that pinned at the transaction's first statement, so
admitting could miss a durable loading generation and read write-surface rows on a
stale snapshot. The sole sanctioned in-transaction caller is the bulk-load audit,
which takes the session barrier itself at session scope before opening its
transaction and runs catalog-head authorization and reader admission inside that
snapshot; its page calls go through the private module-level function
`host_operations._audit_records_read`, which re-applies both steps inside the
snapshot itself and refuses any connection not sitting inside a REPEATABLE READ
READ ONLY transaction. That function is where the guarantee ends: it is a private
function, not a supported surface, and nothing identifies the caller as the audit.
The admission it runs sees only the snapshot it was handed, so a caller that pinned
its snapshot before a loading generation committed misses that generation; and
in-process code holding the connection can query the write-surface tables directly
anyway. Reading a stale snapshot through the private entry is therefore outside
the gate's guarantee, in the same category as trusted raw table access. What makes
the audit's own reads safe is the audit's documented order -- the session barrier
is taken at session scope before its snapshot opens -- not any property the private
function enforces. No public signature carries a channel parameter or flag:
passing `_audit_channel` to either public surface is a `TypeError` at call binding
(`test_public_surfaces_reject_the_audit_keyword`). Continuation pages belong to that audit transaction:
Weft's program refuses a continuation page whose snapshot moved (`snapshot_changed`),
so multi-page pagination is audit-only while the direct surface completes whatever
fits in one page from an idle connection. Stores with
neither gate half retain their pre-gate behavior: the program runs with the caller's
original autocommit setting, including the implicit transaction on a non-autocommit
connection. An installation with only one gate half refuses with
`BULK_READ_GATE_MISSING`. The bulk-load audit is unaffected outside a
load: it holds the session barrier across its own transaction, and its
in-transaction page calls reach only the private `_audit_records_read` entry point. Trusted raw table access is
still not a graph API and stays out of scope; fast mode stays disabled, and enabling
it remains a separate decision with its own qualification.

One gap is reported rather than worked around: the record-audit context identifies a
relationship by its association record type -- the relationship's id and `module.element`
estate the association type's -- while PR 99's catalog keeps `rel_def` in its own id
space and the loader stamps link items with `rel_def.rel_type_id`. An audit over a
relationship-bearing catalog therefore refuses at context preparation
(`RECORD_AUDIT_CONTEXT_INVALID`) before any row is counted. Aligning the two
identities is upstream work in Truss's UMF extension vocabulary or Weft's contract,
not something this entry point papers over.

The F4c lost-publication-reply audit exercises a complete loader-produced node-only
store and requires full verification with zero findings. A separate F4c case
exercises relationship recovery at the same commit boundary. Auditing edges with
separate relationship and association record identities remains a follow-up.

`packages/python/tests/test_bulk_load_audit_native.py` exercises the entry point on a
private native cluster: clean across bounded pages, matched and mismatched receipts,
refusal before SQL when the bridge is absent, and a read failure that never reports
clean. The A1s additions cover the eleven prototype defects injected natively (missing
companions refuse the read; duplicates, wrong guard hashes, removed rows and receipt
drift surface as named storage findings; identity permutations and payload tampering are
reported as documented blind spots), receipt-less coverage reporting, structural checks
that stay whole-store under tiny page limits, and the clean-with-receipt positive control.
The F3a tests call the audit in both orderings with the real begin control. Begin
waits for an audit that takes the barrier first, and an audit queued behind begin
refuses with the newly committed generation. A fabricated `loading` row refuses
before the scan, and changing it to `loaded` allows a clean audit of the unchanged
fixture corpus. Tests also cover the catalog privilege check, a partially installed
gate, default non-autocommit connections and lock cleanup after success, refusal
and a read error.

#### Bounded parallel bulk COPY (experimental, F4)

`truss._bulk_load_parallel.load_parallel(connection, worker_connections, segments_of, *,
max_workers=4, max_queue_bytes=4 MiB)` is the fast-mode companion of the H1 single-transaction
driver: explicit host orchestration, still no server-side scheduler and no enablement switch.
The controlling session runs the F2r controls -- `runtime_graph_bulk_begin(expected_generation)`
fences the generation, `runtime_bulk_reserve_publishing()` holds the single publishing xid open
in a transaction that stays open until `runtime_graph_bulk_end` commits the one publication --
while at most `min(max_workers, len(worker_connections))` caller-provided dedicated connections
stream loader-rendered segments through the allowlisted COPY FROM STDIN sink, one COPY
transaction per queued unit under `runtime_bulk_worker_admit`'s generation fence. The pending
queue is bounded in encoded bytes and the concurrency in worker count; the first failure
cancels every worker statement, joins the workers, aborts the fenced generation and only then
propagates, so a failed run leaves the five tables truncated, the exact prior surface restored
and the store inert. The controller's preflight and guard read run in their own committed
transaction, so a psycopg-default (non-autocommit) controller still commits `begin` itself and
workers are admitted against the durable loading row; and only a COMMIT that lands marks the
generation published -- a publication commit that fails server-side is settled with an explicit
rollback before the abort runs in its own committed transaction, never left loading with the
indexes dropped. Connections belong to the host: the module rolls back or cancels its own
statements on them and never closes any of them nor any pool they came from.

Preflight matches the driver's policy -- installed-store digests, canary keys through the
loader's Rust encoder, the installation marker and the compiled UMF pin -- and runs outside
the fence, keeping the SQL-parity canary leg out of the measured load window. Publication
validates the closing summary against the delivered receipts, reserves both allocation
sequences past the stored maxima and lets `runtime_graph_bulk_end` restore the
captured indexes, constraints and triggers plus prove item parity server-side; no
critical-path database scan for UMF, keys, item parity or audit happens app-side. Refusals
named in Python (`BULK_PARALLEL_BOUNDS`, `BULK_RECEIPT_MISMATCH`, shared or busy connections)
are distinct from the fenced controls' tokens, which propagate unchanged. Guards stay on:
the module opens no grant and changes no default. It stays experimental -- accepted
publication waits for the F4c/F4m evidence review.

#### Fast-load reader gate coverage (F3v)

Since F3v every supported reader route takes the shared worker barrier gate
(`truss.runtime_bulk_reader_admit()`, graph-copy.sql) after its ordinary admission
and before it reads any retained or write-surface row. A durable `loading`
generation refuses each route with `BULK_READ_BUSY` (SQLSTATE 55P03, psycopg
`LockNotAvailable`) naming the active generation; settlement -- abort, completion
or a failed generation -- restores the route with the previously answerable data.
Ordinary stores fence identically: the gate reads only the durable state table,
so an ordinary store holding accepted history refuses during a fenced window and
returns byte-identical retained values afterwards; only the contractual
safe-watermark frontier moves forward, because the fence commit is itself a
committed transaction.

| Entrypoint | Gate position | Admission ahead of the gate | Introduced |
|---|---|---|---|
| `person_lookup_string_key` / `lookup_string_key` | `key_read_selection`, before key-profile value validation and any bucket scan | person invocation, module readability (quiet `NULL` first), installed release | F3 |
| `person_graph_edge_by_key` / `graph_edge_by_key` | before the edge row lookup; the relationship module and its association record module are checked again against live membership before any answer is returned -- an absent key included -- and a found edge's whole readership, including the declaring modules of every returned value, is checked once more after its row is built, so a revocation committed while the read ran refuses with `current graph reader required` | module readability and installed release | F3 |
| `person_graph_incident_edges` / `graph_incident_edges` | before the neighbourhood scan; the node's owner module, every admitted edge and the declaring modules of every returned value are checked again against live membership after the catalog-revision check and before the page is returned, so a revocation committed while the scan ran refuses with `current graph reader required` | module readability and installed release | F3 |
| `person_graph_changes` / `graph_changes` | before any streamed part row or final position, resume requests included | module membership, READ COMMITTED, committed-position requirement | F3f |
| `_bulk_load_audit.audit_bulk_load` | in-transaction after the catalog-head read, under the session barrier hold | session-level shared barrier lock, catalog head privilege | F3/F3a |
| `host_operations.run_operation(connection, 'records.read', ...)` and `host_operations.run_operation_in_transaction(host, tx, 'records.read', ...)` (the direct adapter surfaces) | before any program statement runs: an idle connection takes the session barrier and pins its REPEATABLE READ snapshot under it; a caller-opened transaction always refuses with `BULK_READ_BARRIER_REQUIRED` after the catalog-head privilege read, inside one savepoint -- no database-visible state (GUC, startup-packet option or `pg_locks` hold) licenses it, because all of it is forgeable by the session owner; only the private module-level
`host_operations._audit_records_read` entry point proceeds, re-applying the catalog-head privilege read and reader admission inside the snapshot -- no public signature carries a channel keyword | session-level shared barrier hold, catalog head privilege read ahead of the refusal | records-read gate follow-on |
| `person_graph_read_after` / `graph_read_after` | after the admission loop, before the first journal statement | store kind (`this store keeps no history` on copy stores), installed release, bounded request, and document/module membership resolved from `truss.schema_doc` for every selected document: an undeclared document or module refuses with P1403 (`authorized feed document required`, `current feed module reader required`) before the gate, so a refused caller never learns about a loading generation; a selected document that declares no modules authorizes nobody and takes the same refusal, so an empty-modules selection can never skip admission; every admitted document/module pair is checked again against live membership after the catalog-revision check and before the page is returned, so a revocation committed while the read ran refuses with `current feed module reader required` | F3v |
| `read_history` | after `runtime_history_entity`, before any journal row | store kind, entity authorization and existence | F3v |
| `person_graph_entity_events` / `graph_entity_events` | after `runtime_history_entity`, before the first journal group is collected; every collected group dependency is checked again against live membership after the response is built and before it is returned, so a revocation committed while the read ran refuses with the group's own reader requirement | store kind, entity authorization and existence | F3v |
| `person_graph_association_partner` / `graph_association_partner` | after `current graph reader required` (P1403), before the snapshot-frontier comparison and any journal row is decoded; an invisible xid still answers NULL on an idle store, but a loading generation refuses ahead of that early return; the answer, a matched partner id or no partner, is re-checked against live module membership before it is returned, so a revocation committed while the scan ran refuses with `current graph reader required` | store kind, person invocation, installed release, bounded partner request, association relationship and reader admission | F3v |
| `person_lookup_import_source` / `lookup_import_source` | after `runtime_history_entity` and output-bound validation, before any source-ledger row is read | store kind, entity authorization and existence, bounded provenance output | F3v |
| `person_get_object` / `get_object` (`get_object_at_profile`) | after the installed-release pin, values-readability check and definition-pin read, before the frozen object statement | person invocation, module/type/values admission | F3v |
| `person_page_objects` / `page_objects` (`page_objects_at_profile`) | after bound checks, cursor-seal checks and the definition-pin read, before any retained page row | person invocation, module readability, installed release | F3v |
| `person_get_edge` / `get_edge` (`runtime_edge_read`) | after module/relation admission and values readability, before the frozen edge statement | person invocation, installed release, bounded edge selection | F3v |
| `person_page_edges` / `page_edges` | after relationship/anchor-type admission, before any retained anchor or edge row is read | person invocation, module readability, installed release | F3v |
| `person_traverse_objects` / `traverse_objects` | after hop admission and expansion-scope authorization, before any retained edge or object row is observed | person invocation, installed release, bounded traversal | F3v |
| query profiles (the `query_scope` choke point behind every `person_query_*` route: objects, edges, seek, export, selective, entity-load, entity-times) | one gate after `query_scope_at_abi`: binding keys, interface version, installation pin and full document/module authorization run first, so an unauthorized caller never reaches it | person invocation, installed release, document/module membership | F3v |
| temporal profiles (the `query_temporal_scope` choke point behind `person_query_temporal_objects`, `person_query_temporal_page_objects` and their cursors) | one gate after temporal capability and temporal-ABI binding authorization | person invocation, installed release, temporal ABI 1.3 | F3v |
| `read_feed` / `reread_feed` | after `runtime_feed_authorize`, before the retained checkpoint or journal interval is read | consumer membership, exact release/digest, complete source authority | F3v |
| `acknowledge_feed` | after `runtime_feed_authorize` and the custody mutability assertion, before the delivered interval is reproduced through `runtime_feed_page` and the checkpoint moves | consumer membership, exact release/digest, complete source authority, feed custody fence | F3v |
| `person_preview_group_conditions` / `preview_group_conditions` (`runtime_evaluate_preconditions_preview`) | one gate after `runtime_condition_inventory_preview`: interface/profile/catalog validation, condition count and bound limits, unique condition IDs and every condition's definition, endpoint and owner-read authorization run first, so an unauthorized caller never reaches it and all five condition kinds answer the same refusal over a loading generation | person invocation, installed preview runtime pin, selected condition-preview profile, per-condition owner read authority (P1403) | F3v |
| `person_page_mutation_group_audit` / `page_mutation_group_audit` | after store-kind history admission (`this store keeps no history` on copy stores), person invocation and enrolled module auditor membership, before any candidate transition journal is materialized through `runtime_read_mutation_group_audit`, so an enrolled auditor never receives committed mutation metadata over a loading generation | store kind, person invocation, enrolled auditor membership (P1403) | F3v |

On a copy store the history, feed-read, event, partner and provenance routes keep
their contractual `this store keeps no history` refusal (SQLSTATE 0A000) ahead of
the gate: store-kind admission precedes the gate everywhere, so the gate neither
shadows nor changes that mapping. The gate function and the `truss.graph_bulk_load`
state table stay private to the installation owner: module roles hold no table
read and no direct `EXECUTE` on the gate, reaching it only through the definer
wrappers. The installed closure qualifies the whole reader call graph -- the
extended object/edge/page/traversal/query/temporal/feed (reads, acknowledgements),
condition-preview and provenance readers are
explicit closure entries alongside the F3/F3f routes, all declared in
`_catalog_runtime/graph-closure.json` -- so a changed route or
gate definition fails `graph.closure.inspect` with a named definition difference
(`definition differs from the release`). The shared gate body additionally carries
a fixed digest pin recorded in that declaration and compared host-side, independent
of the regenerable migration baseline: nothing regenerates the declaration, so
regenerating the baseline never re-qualifies a changed gate (`reader gate body
differs from release pin`). The scoped closure check passes on both a copy store
with its registrar-scoped entries and an ordinary store with its ordinary entries.

Ungated by design: `group_context`, `import_context` and `reached` read catalog
configuration rather than retained rows, and the load-audit readers
(`read_import_load_chunk`, `page_import_load_audit`) exist to inspect the load
surface itself; none reads a COPY-surface retained row, so none takes the gate.
`acknowledge_feed` re-reads retained journal, import-source and reservation rows
for the consumption handshake through `runtime_feed_page`; those rows sit outside
the five COPY-surface tables and an acknowledgement never returns a COPY-surface
value, but the handshake reproduces the delivered interval and moves a durable
checkpoint during a fenced window, so it takes the gate after consumer admission
and the custody assertion like `read_feed` and `reread_feed`. An earlier revision
left it ungated on the strength of that reasoning; the re-review found the
interval reproducible mid-generation, and the contract now gates it.

The mutation-group audit page was left ungated on the same reasoning until the
third-round re-review found that an enrolled module auditor still received
committed mutation metadata while the same store's history readers were fenced
with `55P03`; `page_mutation_group_audit` materializes each candidate's retained
transition journal, selecting `truss.journal` for entries stored under
`truss-native-journal-reference/0.1`, so the contract now gates it after
store-kind history admission, person invocation and auditor enrollment, before
any journal materialization.

The last supported non-routine path was the `records.read` audit-adapter surface
described above: it reached the write-surface tables outside every graph entrypoint
without a gate. The post-F3v follow-on moved the gate onto that surface -- see
`truss._bulk_read_gate` and the amendment to the bulk-load audit section -- and
`packages/python/tests/test_bulk_records_read_gate_native.py` qualifies it natively,
failing whenever the gate is removed from either `host_operations` surface. The
independent review follow-on on the same branch closed the three shapes that review
found open -- the custody entry point unguarded, a REPEATABLE READ snapshot pinned
before the barrier grant admitted while loading, and the nested shape disclosing a
load before authorizing the caller. A re-review then showed the marker-based
ordering proof was forgeable: any SQL-settable state -- including a GUC set by the
startup packet -- is under the session owner's control, and a second hold leaks a
shared lock. The gate now consults no database-visible state at all: every
caller-opened transaction refuses `BULK_READ_BARRIER_REQUIRED` on both surfaces
after authorization when the transaction can run SQL, and only the bulk-load audit
proceeds in-transaction through the private module-level function
`host_operations._audit_records_read`, whose gate
helper re-applies the catalog-head authorization and reader admission inside the
audit's own snapshot. The gate's guarantee stops at the two public host surfaces:
the private entry is not a supported surface, it cannot identify the caller as the
audit, and it admits against whatever snapshot it is handed -- a snapshot pinned
before a committed loading generation misses it, and in-process code holding the
connection can read the tables directly regardless. The audit stays safe through
its own order -- session barrier before snapshot -- not through anything the
private function enforces (passing `_audit_channel` to any public signature is a
`TypeError`; `test_private_entry_admission_refuses_a_visible_loading`
proves admission runs on the private path against a loading generation its snapshot sees;
`test_private_entry_enforces_its_preconditions`
proves the shape and authorization preconditions, and the earlier re-review kept
`test_records_read_forged_marker_changes_nothing`)
proves a forged setting -- by SQL or by the startup packet -- changes nothing; the
audit suite proves its pages still flow). Fast mode
stays disabled; enabling it remains a separate decision with its own qualification.

`packages/python/tests/test_bulk_fast_reads_native.py` exercises the full route set
natively: every comparable read answers before a load, refuses by name during one,
and resumes with identical retained values after settlement on both store kinds;
the extended surfaces, traversal, feed reads, acknowledgement, condition preview,
mutation-group audit, read-after ordering (including an empty-modules selection), temporal
profiles and the present-ledger provenance branch each carry a native test that
fails when its individual gate PERFORM is removed; the object page's cursor-seal
validation keeps its precedence over the gate, so a malformed or stale-context
cursor still refuses by its own contract error during a loading generation; the copy-store no-history
refusal keeps its precedence; the gate-tamper closure check (baseline and fixed
pin) and the state-table privacy assertions run on the installed copy store.

## Implementation notes (2026-12-08, updated 2026-12-11)

- Every operation is a Weft compile/check pair (`truss-host/0.3`, Weft
  CONTRACT-020, umf-weft 0.4.60): Weft plans the statements over the installed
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
  `test_graph_closure_native.py` (AC11), `test_graph_string_limit_native.py` (AC21) and
  `test_managed_platform_grants_native.py` (AC22).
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
- Found on 2026-12-12 while designing the Go library (ADR-013):
  `feed.read_after` cannot return a transaction of 300 nodes and 1,600
  edges: it is refused `54000` at 8 MiB and ends with `Round budget exceeded` at 16 MiB. A
  feed position does not name its installation, so one from a replaced store may be accepted. A
  deleted key cannot be put again (`key_conflict`) in an ordinary store, where `key_reuse` is `forbid`.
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
- New host operations join `truss-host/0.3`. The existing graph operations accept `truss-host/0.2`
  and `0.3`.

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
  changes between the statements of one of these reads, edge, neighbourhood
  and history refuse as `busy` (detail `55P03`). This is a retryable observation
  failure. The feed refuses as `catalog_changed` (detail `55P03`).
  The object read returns the complete current value.
  A later read-write read and write on the same connection still succeed.

The native changes-reader tests exercise AC15 and AC16 with direct writes under the copy-store guards. The installed copy-path
tests cover AC14 by applying `graph.changes` after each real replace and comparing the copy
with installed graph reads. They also cover AC15 with the real replace routine and restart
after a committed link replace.
The installation tests cover AC19 before the first replace. The installed copy-path tests cover the other writers after
a committed replace and after a replace in the same transaction.

- **CONTRACT-016-AC21** Input: a 300,000-byte string on a node and on an association edge; one
  string of 1,000,000 escaped bytes; 500,000 two-byte characters; 1,048,576 ASCII letters,
  524,288 two-byte characters and 524,288 quotes; an 8 MiB string. Expected: the first four are
  stored and every read returns them exactly; each of the next three is refused `invalid` with
  detail `resource` and leaves the stored value and version unchanged; the last is an
  `execution_obligation` error, and the next write in the same transaction succeeds.
- **CONTRACT-016-AC20** (ADR-013 V3) Input: creates, a value change, an end change, both at once,
  and deletes of nodes and links, with `graph_replace` in a copy store and with `graph.apply` in an
  ordinary one. Expected: `object.read_by_key`, `edge.read_by_key` and `edges.neighborhood` give
  equal answers, apart from ids, versions and times. A bad value, an empty link key, a missing end
  and a broken multiplicity are refused, and nothing changes. A test trigger then drops a row,
  or changes the text or `xid` of a delete, or the namespace, key bytes or object of a key row, with
  the number of rows unchanged. Each time the call raises `55000` and nothing is stored, after a
  savepoint too, with constraints deferred and immediate.
- **CONTRACT-016-AC13** (V4) Input: stored scopes `alpha` and `beta`, a link from `alpha` to
  `beta`. Expected: a set of `alpha` alone is `unlisted_scope` with `["beta"]`; with `beta` in
  `remove` it is `missing_end` with that link; `alpha` without nodes is `empty` with `["alpha"]`;
  no scopes with `allowEmpty` false is `empty`. A set with 101 links without an end lists the
  first 100 and has `total` `"101"`. No row changes.
- **CONTRACT-016-AC14** (V5) Input: a node and a link are stored, removed, stored and removed
  again; a link gets another value only, and another end only. Expected: the second store has new
  ids and version 1; the second removal succeeds; a copy resumed from a position before or after
  any step equals the store, and no answer names a link's record as a node. A node with the decimal
  key `1.0` is then given as `1.00`, with another value, and again after a delete: every answer has
  its key as `1.0`, and so have the ends of its links.
- **CONTRACT-016-AC15** (V6) Input: a session that holds an exclusive lock on `graph_copy_item`
  commits a replace after `graph_changes` in another session is blocked by that lock, so after it
  has its snapshot. Expected: the whole old graph and a position with which the next answer has the
  change. The position is at most the transaction id of that replace. If a backend crashes after
  transactions have taken numbers without writing WAL, the next replace after recovery is included
  even when PostgreSQL reuses one of those numbers.
- **CONTRACT-016-AC16** (V7) Input: a reader holds a position; the data directory is copied;
  `graph_reset_positions` commits in the copy before any other call; replaces run in the copy
  until its transactions are past the position. Expected: the copy answers `start_over` with
  `epoch`; the original still accepts the position.
- **CONTRACT-016-AC17** (V10) Input: a link whose item is exactly 1,048,576 bytes, with long end
  keys and text that JSON escapes; the same with one byte more. Expected: the first is stored and
  sent alone in its part with the same bytes; the second is `too_large` with that link.
- **CONTRACT-016-AC18** (V11) Input: `graph_changes_answer` is changed to call a function that reads
  a table, to use an operator with such a function, to read another table and another view, and to
  call `has_table_privilege`; `graph_copy_item` gets a row policy; each time with a regenerated
  baseline. Expected: the check fails each time and names the
  object.
- **CONTRACT-016-AC19** (V12) Input: a login with the writer roles of an installed copy store calls
  every routine granted to it that writes except `graph_replace`, and both catalog acceptance routines, before the first
  replace, after it, and after it in the same transaction, and every feed, history and audit routine
  with its own kind of caller. Expected: the content of every guarded table is the same before and
  after. The reads are refused with `this store keeps no history`, and no checkpoint moves. Acceptance works only before the first replace. The same calls give the same results in
  an ordinary store as without the new SQL.
- **CONTRACT-016-AC22** Input: the qualification run on a fresh database whose installer has
  `CREATEROLE`, no superuser and membership in the platform's superuser-like role, under event
  triggers that grant the platform's gateway, superuser, reader and writer roles on each new
  object, with those four roles tolerated. Expected: every step passes and the receipt names the
  server, installer and triggers. With `TRUSS_QUALIFY_ADMIN_URI` and `TRUSS_QUALIFY_PERSON_URI`
  set, the same run passes on that server.
