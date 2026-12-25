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
- It runs as the installation owner, or as any role that can read every dumped table. A fixture case puts it
  last and compares it with the `result` oracle of UMF's database harness (one column of one row, compared as
  a JSON value).
- The top-level object has `profile` set to `truss-canonical-dump/0.1` and one member per dumped section. Each
  section is an array of row objects, `[]` when the table is empty.

## Dumped sections

Each row is ordered by the key below. "Graph ordinal" is defined under normalisation.

| Section | Table | Order | Columns left out |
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
| `object` | `object` | `id` | `created_at`, `updated_at` |
| `edge` | `edge` | `id` | `created_at`, `updated_at` |
| `object_key` | `object_key_bucket` | `type_id, key_num, key_bytes` | `storage_row_id`, `namespace_bytes`, `namespace_sha256`, `key_sha256`, `original_context_bytes` |
| `object_key_reservation` | `object_key_reservation_bucket` | type id, key number, key bytes | everything except the namespace's `typeId` and `keyNumber` and the key bytes |
| `key_tombstone` | `key_tombstone` | `entity_kind, type_id, key_num, k` | `at` |
| `record_source` | `record_source` | `entity_kind, entity_id` | `imported_at` |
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

- **Graph ids.** Objects and edges share one id sequence. The dump replaces every object or edge id with its
  graph ordinal: its 1-based rank, as a decimal string, among all object and edge ids in ascending order. This
  applies to `object.id`, `object.root_id`, `edge.id`, `edge.source_id`, `edge.target_id`,
  `object_key.object_id`, `key_tombstone.entity_id`, `record_source.entity_id` and `journal.entity_id`. The
  allocation order is kept; the absolute values and the gaps are not.
- **Catalog ids are not normalised.** `type_id`, `prop_id`, `rel_type_id` and `key_num` are assigned
  deterministically by catalog acceptance and are visible through the interfaces, so two paths that assign them
  differently produce different dumps.
- **Journal order.** `journal.seq` is replaced by its 1-based rank in ascending `seq`.
- **Journal envelopes.** An `old_value`, `new_value` or `origin` that is an exact-bytes envelope (an object
  with `bytesBase64`) loses `bytesBase64` and `bytesSha256` and gains `decoded`, the envelope bytes parsed as
  JSON, with these changes:
  - the members `seq`, `xid` and `sourceEpoch` and `mutationGroup.orderedEventDigest` are removed;
  - `createdAt` and `updatedAt` are removed from `before` and `after`;
  - the `id` of `identity`, of `before` and `after`'s `identity`, `source` and `target`, and of their
    `ownership.root` is replaced by its graph ordinal.
  Any other journal value is carried as stored.
- **Key namespaces.** `object_key_bucket.namespace_bytes` carries the installation id and source epoch, so only
  the key bytes, type id and key number are dumped.

## Proof

`fixtures/truss-db/dump/prove.py <quickstart.py> <dir-a> <dir-b>` runs the quickstart into two new
directories, dumps both stores and requires no difference. It then changes one stored property value in the
second store inside a transaction it rolls back, and requires exactly one difference, at
`/object/1/props/1/text`. The `quickstart` job in CI runs it on Linux.

## Not covered yet

- Fixture cases that observe the dump as their last statement need the database-fixture plumbing (R8).
  Until it merges the dump is exercised only by `prove.py`.
- The proof uses the quickstart catalog. Imports, owned records, retired definitions, tombstones and history
  updates and deletes are not in it, so their normalisation is specified but not yet exercised.
