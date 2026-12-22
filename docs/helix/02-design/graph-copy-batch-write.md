# Bounded graph writes for copy stores

**Status** Approved implementation and qualification scope from `origin/main` at
`a2adb559`. The first load may become visible batch by batch. The 1,200 MB first-start
limit applies to Truss and its PostgreSQL server-side work at 25,000 and 100,000 documents;
the full browser copy at those sizes is later work. Other defaults below remain in force.

## Request and result

Add `graph.apply_batch` to [CONTRACT-016](contracts/CONTRACT-016-graph-interface.md)
and expose it through the embedded Go host in [ADR-013](adr/ADR-013-embedded-go-library.md).
Replace requires every scope and caps the complete request at 16,777,216 bytes.
At 1,800 bytes of values per document, 25,000 and 100,000 documents carry 45 MB
and 180 MB respectively before the keys, envelopes and 150,000 or 600,000 links.
The same batch operation should handle an import and a one-key edit.

`truss.graph_apply_batch(original_batch bytea, expected_release text, expected_digest text)
RETURNS bytea` accepts a closed UTF-8 JSON object with the following members. Entries shown
symbolically below reuse the exact cells, qualified types and keys from Replace. All four
arrays are required and the request must contain at least one entry.

```text
interfaceVersion: "truss-graph-apply-batch/0.1.0"
putNodes:         [{type, key, values}]
putLinks:         [{type, key, source, target, values}]
deleteNodes:      [{type, key}]
deleteLinks:      [{type, key}]
```

The batch describes the final disposition of its named keys. There is no ordering between
entries and no scope inventory. A node gets its scope from its key and a link gets its scope
from its source. Puts replace declared values. Omitting a field makes it absent and an
explicit null stays null. A change to a node key is a delete plus a put. A link can change
ends and keep its identity. Each unmentioned key stays as it was. For the proposed retry
semantics, deleting an absent or already deleted key counts as unchanged and creates no
tombstone for a previously unknown key.

Success returns `{"outcome":"applied","created":"…","changed":"…","deleted":"…","unchanged":"…"}`.
Each link counts once. Reuse Replace's item text and canonical-key rules, including the spelling
retained in a tombstone. Exact no-ops preserve item, version and item xid. A real delete
records a tombstone and advances the stored version. A resurrected key gets new physical
IDs and version 1. Counts describe this execution. Replaying a committed batch with no
intervening edits yields unchanged entries. After an ambiguous commit and possible intervening
edits, the caller must reconcile against the source before retrying.

## Checks and commit

Stop at the first failing stage. Keep all refusal paths before the write guard opens.

1. Verify the person invocation, pinned release and digest, copy-store mode,
   READ COMMITTED and `fsync=on`. Reject requests above **2 MiB** before parsing.
   Try the same advisory transaction lock as Replace and ResetPositions, returning
   `busy` on contention. Lock `schema_head` for share and then the copy-state row
   without waiting. Refuse `second_write` for a batch after either successful writer
   in the same transaction, including after a no-op. Preserve Replace's existing
   `second_replace` code when Replace is the second call. Require the writer grant
   for every write module and the reader grant for value-only modules, just as Replace does.
2. Check closed JSON with unique member names and exact cells, reject bare numbers,
   and enforce **2,048 total operations** across the four arrays. Validate qualified
   types, keys, endpoint types and values against the pinned catalog. Reuse Replace's
   cell canonicalization, key derivation and key-size rules. Refuse `invalid` for
   catalog violations and `duplicate` for any repeated `(kind, type_id, key_bytes)`,
   including a put and delete of the same canonical key.
3. Match each named key and each endpoint of a link put against the stored item
   index. Confirm full key bytes after a hash match, including among incoming items,
   and raise `55000` on a collision as Replace does. Compute final keys, bind ends to
   existing IDs or planned node inserts, and compute changes and versions.
   A link put may bind to a node put in this batch or a stored live node that the batch
   leaves live. Check all link puts first. Refuse `missing_end` if either end is
   absent, tombstoned without a put, or deleted in this batch. Only if all link puts
   pass, refuse `has_edges` if a node delete would leave any incident link alive,
   including one from another scope. Look for surviving incident
   rows using the endpoint indexes and the planned link deletes and moves. The caller
   names those link changes explicitly.
4. Check final multiplicity for every relevant side of a new node, and for the
   surviving old and new endpoints of changed links where counts may change. Include
   existing untouched links. For each affected `(node, relationship, side)`, subtract
   removed or moved-away ends from the committed degree and add new or moved-in ends.
   Follow `runtime_graph_validate_object_qualified`. Outgoing counts use target
   bounds, incoming counts use source bounds, parallel links
   count separately and a self-loop counts once on each side. Check new nodes even
   when no link mentions them. Refuse `multiplicity` on a violated bound. For
   indexed counts, skip sides with zero minimum and no maximum. Use threshold
   probes adjusted for the planned delta so a lower-bound witness or upper-bound
   overflow can end the scan. Cap candidate rows across incident and degree checks
   at **65,536 per batch**, and meter affected node/relationship sides against the same
   budget even when their probes find zero rows. Return `work_limit` if a verdict
   needs more. A single high-degree operation can hit this limit.
5. Render the final Changes item, including retained end spellings and final version,
   and enforce **1,048,576 UTF-8 bytes per item** on the exact stored text, including
   tombstones. The input limit caps submitted bytes. Stored endpoint spellings
   and old bodies can be much larger than their references, so keep row IDs,
   input indices and fixed-size key hashes in the plan. Compare full keys on
   hash matches without accumulating copies. Fetch old bodies and resolve retained spellings,
   canonicalize, render and compare at most one batch of rendered items at a time:
   the check renders and measures one item at a time and keeps none, and the write
   renders the items of one phase as one set, so memory is bounded by one batch and
   no longer by one item. Re-render checked items once on write under the same writer
   lock, writing and verifying each phase's copy items as one set with its rows.
   Measured peak backend memory at the maximum batch, 2,048 puts in a 2,082,929-byte
   request, is 141 MB against 70 MB one item at a time; a connection starts at 14 MB.
   Cache key codec metadata only within one batch. Use `too_large` for byte and operation
   limits. These numerical batch limits are qualification targets, pending measurement.

Malformed wire input raises `22023`. Use Replace's authorization and busy mappings.
Expected refusals return a reason and at most 100 diagnostic entries in array order,
with up to five sorted field names each. Use array plus zero-based index to identify
input entries. Multiplicity can name an untouched endpoint affected by a link
deletion or move, so report the submitted operations that touched it, plus side and
qualified relationship when they fit. Cap diagnostics at 64 KiB UTF-8 and signal
truncation. The result never needs to copy an old item or enumerate all its edges.

After checks, turn `synchronous_commit` on and open the guard. Write new nodes and keys
before link puts. Delete named link rows before their association objects, apply link
puts and moves, then delete nodes, writing each `graph_copy_item` row with its graph
rows. Reconstruct
and compare each changed live item with its object, key row and edge as applicable,
keeping the comparison's written join order so that with stale planner statistics a
reordered plan cannot scan whole tables per item.
Check deleted physical rows are absent and that the xid-indexed copy-item delta and
actual DML row identities and counts match the plan. Use targeted indexed lookups and
the invariant established by installation and maintained by both guarded writers.
Replace's full-table count comparison would make the cost of each batch grow with the
whole graph. No journal, attempt, reservation or limit-marker rows are needed. Close
the guard before returning. A post-guard error rolls back the full operation through
the Weft host savepoint, including writer state and any tombstones. The caller keeps
`synchronous_commit` on through commit. A successful return before commit is provisional.

Add `person_graph_apply_batch` in write mode, grant the underlying entry to the module
writer roles, and include it in the copy-store closure check with its implicit trigger
paths. Use a Weft compile/check pair with one explicit SQL call and bounded result.
Register it in the release's host operation surface and keep the existing fixed-body
checks for Changes. Ordinary stores refuse it. Keep all existing restrictions on direct
DML, SQL helpers, legacy group writes and the copy-store history and feed. Qualify and
re-pin affected installed definitions before exposing the Go method.

## Replace, readers and positions

Use the same lock for Replace, ApplyBatch and ResetPositions. Give the guard a
`write_xid` column for the most recent successful copy operation's top-level xid,
also used while the guard is open. Change `runtime_graph_replace_check` in
`graph-replace.sql` to compare `state.write_xid` with
`pg_current_xact_id_if_assigned()` for `second_replace`. ApplyBatch uses the same
comparison for `second_write`. Keep the existing physical column
`last_replace_xid` as a durable high-water mark of **both** writers. On entry set
`writing=true`, set `write_xid` to the current xid and set the high-water mark to
the greater of its old value and the current xid. On exit clear `writing`. The
guard must check these exact state transitions. Only guarded DML carrying the
current `write_xid` may write the graph. A stale flag from an older transaction
cannot authorize a write. The high-water mark is null until the first successful
copy write and includes an accepted no-op, which freezes the catalog just like an
empty Replace. Reset changes only the epoch. If the registrar resets in a successful
writer's transaction, the new epoch and graph take effect on the same commit. Keep
the local clean-restart proof against the high-water mark. A new release needs an admission check that rejects a
runtime missing the wrapper or new guard. A rebuilt generation has its own
installation/epoch and requires a full copy.

The existing snapshot position calculation stays
`min(snapshot xmin, durable high-water xid + 1)`, inclusive on the next read.
A caller-owned transaction may have acquired its xid before acquiring the writer
lock. If it writes after a higher-xid transaction committed, `snapshot xmin`
keeps earlier readers at or below its outstanding xid. Using the maximum committed
writer xid for the durable cap keeps positions from regressing when the older
transaction commits. Each changed item carries its actual writer xid. A consumer
may see duplicates across answers or skip intermediate lives of a key, as today.
Neither writer issues or accepts a Changes position. Replace still requires every
live scope to be represented or named for removal, including scopes introduced by
batches. A later admitted Replace may delete or overwrite earlier batch work if its
complete set says so. Locking serializes commits and supplies no source freshness
check. The importer must coordinate its source scan and incremental writers.

Each batch commits independently. A statement snapshot of the primary graph can
see earlier committed batches while a later batch is in flight. The writer's own
current-state reads can see its validated uncommitted batch. READ COMMITTED places
no single-snapshot guarantee across separate reads. Changes still requires a
transaction without an assigned xid and returns `not_ready` before the first
successful copy-write commit. From that commit it can return a complete snapshot
of a partially loaded graph and an ordinary resumable position. A snapshot taken
before a batch commits cannot expose that batch. A browser makes only a complete
answer visible after applying it and saving the final position. The importer owns
the separate source-completion signal.

For catalogs with zero relationship minima, stream nodes first and then links
with both ends known. The source can be scanned twice or spooled to disk. For
positive minima, load nodes together with the links and endpoint nodes needed to
make each commit valid. A required connected set can exceed the batch bounds and
have no valid import order under this proposal. A later link cannot satisfy a
minimum for an earlier commit, and the importer must surface a refusal. For
removals, remove or move incident links before their node, or do both in one
batch if a separate link deletion would break a surviving endpoint's minimum.

## Go API and bounded resource use

```go
type Batch struct {
    PutNodes    []Node
    PutLinks    []Link
    DeleteNodes []Ref
    DeleteLinks []LinkRef
}

type BatchResult struct {
    Created, Changed, Deleted, Unchanged int
}

func (g *Graph) ApplyBatch(ctx context.Context, tx pgx.Tx, batch Batch) (*BatchResult, error)
```

Reuse `Graph`, exact `Value` and the existing references. Ignore input versions as
Replace does. Provide a typed `BatchError` with reason, bounded diagnostics and a
truncation flag. Preserve the existing host error and unusable-transaction
handling for authorization, SQL errors and cancellation. Expose the hard byte and
operation limits. Check count before allocating request structures and enforce
bytes while encoding, including bounds on single inputs before making escaped
copies. SQL enforces the bounds independently. There is no implicit commit,
cross-batch buffering or automatic retry. The importer opens one short transaction
per batch, commits, then advances its source checkpoint and releases that batch.
Start at **512 KiB encoded** and **1,000 operations**, whichever limit comes first,
with a singleton up to the hard limit. On a safely splittable byte or work refusal,
split and retry from the same source checkpoint in a fresh transaction.

For the first-start workflow, keep one in-flight writer batch. Start the browser's
full sync after the last import commit to avoid copying successive intermediate
graphs and stacking peak work. Stream one Changes answer with backpressure through
Go and into disk-backed browser storage. Keep about 256 KiB per browser apply call
with room for a solo 1 MiB item and its wire/checking overhead; publish only after
the trailer and durable local finish. Use bounded queries for display. The example's
current `read` accumulates every document and its adjacency in a JS map and is not
the display path to qualify at these sizes. Include browser storage and transaction
memory in a later full browser qualification. If the current PGlite backend or one-transaction apply
grows with graph size, the browser qualification path is a disk-backed unpublished
generation with bounded local transactions and a durable pointer and position
switch after the trailer. Changes still uses one primary snapshot and returns one
position. The owner chooses below whether browser qualification gates the release.

Verify the native Changes plan spills ordered work and does not accumulate all
part aggregates in memory, using disk-backed temporary storage. Bound PostgreSQL
work memory and query concurrency in the measured configuration. Include Weft's
actual live and retained linear memory and Go transport copies in the server-side
process totals. The browser process tree and storage remain unmeasured until the
later full browser qualification. Treat the batch and part limits as bounds on
individual work, with the combined **1,200 MB** server-side limit decided by the
first-start run.

## Verification and release measurement

| Area | Required coverage |
|---|---|
| Wire and identity | Exact cell values, qualified and composite keys, retained spelling across writers and resurrection, canonical duplicates across arrays, malformed and oversized input, byte/count/work boundaries, worst-case escaped diagnostics and exact-size Changes items |
| Final graph | Omitted keys, other scopes and absent values; same-batch and prior-batch ends; missing, deleted and wrong-type ends; simultaneous missing-end and surviving incident-link failures return `missing_end`; cross-scope incident links; parallel links, self-loops, old/new endpoints on moves, minima and maxima across batches, valid simultaneous swaps at a maximum, positive minimum with no valid split |
| Atomicity and admission | Fault after each DML phase and during final comparison; savepoint reuse and rollback; cancellation; no-op and replay; denied rights including a nested value owner; ordinary stores; direct and other routine writes; guard and closure mutations; every ordering of two copy writes in a transaction; concurrent Replace, ApplyBatch, reset and catalog acceptance |
| Visibility and recovery | Pause before commit and after one first-load commit, then resume Changes through later commits in both writer orders; compare with a fresh full copy and key/neighbor reads; let a preassigned lower-xid transaction write after a higher xid commits, and verify that a second write in the lower-xid transaction is refused even though the high-water mark names the other transaction; held xmin and inclusive resume; clean restart, crash, reset and rebuilt-generation behavior; stop the importer or browser midstream and resume from the last durable checkpoint |
| Storage and cost | Inject a missing or extra DML row and verify rollback. Inspect plans on empty and populated stores for indexed validation, bounded neighbor probes and no per-batch whole-graph verification. Compare final copy, versions where comparable and tombstones against reference data, including after a mixed edit near the end of each run. |

Run a cold first start at **25,000 nodes plus 150,000 links** and **100,000 nodes
plus 600,000 links**. Generate deterministic, mostly incompressible 1,800-byte
document values, named scopes and six distinct outgoing link keys per document,
with cross-scope targets and a skewed high-degree case. Send the source incrementally
and verify counts, sampled exact values and a digest of the final primary graph and
browser copy against the fixture. Also run a warm resume, a ten-item mixed refresh
and a separate stress run with a maximum-size item and Weft cancellation. Test
publication, timeout and retry behavior with the real Chromium/PGlite client.

On quiet Linux amd64, use a release-equivalent external Go consumer with cgo
disabled, the private PostgreSQL Unix socket, disk-backed database/temp/browser
storage and the same accounting as ADR-013. Record versions and settings including
batch limits, Weft caps, shared buffers, work memory, browser storage and renderer
flags. Repeat each cold case at least three times. Sample simultaneous process-tree
PSS at 100 ms or faster, from cold open until browser persistence and the first
bounded render finish. Sum Go, all native PostgreSQL processes and all Chromium
processes at each sample, counting each Weft instance within its host. Use decimal
MB. Record per-process peaks and timestamps as well. Report elapsed open, import,
full Changes first byte and completion, browser persistence and first render,
batch count and throughput, p50/p95 batch latency, wire bytes, WAL and temp disk
high-water, warm memory and refresh time. Run the end-to-end profile and a
separate native-only profile at both sizes so either release criterion below can
be evaluated. The ADR-013 release trial peaked at **954.6 MB simultaneous PSS**
with just 1,900 items and a full browser copy. There are no measured results at the
two proposed sizes.

## Proposed defaults for the first release

- Enforce positive minima at each commit. Require a sequence of valid bounded
  batches and refuse a required component that cannot be loaded within those bounds.
- Use convergent replay. Absent deletes count as unchanged. Omit exact receipts
  and freshness preconditions. The caller coordinates Replace and incremental writers.
- Require the same whole-catalog writer and value-reader grants as Replace.
- Qualify fresh or rebuilt local generations. Rebuilding requires a fresh browser
  copy, and the first release includes no in-place upgrade or position carryover.

## Owner decisions

1. A first load may become visible batch by batch, as proposed. Store-wide atomic
   publication remains a separate design.
2. The **1,200 MB** gate applies to Truss and PostgreSQL server-side work during
   first loads at 25,000 and 100,000 documents. The full browser copy at those sizes
   is later work and is not part of this qualification.
3. Enforce positive minima at each commit; refuse a required component that cannot
   be loaded in a sequence of valid bounded batches.
4. Use convergent replay; absent deletes count as unchanged. Omit receipts and
   freshness preconditions; the caller coordinates Replace and incremental writers.
5. Require the same whole-catalog writer and value-reader grants as Replace.
6. Qualify fresh or rebuilt local generations. Rebuilding requires a fresh browser
   copy; no in-place upgrade or position carryover is included.
