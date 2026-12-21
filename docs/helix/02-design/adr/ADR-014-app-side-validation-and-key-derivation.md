---
ddx:
  id: ADR-014
  type: adr
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: ADR-003
      kind: amends
    - id: ADR-002
      kind: informed_by
    - id: ADR-004
      kind: informed_by
    - id: ADR-008
      kind: informed_by
    - id: ADR-011
      kind: informed_by
    - id: ADR-013
      kind: informed_by
    - id: CONTRACT-001
      kind: informed_by
    - id: CONTRACT-003
      kind: informed_by
    - id: CONTRACT-016
      kind: informed_by
    - id: graph-bulk-load
      kind: informed_by
    - id: umf-prepared-evaluator-request
      kind: informed_by
---

# ADR-014: Validation, key derivation and rendering move to the writing host (bulk path now, end state later)

Status: proposed 2026-12-15. The owner selected Part A for the first implementation (item 124).
The Part A acceptance gate still applies. Part A2 and Part B have separate acceptance.

## Context

Writes validate property values, derive `umf-key-tuple-v1` keys and render item text in
PL/pgSQL (about 1,800 lines in `key-derivation.sql`, `containers.sql`, `temporal-profiles.sql`,
`graph-apply-batch.sql`, `graph-replace.sql`, called from 16 runtime SQL files). That is a second
implementation of UMF semantics inside Truss. The UMF native library does the same work at the
same per-document cost for one change (about 0.08 ms either way) and, once UMF exposes a prepared
evaluator, lets a loader use all cores: `graph-bulk-load.md` has the measurements. ADR-008 makes
the embedding host trusted.

ADR-003 ("Owner-directed database key derivation — 2026-10-15") puts key derivation in
PostgreSQL. Part A makes the bulk loader responsible for key encoding. Part B moves
small-change value validation and rendering. Ordinary group and import key derivation
continues under ADR-003. Update the affected contracts when landing each part.

| Document | What changes |
|---|---|
| ADR-003, "Owner-directed database key derivation — 2026-10-15" | Add a pointer to the bulk-loader exception in Part A |
| CONTRACT-001, "Database-owned portable-key realization" (line 36) | Document that bulk loads supply key tuples and that PostgreSQL derives keys for ordinary groups, imports, lookups, backfill and rebind |
| `architecture.md:154`, "Database-owned key derivation" | Scope the host tuple-byte rule and the Python encoder and dependency statement to ordinary runtime calls. Document the native bulk loader |
| `groups.sql:494`, `imports.sql:104`, `operations.sql:751` in the installed runtime | Keep the three `client key encoding is no longer accepted` refusals for ordinary group, import and object-update key inputs. The bulk COPY path supplies key bytes through its own interface |
| CONTRACT-003 (selected key execution support, around line 213) | Key execution support gains the loader as a second realization with its own qualification |
| CONTRACT-016 | Part A: the writer opens the guard for a bulk load of an empty graph (still its own xid). Part A2 only: a bulk-load state row, a writer state that readers check |
| CONTRACT-006 (feed) | Items of a bulk load share one xid and appear at its commit (Part A); live-mode visibility only under Part A2 |
| ADR-004 | The loader reads and digest-checks the stored document (see Part A, item 3) |

## Part A: the bulk path (accept now)

1. **Scope: a verified-empty graph only.** Step 1 of a load, inside its transaction, checks that the
   five written tables are empty and that no key reservation exists; otherwise it refuses with a named
   error. The Replace contract is not a bulk-load target (no shadow set, no swap).
2. **One transaction, one connection.** The host takes the writer lock with
   `pg_try_advisory_xact_lock` on the existing graph writer key. Commit and rollback release it.
   The loader validates, derives keys and renders rows with the pinned UMF native library.
   The host sends them over `COPY FROM STDIN` on that connection (no server-side file, so no superuser or shared filesystem is
   needed). Inside that transaction: `copy_begin`, drop the indexes and constraints of the five tables,
   COPY, `SET CONSTRAINTS ALL IMMEDIATE`, rebuild, `copy_end`, commit. The guard triggers stay enabled
   (they accept the writer's own transaction). DDL is transactional, so any failure or crash rolls back
   to the empty graph: **no load-state table, no new database routines, no recovery code.** Readers of
   the five tables block on the `ACCESS EXCLUSIVE` locks to commit and see the full graph after it (measured); the
   feed sees nothing before commit, so no read-routine change and no live-mode feed test is needed.
   The performance target is 10 s for the complete 100,000-document corpus with three links per
   document (400,498 records). Both modes exceed it in the shipped profile trials. See the link-corpus
   measurements in [graph-bulk-load.md](../graph-bulk-load.md).
3. **The loader reads the stored document and checks it.** It reads the accepted UMF source from
   `schema_doc`, verifies its digest against the catalog record (ADR-004), and refuses if it differs. It
   does not take key namespace bytes from the database unchecked: at begin it derives one canary key per
   type with UMF and with the in-database function and refuses on any difference.
4. **Version pin.** The installation marker records the UMF library commit the release was qualified
   against; the loader refuses a different linked version with the named error `LOADER_UMF_SKEW`.
5. **NUL.** The loader refuses any string containing U+0000 before doing any work
   (`LOADER_NUL_REFUSED`): UMF accepts it and PostgreSQL cannot store it.
   The shipped loader renders scalar cells only while Part A stays experimental: collections refuse
   every present cell with LOADER_CELL_FAMILY_UNSUPPORTED, temporal values fail UMF record evaluation
   before any cell renders, and ApplyBatch still accepts both families.
6. **Multiplicity.** After the write surface is rebuilt and before `copy_end`, the driver runs one
   grouped count of edge rows per endpoint node against every installed relationship's bounds --
   outgoing edges bounded by the target multiplicity, incoming edges by the source one, the same
   orientation Replace and ApplyBatch use -- and refuses a violating load with the named error
   `BULK_MULTIPLICITY`, rolling the whole load back to the empty graph.

**Acceptance gate for Part A (slice S1):** a differential corpus covering all value families, facets,
collections, integer, decimal, timestamp, date, binary, array and map values and non-string key components,
NUL included, in which UMF's evaluator and the in-database PL/pgSQL agree on every case (valid, refused,
and with what), and the loader's rows equal the `ApplyBatch` rows. Until it passes the bulk path is
experimental and this ADR is not in force.

## Part A2: the fast mode (optional, separate acceptance)

Parallel COPY sessions are other transactions, which the guard refuses, so the fast mode disables the guard
triggers between a begin and an end. This mode needs separate approval after the shipped-profile benchmark
quantifies the remaining gap:

- **Objects**, in the fixed layout (CONTRACT-001's table set) and the closure check: `truss.graph_bulk_load` (state `loading | loaded | failed`,
  owner pid, xid, recorded trigger states, started) and three `SECURITY DEFINER` routines,
  `runtime_graph_bulk_begin`, `_end`, `_abort`, owned by the installing role and executable only by the graph writer role.
- **`begin`** runs in one committed transaction: take the writer lock, verify emptiness, record the row, disable the guard triggers and
  drop the indexes and the two external foreign keys. A crash before its commit changes nothing; a crash after it leaves a
  `loading` row. **`abort`** (called by the loader on failure and by the next writer start when it finds `loading` with no live
  owner) drains admitted workers, truncates the five tables, restores indexes, constraints and the recorded trigger states and sets
  `failed`. **`end`** drains admitted workers, verifies that every committed item carries the reserved publishing xid,
  rebuilds, restores triggers, calls `copy_begin` and `copy_end`, and sets `loaded`.
- **Worker admission and publication** require READ COMMITTED. Workers check their generation before and after acquiring the
  shared transaction barrier. Begin, end and abort take that barrier exclusively after the writer and ownership locks and hold
  it through commit. Begin drains admitted readers before changing the write surface. A gated READ COMMITTED reader holds the
  shared barrier until its transaction ends and checks the state after acquisition, including after a wait behind begin.
- **Readers.** Keyed lookups, edge-by-key reads and incident-edge scans refuse with `BULK_READ_BUSY` while state is `loading`.
  Feed, history and Changes reads are still ungated and are deferred to F3f and F3v.

## Part B: the end state (direction; separate acceptance)

Move the small-change path out of the database, then remove the in-database **value validation
and rendering** routines (`runtime_graph_batch_values`, `valid_authored_object_cell`,
`canonical_authored_object_cell`, `valid_property_value`, `valid_scalar_property` and their
callers). It happens only when all gates hold:

- G1 the audit (below) exists, passes its injected-defect suite and has run clean on the
  differential corpus;
- G2 UMF has released the prepared evaluator, and every supported host can call the UMF
  library (the Go host needs a binding);
- G3 the differential gate (S1) runs in CI against both paths;
- G4 the small-change cost measured at that time is not worse than 0.08 ms per document.

**Key lookups, key-backfill, rebind, imports and ordinary groups keep database-owned key derivation.**
Operations that depend on final values after alias or update resolution derive keys within the
database transaction. Until a separate ADR chooses
a design (or keeps the functions), `derive_catalog_key_tuple`, the `umf_key_*` chain and
`runtime_graph_replace_key` stay and are not removed. Part B's removal list therefore excludes
them, and the loader's derived keys are held equal to the database's by the standing
differential test for as long as both exist. The migration plan for Part B: (1) S1 and the
audit; (2) bulk path app-side (Part A); (3) per-host small-change path moves, one routine file
per release; (4) value and render routines removed with their closure hashes regenerated and
the installation manifest and migrations updated; (5) the key-derivation question, separately.

## The audit gate (G1)

An on-demand check that re-reads stored rows and checks them against the contract. Weft integration
follows the loader. The synchronous load does the required PostgreSQL constraint work. The repeat
comparison against database validation is optional and runs outside the timed load. Before the audit gates
Part B, it must check the counts against the loader's receipt, detect orphans (edges without
endpoints, buckets without objects, guard rows without buckets), check every column the loader
writes, recompute key tuples, compare properties with the item and verify link ends.
Since A1s the audit also carries a structural half: `truss._bulk_load_audit_storage`
projects bounded normalized facts of the whole physical store -- per-table counts, duplicate
key groups, all ten companion anti-joins in both directions, guard digest hashes, the columns
the loader writes, key spellings and edge end types -- and hands the document to Weft's
`check_storage_facts`, which evaluates the invariants over those facts and returns the
findings (`weft-storage-facts/0.1`). Backend-specific SQL stays
at the Python adapter boundary; the checker stays generic and pure. Structural checks always
run in full regardless of the record page limit, and no stored payload is ever quoted.
The suite in `scripts/measure-bulk-load/audit-inject.sh` injects eleven defects (deleted rows in each table, a duplicate, swapped edge
targets and swapped ids, a wrong guard hash, a changed item value); each was caught by at least one of the two halves (SQL checks, Rust check)
and by different ones. The same eleven run natively in
`test_bulk_load_audit_native.py::test_audit_storage_defects` through the working injection
recipe -- disabling the `ENABLE ALWAYS` copy-guard triggers around each statement, because
`session_replication_role = replica` alone does not bypass them. Verification status
against the Weft pin: CI installs the wheel's `query` extra, which pins
`umf-weft==0.4.63` -- the first published distribution carrying both the
`prepare_record_audit_json` and the `check_storage_facts` bridge -- so a configured run
of this audit against that pin passes its bridge gate, and the fast-subset job skips
these native gates through `TRUSS_ALLOW_SKIP_DIFFERENTIAL=1` (that job has neither
cargo nor a UMF checkout). The audit was verified locally against the candidate
0.4.62 wheel before the pin moved. What the structural half
cannot see is reported, not hidden: missing companions refuse the record-side read before any
report renders; a consistent permutation of generated ids preserves every structural invariant
(whole-store dump comparison is the separate A2 gate); tampered payload text stays outside the
bounded projection; and the edge defects are degenerate on the relation-free fixture corpus.
Before G1 passes a second author adds defects of their own. It does not catch a
bug common to UMF's evaluator and the audit (both use UMF) or deleted rows when no receipt
count exists -- without a receipt the report states `receiptCoverage='absent'` and cannot
verify whole-record removal, though companion failures still surface as findings. Cost is the dump plus the check (measured 16.2 to 17.3 s end to end on 8 threads for
400,498 records: dump, SQL checks and the Rust check); a sample is a spot check.

## Alternatives

- Keep PL/pgSQL for bulk: 20 to 30 s with links and a second semantics owner.
- A PostgreSQL extension calling UMF: not deployable on managed servers (ADR-012).
- Client validation without an audit or a differential gate: rejected.

## Consequences

One owner of validation (UMF) on the bulk path. Non-host writers get no write-time refusal for
bulk-loaded rows; the audit finds them later. Hosts need the UMF library; the Python wheel
ships the loader and CI needs the UMF dependency.

## Risks

- Divergence between loader and database output while both exist (mitigated by S1).
- UMF's prepared evaluator is unreleased: the loader can run on the public API at 5.8 ms per
  record until then, far too slow, so Part A waits for it.
- Part A2 adds crash recovery code (`abort`) that runs against production tables.

## Validation

- **Part A:** S1 differential gate, rollback at every phase with the graph and layout restored,
  writer-lock release, readers seeing the complete graph at commit, installed writer closure check,
  and `quickstart.py`.
- **Part A2:** `begin`, `end` and `abort` crash and takeover tests, reader refusal during the load,
  live-mode feed tests and regenerated closure evidence.
- **Part B:** audit defect suite and gates G1–G4, parity for migrated routines and regenerated
  closure evidence where routines change.

## References

ADR-002, ADR-003, ADR-004, ADR-008, ADR-011, ADR-012, ADR-013, CONTRACT-001, CONTRACT-003,
CONTRACT-006, CONTRACT-016, `graph-bulk-load.md`, `umf-prepared-evaluator-request.md`.
