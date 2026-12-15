# Bulk load mode for an initial or large graph load

**Status** Design for owner review, with measurements. No SQL or Go library change comes with
it. The owner target is 100,000 documents in 10 seconds (10,000 documents per second). Today's
`ApplyBatch` import measures 258 to 308 documents per second. This mode is separate from the
small-change path of [graph-apply-batch-set-based.md](graph-apply-batch-set-based.md), which
this document leaves unchanged. Every figure is "measured on one machine on 2026-12-15" (Apple
Silicon, 24 logical cores, other users' load average 8 to 16, so expect about 20% noise). Raw
output and the scripts are in `scripts/measure-bulk-load/`.

## Short answer

10 seconds is reachable for 100,000 nodes of about 3.5 KB, on 8 or more cores. The measured
pipeline below finished in 8.1 to 9.0 seconds with a bulk-tuned server and 9.2 to 12.2 seconds
(median 10.2) with the settings the local store ships. One session takes 34 seconds. The
measured hard floor, a COPY into the real tables with ten concurrent sessions and indexes
built afterwards, is 2.3 to 3.9 seconds. Links were not measured (this corpus has none).
So 10 seconds is met on a tuned server, and is an edge, not a margin, on the shipped one.

## What was measured

Data: the 100,000 documents of `examples/go-batch-scale`, loaded through `ApplyBatch` into a
real copy store (387 s, 258 documents per second on this machine today). Its four written
tables are 380 MB of heap: `object`, `object_key_bucket`, `key_bucket_guard` and
`graph_copy_item`. They carry twelve indexes (a GIN on `props`, an expression index calling a
PL/pgSQL function per row) and per-row guard triggers. The copy store keeps no journal. The
shipped local server runs `shared_buffers=8MB`, `io_method=sync`, `wal_level=replica`.

### 1. The floor: COPY of the real rows (seconds, median of 3, one transaction unless noted)

| Scenario | Shipped settings | Bulk-tuned |
|---|---|---|
| COPY only, no indexes, logged, one session | 8.9 | 7.4 |
| same, `STORAGE EXTERNAL` on `props` and `item` (no pglz) | 8.4 | 2.4 |
| twelve indexes present during COPY, logged | 12.2 | 10.0 |
| indexes built afterwards (CREATE INDEX, ADD PRIMARY KEY), logged | 11.3 | 8.9 |
| indexes afterwards, unlogged tables | 9.2 | 8.9 |
| indexes afterwards, logged, `STORAGE EXTERNAL` | 7.9 | 4.8 |
| indexes afterwards, unlogged, `STORAGE EXTERNAL` | 4.1 | 4.0 |
| 4 sessions, one per table, indexes included (not one transaction) | 5.8 to 8.7 | n/m |
| 10 sessions (each big table split four ways), parallel index build, FKs validated | 3.6 to 3.8 | 2.3 to 3.9 |

The tables were recreated with the real columns, generated columns and index definitions,
without guard triggers or catalog foreign keys. Reading: indexes first costs about 1 second
more than building them after. Unlogged saves 0 to 2 seconds, because pglz compression of the
two 3.5 KB columns (`props` and `item`) costs 3 to 5 of the 8 to 9 seconds; unlogged data
would also be lost to a crash after publish. The bundled
server has no lz4 for TOAST. `wal_level=minimal` and a large buffer pool save 1 to 2
seconds. The floor drops only by running sessions in parallel: one session cannot reach 10 s
with pglz (7.4 to 8.9 s for the copy alone, 11.3 s with indexes).

### 2. How much per-document work can run outside the per-entry loops

There is no WASM validator. The Weft module (`hosts/go/weft.go`) compiles the operation into
a program and checks its result; it does not validate cells. Validation, key derivation and
item rendering are installed PL/pgSQL and SQL functions (UMF's), and ADR-003 forbids
reimplementing them in Go. So "N goroutines validating in WASM" is not available, and the
parallel unit is a PostgreSQL session calling the same installed functions.

| Work | 1 | 4 | 8 | 16 | 24 |
|---|---|---|---|---|---|
| Validate cells, derive key, render item text, set-based over staged documents (100,000, seconds) | 23.5 | 6.2 | 3.3 | 1.9 | 2.0 |
| Verify (`verify_rows` comparison over stored rows, seconds) | 7.5 | | 2.0 | 3.0 | |
| Weft compile only, documents per second (146 per part, no database) | 1,755 | 6,828 | 13,636 | 24,543 | 29,229 |

Validate, key and render are 0.235 ms per document in one session against 1.83 ms of
PostgreSQL time per document today, because each cell is validated once, not four times, and
there is no SPI call per entry. The output was identical to the stored item text for 99,940
of 99,980 documents (the other 40 are the 20 documents the change phase edited). The
nine-table comparison is the same query `verify_rows` runs; my range version scans
`graph_copy_item` in every session, so its scaling is worse than an index-assisted one.
Weft compile costs 0.57 ms per document and scales with cores, but a bulk path does not need
it per document: the data goes by COPY and Weft carries a few small control calls. Go request
encoding is 27 microseconds per document.

### 3. The prototype pipeline (seconds for 100,000 documents)

Stage documents by COPY, validate and render in N sessions into shadow tables, build
indexes, validate foreign keys, ANALYZE, verify, publish by renaming (`bulk-e2e.py`).

| Sessions (N) | 1 | 4 | 8 | 12 | 16 | 24 |
|---|---|---|---|---|---|---|
| Bulk-tuned server | 34.1 | 11.4 | 8.1 | 8.4 | 9.0 | 8.7 |
| Shipped settings | | | 9.2, 12.2, 10.7, 9.7 | 10.7 | 11.0 | |

At N=8 on the tuned server: stage 0.5, validate and write 4.3, indexes 0.7, foreign keys
0.3, ANALYZE 0.2, verify 2.0, publish 0.02. It wrote 423 MB of WAL and 432 MB of tables.
Rows were checked equal to the stored ones. The prototype handles nodes of one type only,
uses a placeholder xid, has no triggers or catalog foreign keys on the shadow tables, and
was not driven by a Go client (the stage step reads a server file).

**What stops it.** Past N=8 there is no gain: the machine was shared, and the remaining cost
is CPU (two pglz compressions per document, validation, rendering), 423 MB of WAL and a
verify that scans. **What would change it.** `STORAGE EXTERNAL` or lz4 saves about
2.5 s (larger tables on disk; lz4 needs a server build change). An index-assisted verify
might save 1 s. A tuned launch profile saves 1 to 2 s. Four sessions took 11.4 s.

## The mode

`graph.bulk_load` loads a complete set of nodes and links into a copy store whose graph is
empty, or as a whole-graph replacement under the Replace contract. A load into a non-empty
store that keeps other content uses `ApplyBatch` parts. Publishing by INSERT..SELECT into
the live tables instead (measured 3.6 s extra with indexes dropped, which needs an
exclusive lock) would allow this but misses 10 s on the shipped settings.

1. **Begin.** One routine in the leader's transaction takes the writer lock, locks
   `schema_head` and the copy-state row as `ApplyBatch` does, checks release, digest, copy
   mode, grants and `fsync=on`, records a load row (state `staging`, writer xid) and creates a
   shadow set with the installed definitions of the four tables, without indexes, foreign
   keys or reader grants. The leader's transaction stays open until publish.
2. **Stage.** The host copies documents into an unlogged staging table with `CopyFrom` in
   several goroutines. The 2 MiB and 2,048-operation limits do not apply. Staging is
   bounded by disk.
3. **Validate and write.** N sessions each take a range of `seq`, call the installed cell
   validators, key derivation and `runtime_graph_copy_item_text` once per document and
   insert into the shadow tables, writing the leader's xid as the item xid (unproved: the
   feed's snapshot rule must accept an xid written by another session; slice 0 tests it). Ranges are
   chunked (about 5,000 documents per statement) to bound memory. A document that fails
   validation or key derivation is collected into the refusal.
4. **Build.** Parallel CREATE INDEX and ADD PRIMARY KEY / UNIQUE for the real index set,
   then foreign keys validated, then ANALYZE. A duplicate key, or two keys with one SHA-256
   and different bytes, fails the unique build and refuses the load (`duplicate`, or the
   `55000` collision error).
5. **Verify.** The `verify_rows` comparison over the whole shadow set, split by id range
   across sessions, plus the count of items by xid against the staged count. Any mismatch
   refuses the load.
6. **Publish.** One routine in the leader's transaction opens the copy guard, swaps the
   shadow tables into the `truss` schema under the real names (re-creating the
   triggers, foreign keys, grants and generated columns the layout inventory expects),
   closes the guard and commits. Refusal at any earlier step drops the shadow set and
   commits nothing visible.

### Guarantees kept

- **Validation:** every cell, once, by the installed `valid_authored_object_cell`,
  `canonical_authored_object_cell` and `valid_property_value`. Same refusals and
  diagnostics (first 101, array order by `seq`).
- **Key derivation:** `runtime_graph_replace_key` once per node; the generated SHA-256
  columns and unique indexes enforce uniqueness and surface collisions.
- **Verification:** the stored `object`, key and item rows are rebuilt and compared with
  the checked item text for every row before publish, not a sample.
- **Crash safety:** shadow tables are logged. A crash before publish leaves a `staging` load
  row and an unreferenced shadow set, which the host drops on its next open. The publish
  transaction is the only commit that changes what readers see. Durability is one WAL flush.
- **Readers opened before the load:** the live tables are not touched until step 6. A
  reader that began earlier sees an empty graph; the swap waits for in-flight statements
  (milliseconds) and later statements see the complete graph. A feed position taken
  before the load resumes with every loaded key, as the measurement tool already proves
  for `ApplyBatch`; a bulk test must repeat the proof because all items share one xid.
- **Single writer, `second_write`, guard transitions, grants:** unchanged.

### What it relaxes, and why that is safe

- **Not atomic per part, but atomic overall.** Staging and shadow writes are committed by
  worker sessions on tables no routine reads and no role may read; only step 6 publishes.
- **No per-row guard triggers during the load.** The guard exists to stop writes outside a
  guarded writer. The shadow tables are written only by routines that check the writer
  lock, and the published tables are re-verified. The set of routines enters the ADR-011 D8
  closure check.
- **No request size limit,** one big feed transaction, and the writer lock is held for
  about 10 s, so other writers get `busy` meanwhile.
- **The checks run once** and the writes carry their output, as the set-based design does.

## Open decisions for the owner

1. **Scope:** empty graph or whole-graph replacement only (recommended), or also merge into
   a non-empty store at 3.6 s extra publish cost and an exclusive lock.
2. **Publish by swap.** It needs an installed routine that swaps table identities and
   re-creates triggers and constraints, touches the layout inventory and baseline digests,
   and passes the closure check. The alternative is publishing real tables that are
   partitioned from the start (a layout change, ADR-002) or the slower INSERT..SELECT.
3. **A bulk server profile** for the embedded host: `shared_buffers` of 512 MB or more,
   `wal_level=minimal`, `max_wal_size` of 4 GB or more, and `max_connections` for N+2
   sessions. It saves 1 to 2 seconds and is what separates 8 s from 10 s. A host-supplied
   connection controls its own.
4. **Storage:** `STORAGE EXTERNAL` on two columns saves about 2.5 s and doubles their disk
   size; an lz4 server build is the other route.
5. **Weft:** control calls (begin, validate range, build, verify, publish) need new Weft
   operations that Weft owns; the data does not go through Weft.
6. **Memory:** N sessions at the 1,200 MB first-start gate need a measurement; this one
   measured time only.
7. **Links:** edges, endpoint checks and multiplicity were not measured; they add an edge
   table and checks that join the node set, and the 10 s claim covers nodes only.

## Slices

0. Re-run the pipeline with a Go `CopyFrom` stage, links and memory sampling. 1. Shadow-set
begin, stage and validate routines with the equivalence oracle of the set-based design.
2. Index build, verify, and the publish swap with the closure check. 3. Host API
(`Graph.BulkLoad`), the tuned launch profile, resume-from-earlier-position test, the
crash-before-publish test, and the final measurement on a quiet machine. No throughput
claim goes in README until CI exercises the mode (AGENTS.md); until then it is experimental.
