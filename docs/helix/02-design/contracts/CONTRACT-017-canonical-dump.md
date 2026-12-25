---
ddx:
  id: CONTRACT-017
  type: contract
  activity: design
  status: draft
  authoring:
    home: repo
  links:
    - id: ADR-015
      kind: informed_by
    - id: ADR-002
      kind: informed_by
    - id: ADR-001
      kind: informed_by
    - id: CONTRACT-001
      kind: informed_by
    - id: CONTRACT-002
      kind: informed_by
---

# Contract: Canonical dump

**Contract ID**: CONTRACT-017
**Type**: data (one read-only SQL statement over an installed store)
**Version**: `truss-canonical-dump/0.1` (draft)
**Definition**: [`fixtures/truss-db/dump/canonical-dump.sql`](../../../../fixtures/truss-db/dump/canonical-dump.sql)
**Related**: [ADR-015](../adr/ADR-015-shared-rust-logic-native-io-hosts.md), [ADR-002](../adr/ADR-002-storage-strategy.md), [CONTRACT-001](CONTRACT-001-storage-layout.md), [CONTRACT-002](CONTRACT-002-journal.md)

## Purpose

The canonical dump is one JSON document that states the logical content of a store.
Two stores with the same logical content give the same dump, and a change to one stored value changes it.
Database fixture cases under `fixtures/truss-db/` run it as their last statement and compare its result.
The ADR-015 differential gate compares the dumps of the old path and the new path after the same fixtures.

In stage 2 the definition is the SQL file named above. In L1 it becomes the `truss/dump/*` operation of the
Truss storage crate, with the same output. There is one definition at any time.

## Statement

- The dump is a single `SELECT` that returns one row with one `jsonb` column, `dump`. It reads only the
  `truss` schema and writes nothing.
- It runs as the installation owner, or as a role in `pg_read_all_data`; both give the same dump. A module
  reader role is refused with SQLSTATE `42501` (`permission denied for table object`). `prove.py` checks all
  three on every run.
- A fixture case puts it last and compares it with the `result` oracle of UMF's database harness (one column of
  one row, compared as a JSON value).
- The top-level object has `profile` set to `truss-canonical-dump/0.1` and one member per dumped section. A
  catalog section and `journal` are arrays of row objects, `[]` when the table is empty. The graph sections
  (`object`, `edge`, `object_key`, `object_key_reservation`, `key_tombstone`, `record_source`) are JSON objects
  keyed by a stable identity, `{}` when empty, so that one added or removed row changes one member and does not
  shift the others.

## Dumped sections

Array sections are ordered by the key below; object sections are keyed as shown. "Graph identity" is defined
under normalisation.

| Section | Table | Order or key | Columns left out |
|---|---|---|---|
| `setting` | `setting` | `key` | none |
| `schema_head` | `schema_head` | `id` | none |
| `schema_rev` | `schema_rev` | `rev` | `accepted_at` |
| `schema_doc` | `schema_doc` | `rev, ord` | none; `document` is the verbatim UMF text |
| `schema_change` | `schema_change` | `rev, seq` | none |
| `type_def` | `type_def` | `type_id` | none |
| `prop_def` | `prop_def` | `prop_id` | none |
| `rel_def` | `rel_def` | `rel_type_id` | none |
| `rel_endpoint` | `rel_endpoint` | `rel_type_id, source_type, target_type` | none |
| `relationship_lineage` | `relationship_lineage` | `rel_type_id` | none |
| `key_def` | `key_def` | `type_id, key_id` | none |
| `module_access` | `module_access` | `document_id, module` | none |
| `object` | `object` | graph identity | `id`, `created_at`, `updated_at` |
| `edge` | `edge` | graph identity | `id`, `created_at`, `updated_at` |
| `object_key` | `object_key_bucket` | `type_id/key_num/hex(key_bytes)`, value the object's graph identity | `storage_row_id`, `namespace_bytes`, `namespace_sha256`, `key_sha256`, `original_context_bytes` |
| `object_key_reservation` | `object_key_reservation_bucket` | namespace `typeId/keyNumber/hex(key_bytes)`, value `true` | everything else |
| `key_tombstone` | `key_tombstone` | `entity_kind/type_id/key_num/k` | `at` |
| `record_source` | `record_source` | graph identity | `imported_at` |
| `journal` | `journal` (all partitions) | `seq` | `at`, `xid` |

The object row is canonical (ADR-002); the key, reservation and tombstone sections are dumped because key
identity is part of the logical state, and the journal because per-property history is (CONTRACT-002).

## Tables not dumped

Every other table in the `truss` schema is left out, for one of these reasons:

- **Installation identity and secrets.** `catalog_runtime_installation`, `installation_marker`,
  `installation_archive`, `reader_catalog_validator_secret`, `runtime_initialization_custody`,
  `source_epoch_current`, `source_epoch_registry`. They differ between any two installs by construction.
- **Request, receipt and execution custody.** `catalog_registration_request`, `catalog_unchanged_request`,
  `catalog_acceptance_report`, `request_receipt`, `request_receipt_route_guard` and every `runtime_*` table.
  They hold transaction ids, role oids, captured request bytes and the engine's intermediate plans, which are
  how a path did the work rather than what it stored.
- **Derived guards and operating state.** `key_bucket_guard`, `edge_limit`, `graph_copy_item`,
  `graph_copy_state`, `graph_bulk_load`. They are recomputable from the dumped sections or describe a running
  operation.

A table added to the layout is outside the dump until this contract and the SQL list it.

## Text carriers

ADR-001 forbids holding stored integers in a JSON number, so the dump never emits one.

- `smallint`, `integer` and `bigint` columns, and `integer[]` elements, are decimal strings.
- `boolean` is a JSON boolean. SQL `NULL` is JSON `null`, and the member is always present.
- `text` and `character` are JSON strings.
- `bytea` is lowercase hexadecimal.
- `jsonb` columns are carried as stored. Stored values already use the exact carriers of ADR-006.
- Timestamps, `xid8`, `oid` and `uuid` columns are never dumped.

## Normalisation

- **Graph identity.** Objects and edges share one id sequence, and two writers may allocate ids in different
  orders. The dump replaces every object or edge id with a graph identity built from business identity:
  - an object of a type with a live primary key is `o/<type_id>/<key_num>/<hex of its key bytes>`;
  - an object of a type without one is `o/<type_id>#<n>`, where `n` is its 1-based rank by id within that type;
  - an edge is `e/<rel_type_id>/<source identity>/<target identity>#<n>`, where `n` is its 1-based rank by id
    among edges of that association with the same endpoints;
  - an id that is in the journal but no longer live is `gone/<entity_kind>#<n>`, its rank by id among such ids.

  This applies to `object.id`, `object.root_id`, `edge.id`, `edge.source_id`, `edge.target_id`,
  `object_key`, `key_tombstone.entity_id`, `record_source.entity_id`, `journal.entity_id` and the ids inside
  journal envelopes. A key change renames the object and every edge on it, including in earlier journal rows,
  because the identity is evaluated when the dump runs. Ranks (`#<n>`) still shift when a keyless object, a
  parallel edge or a deleted entity with a lower id is added or removed; only keyed objects and edges between
  them are free of that.
- **Catalog ids are not normalised.** `type_id`, `prop_id`, `rel_type_id` and `key_num` are visible through the
  interfaces, so two paths that assign them differently must produce different dumps. They are deterministic
  because acceptance derives them from the stored rows and the document, not from a sequence: a new type id is
  the current `max(type_id)` plus its rank in `(documentId, moduleId, elementId)` order, and properties and
  relationships follow the same rule (`truss.catalog_expected_records` in `_catalog_runtime/plan.sql`, with the
  offsets read in `_catalog_runtime/runtime.sql`). A rolled-back accept therefore leaves no trace; `prove.py` checks this.
- **Journal order.** `journal.seq` is replaced by its 1-based rank in ascending `seq`.
- **Journal envelopes.** An `old_value`, `new_value` or `origin` that is an exact-bytes envelope (an object
  with `bytesBase64`) loses `bytesBase64`. Its exact bytes stay represented by `bytesSha256`, which becomes
  the SHA-256 of the exact bytes with the value of each member named in `bytesMasked` (`seq`, `xid`,
  `sourceEpoch`, `createdAt`, `updatedAt`, `orderedEventDigest`, and every `"id"` holding digits) replaced in
  place by the empty string. Everything else (key order, whitespace, number text, duplicate keys) is hashed as
  stored, so two writers that store different bytes dump differently (ADR-005, ADR-006, ADR-007). An envelope
  with none of those members, such as `origin`, keeps its stored hash. The stored hash itself cannot be kept for
  events: it covers the source epoch, a random UUID per install. The envelope also gains `decoded`, the bytes
  parsed as JSON, with these changes:
  - the members `seq`, `xid` and `sourceEpoch` and `mutationGroup.orderedEventDigest` are removed;
  - `createdAt` and `updatedAt` are removed from `before` and `after`;
  - the `id` of `identity`, of `before` and `after`'s `identity`, `source` and `target`, and of their
    `ownership.root` is replaced by its graph identity.
  Any other journal value is carried as stored.
- **Key namespaces.** `object_key_bucket.namespace_bytes` carries the installation id and source epoch, so only
  the key bytes, type id and key number are dumped.

## Proof

`fixtures/truss-db/dump/prove.py <quickstart.py> <dir-a> <dir-b> <dir-c>` builds three new stores in
parallel and requires:

- **Two independent installs agree.** The quickstart runs into `dir-a` and `dir-b`. Both dumps equal the
  committed expected dump, `fixtures/truss-db/dump/quickstart.expected.json`. Regenerate that file with
  `--write-expected`; do not edit it by hand.
- **A rolled-back accept leaves no trace.** `dir-c` is installed, accepts the quickstart catalog in a
  transaction that is rolled back, then accepts it again. Its catalog sections equal those of `dir-a`.
- **One value changed through the public API shows up in the dump.** In `dir-b`, the person role applies an
  `UpdateObject` group that sets the title of the note `second` to `changed`. Only the sections `object`,
  `edge`, `object_key`, `object_key_reservation`, `key_tombstone` and `journal` may differ, and `journal`
  must. Exactly one object identity is replaced by one whose title is `changed` at version `2`. The journal
  gains entries for that object (observed: `update` and `metadata`), whose decoded `after` carries the new
  title. Because the title is the key, the object and its edge are renamed and a key reservation is added.
- **Roles.** The changed store is dumped again as a `pg_read_all_data` member (identical) and as the module
  reader role `demo_reader` (refused with `42501`).

The `quickstart` job in CI runs it on Linux.

The comparison in `prove.py` (`leaves` and `differences`) is interim. ADR-015 D6 puts the one comparison
function in UMF (`fixtures/compare`, run by UMF's database harness), and
[CONTRACT-015](CONTRACT-015-host-interface.md)'s parity scope compares dumps through it. When the
database-fixture plumbing (R8) lands, the expected dump becomes the `result` of fixture cases and `prove.py`'s
own comparison is removed.

## Not covered yet

- Fixture cases that observe the dump as their last statement need R8. Until it merges the dump is exercised
  only by `prove.py`.
- **Unproven normalisation.** The quickstart catalog has no imports, retained data, owned records, keyless
  types, parallel edges, edge properties, tombstones, retired definitions or deletes. The rules above for
  `record_source`, `retained`, `root_id`, `#<n>` ranks, edge `props`, `key_tombstone`, retired catalog rows,
  `before` images and `gone/` identities are specified but unproven until a richer scenario runs.
- The roles are checked against the quickstart's grants only. Other installation policies are unproven.
