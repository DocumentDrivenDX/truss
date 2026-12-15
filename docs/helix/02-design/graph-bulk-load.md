# Bulk load mode for an initial or large graph load

**Status** Design for owner review, with measurements and a prototype. No SQL or Go library
change ships with it. The owner target is 100,000 documents in 10 seconds. Today's `ApplyBatch`
import measures 258 to 308 documents per second. This mode is separate from the small-change
path of [graph-apply-batch-set-based.md](graph-apply-batch-set-based.md), which this document
leaves unchanged. Every figure was measured on one machine on 2026-12-15 (Apple Silicon, 24
logical cores, other users' load average 8 to 16, so expect about 20% noise). Raw output and
scripts are in `scripts/measure-bulk-load/` (`results-2026-12-15.txt` is round 1,
`results-round2-2026-12-15.txt` is round 2 after review). Prototype SQL calls the installed UMF
functions; it is not an installed routine.

## Short answer

The 10 second goal is **not met** on what was measured, and it is **not met on the median of
the shipped settings**.

- Nodes only, bulk-tuned server (512 MB or 2 GB buffers, `wal_level=minimal`), 8 or 12
  sessions: round 1 measured 8.1 to 9.0 s on one document type; round 2, on a corpus of four
  record types and with a Go client reading the files from disk, measured 10.4 to 10.95 s.
  So "reachable on a bulk-tuned server on 8 or more cores, nodes only" holds only at the edge
  of 10 s, and is not shown on the round 2 corpus.
- Nodes only, shipped settings: 12.1 to 12.4 s (3 runs). Round 1: 9.2 to 12.2 s, median over
  all six shipped runs 10.67 s. The goal is not met on that median.
- With links (3 per document, so 400,498 records): shipped 28.0 to 30.5 s (median 28.8 s of 6
  runs), tuned 20.2 to 23.0 s (12 runs). That is about 70 microseconds per record on shipped
  and 50 on tuned. **10 s is not reachable with this link ratio on this machine** with the
  prototype's work per record. The pure COPY of the rows is 1.7 to 2.0 s with ten sessions
  (8.8 to 10.1 s with one), so the remaining time is validation, index builds, verify and
  per-session scheduling, not data movement.

## What was measured

### 1. Pure COPY, and COPY with index build and FK validation

Round 1 (100,000 documents of `examples/go-batch-scale` loaded through `ApplyBatch`, 387 s,
four tables, 380 MB heap, twelve indexes, no links). Median of 3, seconds:

| Scenario (shipped / bulk-tuned) | Shipped | Tuned |
|---|---|---|
| COPY only, no indexes, logged, one session | 8.9 | 7.4 |
| same, `STORAGE EXTERNAL` on `props` and `item` | 8.4 | 2.4 |
| twelve indexes during COPY | 12.2 | 10.0 |
| indexes built afterwards | 11.3 | 8.9 |
| COPY plus index build plus FK validation, **10 sessions**, binary files from page cache | 3.6 to 3.8 | 2.3 to 3.9 |

The last row was labelled "COPY floor" in the first version. It includes the index build and
FK validation and reads binary files from the page cache. Round 2 adds the pure COPY:

| Round 2: binary COPY of the 100,500-object published store into empty, index-free, trigger-free,
logged tables, generated columns computed (3 runs, seconds) | 1 session | 10 sessions |
|---|---|---|
| Shipped settings | 9.88, 10.10, 9.79 | 1.90, 1.98, 1.95 |
| 2 GB, `wal_level=minimal` | 8.86, 8.82, 9.19 | 1.81, 1.82, 1.72 |

780 MB of binary. One session cannot reach 10 s with pglz on `props` and `item`. Edge rows were
not in this export (the store had none), so the pure COPY row covers the node tables.

### 2. How much per-document work can leave the per-entry loops

There is no WASM validator. The Weft module compiles an operation into a program and checks its
result. Validation, key derivation and item rendering are installed PL/pgSQL and SQL functions,
and ADR-003 forbids reimplementing them in Go. The parallel unit is a PostgreSQL session
calling the same installed functions. Round 1, 100,000 documents, seconds:

| Work | 1 | 4 | 8 | 16 | 24 |
|---|---|---|---|---|---|
| Validate, derive key, render item text, set-based | 23.5 | 6.2 | 3.3 | 1.9 | 2.0 |
| Verify (`verify_rows` comparison) | 7.5 | | 2.0 | 3.0 | |

Validate, key and render cost 0.235 ms per document in one session against 1.83 ms of
PostgreSQL time per document today. Weft compile alone costs 0.57 ms per document, so it is
not used per document: Weft carries a few coarse control operations (section "The mode").

### 3. The prototype, round 2 (`bulk-e2e2.py`)

Corpus: 100,000 documents, 500 folders, 299,998 links (2 `links` between documents and 1 `in`
membership per document), four record types, two relationships. The Go client
(`bulk-client stage`) reads 24 JSONL shards from disk with several goroutines, parses and
encodes the cells and runs `CopyFrom`. The load covers nodes and links with endpoint checks.
Each row is **one run**, listed in `results-round2-2026-12-15.txt`; cells below show min to max
of 3 runs unless "1 run". Seconds:

| Config | Sessions | Total | stage | nodes | links | indexes | FKs | verify |
|---|---|---|---|---|---|---|---|---|
| Shipped (8 MB, `sync`) | 8 | 28.0 to 30.5 | 2.2 to 2.3 | 5.3 | 7.0 to 7.4 | 5.3 to 7.0 | 1.7 | 5.5 to 5.9 |
| Shipped | 12 | 28.4 to 29.5 | 2.2 | 4.7 to 5.3 | 8.0 to 8.8 | 4.5 to 5.3 | 1.7 | 5.7 to 6.0 |
| Shipped | 4 | 952 (1 run) | 3.1 | 7.4 | **926** | 5.6 | 1.0 | 8.1 |
| 512 MB, `wal_level=minimal` | 8 | 21.2 to 23.0 | | 4.3 to 4.5 | 5.6 to 6.2 | 2.5 to 2.9 | | 5.3 |
| 512 MB | 12 | 20.8 to 22.0 | | 3.7 | 5.3 to 5.8 | 2.5 to 3.2 | | 5.2 to 5.5 |
| 2 GB, `wal_level=minimal` | 8 | 21.6 to 22.0 | | 4.2 to 4.5 | 5.6 to 5.9 | 2.5 to 2.6 | | 5.0 to 5.1 |
| 2 GB | 12 | 20.2 to 21.7 | | 3.7 to 3.8 | 5.4 to 5.8 | 2.4 to 2.6 | | 5.2 to 5.7 |

Nodes only (100,500 records, the same client), 3 runs each, N=8: shipped 12.1 to 12.4 s;
512 MB 10.4 to 10.95 s; 2 GB 10.4 to 10.6 s. Publish itself took 0.07 to 0.08 s in every run.
Shipped N=8 and N=12 together, 6 runs: 28.0, 28.2, 28.4, 29.1, 29.5, 30.5; median 28.8 s.

**The N=4 anomaly.** The link phase of the one N=4 run took 926 s, against 7 s at N=8. I did
not find the cause (a bad plan for the larger per-session range is the likely reason, since
the stage tables are analysed once). It was a single run, and N=8 and N=12 were each run
three times without it. It must be understood, and `ANALYZE` plus a plan check added, before a
routine uses a per-session range.

**What the timed region includes and omits.** Included: begin commit with the shadow DDL, the
Go client reading from disk, JSON parse and COPY encoding, validation and write, link endpoint
checks, index builds, FKs, trigger creation, ANALYZE, verify, publish with function recreation.
Omitted: corpus generation, emptying the scratch store between runs, the `pg_dump` capture of
the real table layout (done once per layout; a real routine reads the installed definitions),
Weft control calls (none exist), the guard triggers firing (they are created after the load),
grants for other roles, and the closure check. The writes are done by SQL templates in
`bulk_sql.py` that call the installed functions, not by installed routines.

**Equality with `ApplyBatch`.** For a 10,000-document corpus (40,098 records, 29,998 edges)
the published rows equal an `ApplyBatch` load of the same data: item text, object props,
bucket, guard and edge rows (including end keys) 40,098 of 40,098 and 29,998 of 29,998
(`compare-ref.sql`). That load took 76.5 s through `ApplyBatch` (about 577 links per second).

**Memory.** Peak RSS of the postmaster tree and its clients, sampled every 0.2 s against the
1,200 MB first-start gate. At the shipped 8 MB `shared_buffers`: N=8 945 to 982 MB (server
861 to 898, client 327 to 342), N=12 1,122 to 1,135 MB (server 1,008 to 1,021, client 454 to
467), nodes only at N=8 700 to 732 MB. N=12 is within 70 MB of the gate and N=8 about 220 MB
below it. For the 512 MB and 2 GB profiles the sum (5.2 to 8.5 GB) counts shared buffers once
per backend and says nothing about the real total, which I did not measure (it is at least the
buffer pool plus the private memory above). Whether a 512 MB profile fits the gate is open.

**WAL.** The 423 MB figure of the first version belongs to the 9.65 s shipped-setting rerun,
not the bulk-tuned run. Round 2 did not re-measure WAL.

### 4. What the swap does, and what it recreates

Publishing drops the empty live tables and moves the shadow tables into `truss`.

- `DROP TABLE ... CASCADE` silently drops **nine functions**: eight that take the row types
  `truss.object` and `truss.edge` (`render_logical_object`, `render_logical_object_at_profile`,
  `render_object_at_profile`, `render_scalar_object`, `query_object_root`,
  `runtime_can_read_graph_edge`, `runtime_graph_key_props`, `runtime_graph_edge_row`) and
  `graph_changes_answer`, a `BEGIN ATOMIC` function that depends on `graph_copy_item`. Publish
  captures definition, owner and ACL and recreates them. Closure checks pin function
  definition hashes, so the recreated definitions must be byte-identical; the prototype asserts
  it ("identical after: yes" in every run).
- Two foreign keys from other tables are re-added (`edge_limit_edge_id_fkey` and
  `object_key_reservation_guard_fk`); nothing else depends on the four tables.
- Constraints, indexes, triggers, ACLs, columns, generated columns and the nine functions
  compared identical before and after the swap (test D).
- Swapping takes `ACCESS EXCLUSIVE`; cached plans and OIDs follow the new tables, since foreign
  keys, plans, grants and triggers reference OIDs.

## The mode

`graph.bulk_load` loads a complete set of nodes and links into a copy store whose graph is
empty, or as a whole-graph replacement under the Replace contract. A load into a non-empty
store that keeps other content uses `ApplyBatch` parts. Publishing by INSERT..SELECT into the
live tables instead (3.6 s extra with indexes dropped, with an exclusive lock) would allow
merging but misses 10 s on the shipped settings.

### Transactions and the writer role

The first version kept one open leader transaction from begin to publish. Worker sessions are
other connections and cannot see or COPY into uncommitted tables, and a crash would roll back
the load row. The prototype now uses three steps and tests them (`bulk-tests.py`, test B):

1. **Begin (committed).** One transaction takes the writer lock, `schema_head` and the
   copy-state row as `ApplyBatch` does, checks release, digest, copy mode, grants and
   `fsync=on`, writes the load row (`staging`) and creates the shadow set (tables without
   indexes, FKs or reader grants). It commits. The leader keeps a **session** advisory lock
   on the writer key (`pg_try_advisory_xact_lock(1953658227,1735549296)` is what
   `graph_apply_batch`, `graph_replace` and reset take). Measured: while the load is open another
   writer's try-lock returns false (busy), and the load row and shadow tables are visible to
   other sessions.
2. **Work.** A second transaction P is opened right after begin and held by the leader. P's
   xid is the item xid. Workers write it as a plain value (`'<xid>'::xid8`). Workers stage,
   validate and write the shadow tables, build indexes and FKs, and verify, in their own
   committed transactions.
3. **Publish (short).** In P the leader runs `runtime_graph_copy_begin()`, swaps, recreates the
   dependents, runs `runtime_graph_copy_end()`, marks the load `published` and commits. The
   swap and commit took 0.03 to 0.08 s.

**Recovery and stale-load takeover.** If the leader dies, P aborts and the advisory lock is
released with the session. The load row stays `staging`, the shadow set stays, and live tables
are untouched (measured: lock free, load `staging`, shadow rows present, live objects 0). Any
session may then `try_lock` the writer key, drop the shadow schema and mark the load
`abandoned`. Measured: takeover refused while the leader lives, cleanup took 0.01 to 0.02 s,
the writer lock was free for a normal writer afterwards. A load that stays `staging` with a live
leader holds the writer lock and blocks other writers (`busy`); an operator or a lease timeout
policy decides when a live but stalled leader is abandoned. That policy is not designed here.

### Readers across publish

The guarantee is **statement level, not transaction-snapshot**, and publish is not free of
waiting. Measured on the 10,000-document corpus:

- The swap needs `ACCESS EXCLUSIVE`, so it waits for every open transaction that touched the
  live tables. With a reader holding the tables open, `publish` with `lock_timeout` of 1 s
  returned after 1.5 s without publishing, and the load stayed `staging`. Publish runs
  `SAVEPOINT; SET LOCAL lock_timeout; LOCK TABLE ...`; a timeout is `ROLLBACK TO SAVEPOINT`
  and keeps P's xid, so retry (the prototype supports attempts and a pause) or refusal is safe.
- A new reader that arrives while the exclusive lock is pending **queues behind it**: one
  arriving 0.6 s into a pending 3 s publish waited 2.39 s. Publish is therefore a short outage
  for new readers whenever a long-lived transaction holds the tables, and must use a small
  `lock_timeout` (hundreds of milliseconds) with retry.
- After the long reader commits, publish took 0.06 s (lock 0.001, swap and recreate 0.05,
  commit 0.002).
- A read committed reader idle across publish, and a same-transaction reader whose next
  statement runs after publish, both see the full graph (40,098 objects, 29,998 edges).
- A repeatable read transaction whose first table access follows publish also sees the full
  graph. The shadow rows were committed by workers before publish, so any snapshot taken after
  those commits sees them under the new names. A transaction that already touched the live
  tables blocks publish; one that has not does not. **Transaction-snapshot isolation
  across publish is therefore not offered**, and a contract amendment must say so.
- Not yet tested: readers on other roles, plan caches in pooled sessions across the swap,
  and a transaction snapshot that touched the tables before a retried publish that finally
  succeeds. These are slice 0 items.

### Feed positions and the single xid

Items written from worker sessions with P's xid work. Test C (10,000-document corpus):

- Positions taken before the load and during the open load are equal (`...:9009`, below P's
  xid 9343) because `last_replace_xid` was older than the load; a read during the load returns
  0 items.
- After publish, a read from the position before the load, from the position taken during the
  load, and a full read each return all 40,098 items in 182 parts; resuming from the returned
  position returns 0.
- All 40,098 items carry xid 9343 (P's xid). `graph_copy_state` shows `write_xid` and
  `last_replace_xid` 9343 and `writing=false` after publish.

**Tie-break.** The feed position is an xid, not an item position: a read after position X
returns every item with `xid >= X` as one answer, grouped in 256 KiB parts, with no order
promised within the xid (`graph_changes_answer`). A bulk load is therefore **one feed
transaction of all its items** (100,000 to 400,000), not a stream of positions. A consumer that
cannot take that many items in one answer needs a feed amendment, and no tie-break within an xid
exists or is invented here.

### Steps and guarantees

1. **Stage.** The host copies documents and links into unlogged stage tables with `CopyFrom` in
   several goroutines; `ApplyBatch`'s 2 MiB and 2,048-operation limits do not apply. **Not
   applying them needs an amendment to CONTRACT-016 and ADR-011.**
2. **Validate and write.** N sessions each take a range, call the installed cell validators,
   key derivation and `runtime_graph_copy_item_text` once per record, and write object, key
   bucket, guard, edge and item rows to the shadow set. Links derive each distinct end once,
   validate the empty-values map once per relationship, and check `rel_endpoint` and node
   resolution through the shadow item primary key. A failing record is collected into the
   refusal (first 101 diagnostics, ordered by `seq`).
3. **Build.** One session per index (twelve for the nodes, plus the edge indexes
   `edge_association_key`, `edge_in`, `edge_out`), then FKs, triggers and ANALYZE. A duplicate
   key (incidentally exercised: a generated duplicate link key failed the unique item primary
   key) or two keys with one SHA-256 and different bytes fails the build and refuses the load.
4. **Verify.** The `verify_rows` comparison over the whole shadow set, plus counts of items by
   xid against the staged count. **Publish re-verifies key, unique, primary-key and
   foreign-key constraints** in the published set (validated constraints are checked before
   the swap; a catalog comparison runs after it) so a constraint built `NOT VALID` or missing
   refuses publish. This is design: the prototype compares catalogs (test D) but does not
   yet refuse on a missing constraint.
5. **Publish** as above.

Kept: every cell validated once by the installed functions with the same diagnostics, key
uniqueness through unique indexes, whole-set verification before publish, one WAL flush for
durability (the shadow tables are logged), single writer, `second_write`, guard transitions and
grants.

Relaxed: not atomic per part but atomic overall (workers commit to tables no routine reads);
no per-row guard triggers during the load (they are created after the load and fire on later
writes); no request size limit; the writer lock is held for the whole load (about 10 to 30 s),
so other writers get `busy`.

**Closure check.** The routines that write shadow rows from many sessions are a new class:
they write without the per-row guard triggers, from sessions that do not hold the writer
lock themselves. They need their own entry in the ADR-011 D8 closure check, and the check
runs before the swap, not only at install time.

**Weft.** Weft receives only coarse control operations (begin, build, verify, publish),
proposed upstream, never one operation per document. Documents and links reach the server by
COPY.

## Recommendations on the open decisions

These are the reviewer's recommendations, recorded as recommendations; the owner decides.

1. **Scope: empty graph or whole-graph replacement only.**
2. **Publish by table swap**, once the reader guarantee above is fixed and measured with
   long-lived readers, plan caches and roles, and with the recreated dependents timed
   (0.03 to 0.08 s measured, including the nine functions).
3. **A named bulk server profile**, measured at stated values, reversible and out of the
   default: `shared_buffers`, `wal_level=minimal`, `max_wal_size` and connections for N+2. In round 2
   it saved 6 to 8 s of 28 with links and 1.7 to 1.9 s of 12 nodes only.
4. **`STORAGE EXTERNAL`** on `props` and `item`, drop the lz4 route (the bundled server has no
   lz4 TOAST), and disclose about twice the disk for those columns. It saved 0.5 to 5 s of
   COPY in round 1 and was not re-measured in round 2.
5. **Coarse Weft control operations**, proposed upstream.
6. **Memory as a slice-0 gate.** N=8 is the knee (N=12 gains 0 to 1 s). At shipped settings
   N=8 peaks at 945 to 982 MB with the client; the 512 MB profile is unmeasured.
7. **Measure links before any 10 s claim.** Measured now: 10 s is not reached with 3 links per
   document. Until a design cuts the per-record cost, say "nodes only, on a bulk-tuned server".

## Slices

0. **Gates before slice 1**, in this order: (a) understand and fix the N=4 link-phase plan
   failure; (b) long-lived reader, plan cache, role and retry tests across publish with the
   `lock_timeout` policy; (c) memory at the 512 MB profile and the gate, measured by
   private memory (not RSS sums); (d) a 3-run quiet-machine rerun of nodes-only and links at
   10 k, 100 k and 400 k records to say whether any link ratio reaches 10 s; (e) the CONTRACT-016
   and ADR-011 amendments (limits, feed transaction, reader guarantee); (f) the closure entry
   for many-session shadow writers; (g) Weft control operations proposed upstream.
1. Shadow-set begin, stage and validate routines with the equivalence oracle of the set-based
   design. 2. Index build, verify, publish swap and the closure check before the swap.
3. Host API (`Graph.BulkLoad`), the tuned launch profile, resume-from-earlier-position test,
   crash-before-publish and stale-load takeover tests, and the final measurement. No throughput
   claim goes in README until CI exercises the mode (AGENTS.md); until then it is experimental.

## Still open for the owner

- Whether the goal is nodes only, or 100,000 documents with links; with links it is about 20 s
  tuned and 29 s shipped here.
- Stale-load policy for a live but stalled leader.
- Whether transaction-snapshot isolation across publish may be dropped, and whether a feed
  consumer may be handed 100,000 or more items as one answer.
- Memory at the 512 MB profile.
