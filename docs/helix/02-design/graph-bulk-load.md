# Bulk load for an initial graph load

**Status** Design for owner review, with measurements and a prototype. The Rust loader crate now
ships in the Python wheel and builds in CI against the pinned UMF dependency (slice P1), but the bulk
path stays experimental until the S1b gate passes; see "Scalar cells only" below. Owner target: 100,000 documents with three links each in 10 seconds
(400,498 records in the benchmark, including folders). For 100,000 documents, `ApplyBatch`
takes about 390 s at 258 documents/s or 325 s at 308 documents/s. This mode is separate from the small-change path
of [graph-apply-batch-set-based.md](graph-apply-batch-set-based.md). **Scope: loading a verified-empty
graph.** Replace (whole-graph replacement) is not a target of this mode.

**How the numbers were taken.** One machine on 2026-12-15 (Apple Silicon, 24 logical cores; other
users' load average 10 to 19, so expect 20% or more noise). Corpus: 100,000 documents, 500 folders,
299,998 links (3 per document), four record types, 400,498 records. Timed: begin, catalog
context, loader plus COPY, index build, foreign keys, ANALYZE, commit. **Not timed:** corpus
generation, layout capture, JSONL serialisation of the corpus, restoring the scratch store; the
page cache is warm. The driver is Python (`bulk-e3.py`) with `psql` subprocesses: **no Go or Rust
client was measured**. The loader is built from UMF commit `1fc933724f28` with **one local patch**:
`evaluate_core_record_values_body` made `pub` (unmodified UMF cannot validate values from outside).
The measurement scripts and [round 5](../../../scripts/measure-bulk-load/results-round5-2026-12-15.txt)
and [round 6 results](../../../scripts/measure-bulk-load/results-round6-2026-12-15.txt) are under
`scripts/measure-bulk-load/`. Round 3 is the earlier app-side run set. Rounds 1 and 2 used PL/pgSQL pipelines.

## Short answer

Owner direction: Postgres only stores. Validation, key derivation and rendering run in the loader with
the UMF native (Rust) library, in parallel; rows go in by `COPY FROM STDIN`; an audit checks stored data
afterwards. The first implementation is the guards-on transaction, measured at 33.82 s median in
round 5 and 30.84 s in round 6 on shipped settings. The 10 s link-inclusive target remains open.
The earlier app-side prototypes in this table used guards off. Times are in seconds,
with minimum / median / maximum where available.

| 100,000 documents | Shipped server (8 MB buffers) | 512 MB profile |
|---|---|---|
| Nodes only, round 5 | 9.72 / 10.30 / 14.82 (10 runs: 5 file + 5 stdin) | 7.95 / 8.49 / 8.91 (6 runs: 3 + 3) |
| Nodes only, round 3 | 8.59 / 9.11 / 9.92 (5 runs, loader-then-COPY and pipelined N=8) | 7.67 / 8.21 / 8.61 (5 runs) |
| With links, round 5 | 21.80 / 22.66 / 24.19 (6 runs: 3 file + 3 stdin, N=8) | 14.74 / 15.71 / 17.32 (10 runs: 5 + 5, N=12) |
| With links, round 3 | 19.05 / 19.41 / 21.44 (9 runs: N=8, 12, 16 at 3 each) | 11.67 / 13.42 / 15.68 (9 runs: N=8, 12, 16 at 3 each) |
| With links, PL/pgSQL set-based (round 2) | 28.0 to 30.5 | 20.81 to 23.03 |

Round 5 ran on a busier machine and with the loader built for the mode UMF will export
(`compact = false`, see the request); compare within a round, not across. **Reading it honestly:**

- **Nodes only on the shipped settings is at the edge of 10 s, not under it:** median 10.3 s, 3
  of 10 runs above 10.4 s. The margin is about 3% against 20% noise. The 512 MB profile reaches 8 to 9 s.
- **With links the 10 s target is still open.** On the 512 MB profile, round 3's fastest
  configuration (N=16) ran in 11.67 / 12.63 / 13.62 s. Round 5's best was 14.74 s in the
  guards-off transport comparison. The fastest guards-off configuration in round 6 had a 20.23 s
  median on shipped settings.
- **The 512 MB profile requires memory qualification.** The first implementation targets the
  shipped 8 MB profile. See the 1,200 MB first-start gate under "Memory".
- **With links, the experimental parallel path is close to 10 s.** Round 7 measured
  10.12 / 10.24 / 10.60 s on the tuned host profile with 5,000-record chunks.
  The best median on the shipped server profile was 17.64 s with zstd WAL compression.
  The tuned one-transaction trial took 27.89 s median.
- **The tuned host profiles still need Linux PSS qualification** against the 1,200 MB
  first-start gate. The 8 MB combined WAL profile reached a 10.59 s full-load median
  and a 5.16 s best storage-replay median in round 7.
- With links, 400,498 logical records fan out to 1,901,990 physical rows across five tables.
  PostgreSQL also builds 17 indexes and restores the foreign keys. See the phase breakdown below.

## Why the current path validates in PL/pgSQL

(1) UMF semantics live in UMF's Rust and JavaScript libraries, but the Python wheel embeds a
JavaScript engine and no Go or SQL-side caller could reach the Rust library, so ADR-003 and the owner
decision of 2026-10-15 put key derivation and cell checks in the database as PL/pgSQL "native
realizations" of UMF's grammar. (2) The small-change path checks, derives keys, renders and writes in
one transaction under the writer lock, so a bad change refuses atomically. (3) Those routines are a
second implementation of UMF (about 1,800 lines in five SQL files, called from 16 runtime SQL files,
including reads and key lookups). On speed the two are equal: 0.053 ms for a document's values and 0.030
ms for its key in the installed routines, against 0.049 ms and 0.033 ms for UMF native. The app-side path
wins because it uses more cores and does not compete with storage work for the database's CPU.
**The small-change path keeps in-database checking for now** (about 0.08 ms of a several-millisecond
change); [ADR-014](adr/ADR-014-app-side-validation-and-key-derivation.md) says when that moves.

## The simplest design (recommended): one transaction, one connection

For a verified-empty graph, one loader process (Rust, UMF native library, T threads) and one
host connection:

1. **Begin.** Open a transaction. Take the writer lock with `pg_try_advisory_xact_lock` on the same
   key as `ApplyBatch` and Replace. Verify the five written tables are empty and no key reservation exists; refuse with a
   named error otherwise. Read the stored UMF document from `schema_doc`, check its digest (ADR-004),
   check the loader's UMF version against the installation marker, derive a canary key per type with UMF
   and with the in-database function and compare, and refuse on any difference. Call
   `copy_begin`. Drop the indexes and constraints of the five tables (and the two foreign keys from other tables).
2. **Load.** The loader validates each record with UMF's evaluator, derives the key tuple with UMF's key
   encoder, checks link ends against an in-memory key map, renders bounded batches of the five tables'
   rows (item xid = this transaction's xid) and writes one table-grouped COPY segment per non-empty
   table in each batch. The host sends each chunk with `COPY FROM STDIN` on the same connection while
   the loader renders later batches (pipelined). The CLI validates and renders explicit
   batches in order, scanning each batch for NUL before evaluating its records. For
   Python's logical batch, the CLI scans all records before rendering any chunk
   (`LOADER_NUL_REFUSED`) and emits each guard key once across those chunks. A loader report that
   disagrees with the delivered rows is refused (`BULK_RECEIPT_MISMATCH`).
3. **Build.** `SET CONSTRAINTS ALL IMMEDIATE` (fires the deferred commit checks; `CREATE INDEX` refuses
   while trigger events are pending), rebuild indexes and foreign keys, ANALYZE. Refuse an item that
   carries another transaction's xid (`BULK_ITEM_XID_MISMATCH`).
4. **End.** Reserve `truss.id_seq` and `truss.key_storage_row_seq` from the stored maxima, call
   `copy_end` and commit. The transaction lock releases at commit or rollback.

**Why it is safe and small.** The guard triggers stay enabled: they accept writes only from the writer's
own transaction, which is the only one that writes. DDL is transactional, so a failure or crash at any
point rolls back to the empty graph, with no recovery code, no load-state table, no begin or abort routines
and no trigger bookkeeping. Readers block: `DROP INDEX` and `DROP CONSTRAINT` hold `ACCESS EXCLUSIVE`
locks to commit, and selects on the five tables hit their statement timeout while the load ran and returned
all 400,498 rows after it (measured). The change feed sees nothing before the commit, so no reader check
and no live-mode feed test is needed. Prototype: `bulk-e3.py --single-txn --stdin` with `umf-loader`.

**What it costs.** The guard triggers are free (statement-level; 35.9 and 43.9 s with them, 43.7 and 45.0
s without, one session, indexes present). Their price is that **all COPY and all index builds run in one
session**:

| 100,000 documents, round 5 | One transaction, guards on | Guards off, parallel COPY sessions |
|---|---|---|
| Links, 512 MB profile | 27.60 / 28.11 / 29.08 (4 runs) | 13.61 / 15.03 / 16.34 (4 runs, interleaved) |
| Links, shipped | 33.27 / 33.82 / 33.93 (3) | 21.71 / 22.51 / 23.47 (3) |
| Nodes only, 512 MB profile | 15.86 / 15.95 / 16.10 (3) | 7.92 / 7.99 / 8.98 (3) |
| Nodes only, shipped | 18.98 / 19.85 / 72.83 (3; one run hit machine noise) | 10.27 / 12.30 / 12.75 (3) |

**The owner selected the guards-on transaction for the first implementation.** With links
on shipped settings, the prototype takes about 30 s (30.84 s median in round 6).
This design needs no new database object.

### Optional fast mode: guards off between begin and end

Parallel COPY sessions are other transactions, so the guard refuses them. Disabling the guard
triggers for the duration of the load is what the first design did, and brings 28 s down to 15 s (links, 512 MB
profile). It needs: a `truss.graph_bulk_load` table (state `loading | loaded | failed`, owner pid, xid,
recorded trigger states) in the fixed layout and the closure check; `SECURITY DEFINER` routines
`runtime_graph_bulk_begin`, `_end`, `_abort` (granted to the graph writer role only); `begin` as one
committed transaction that takes the lock, verifies emptiness, records the row, disables the triggers and
drops the indexes (a crash before its commit changes nothing; DDL is transactional); `abort` truncates the
tables and restores everything, and the next writer start runs it when it finds `loading` with no live
owner; and a check of the load row in every graph read routine (it changes closure hashes), because rows
become visible as the COPY sessions commit. Live-mode feed tests read while rows are committed under a still-open xid.

The controller keeps a dedicated, non-pooled connection from begin through settlement. It reserves the item xid in
the READ COMMITTED transaction that calls end. Workers also use READ COMMITTED and hold a shared transaction
barrier after admission. They check the generation before waiting and check the state and generation again
after acquiring the barrier. End and abort take the barrier exclusively after the writer and ownership locks
and retain it through settlement. End checks every committed item's xid after the drain, then uses the
copy-store publication controls to commit synchronously at the reserved xid.
Begin, end and abort lock the state row before deciding ownership. A failed abort keeps the writer and ownership
locks on the controller or takeover backend so that backend can retry. Successful end and abort hand off both
session locks to transaction locks through settlement. If settlement rolls back after that handoff, the loading
row is recoverable by takeover abort. A rolled-back begin on a surviving connection must be cleared with abort
before retrying.
The Python action transport refuses a lease whose backend holds the bulk-load ownership lock.

### Earlier phase and transport measurements

Phases in `results-round3-2026-12-15.txt`, links, 512 MB profile, pipelined N=8: loader plus COPY 8.1 to 9.6, index build 2.6 to
3.3, foreign keys 0.75, triggers and ANALYZE 0.4. Shipped: loader plus COPY 11.3 to 11.8, index build 6.1 to 7.6.
Round 5's log records total times for the guards-off comparison. The loader alone takes 40.4 s
on one thread with value validation and 20.6 s without (**0.049 ms per record for
the evaluator**, `compact = false`), 7.65 s on 8 threads and 4.94 s on 16 (round 3, `compact = true`).
**Transport.** The prototype's first runs used server-side `COPY FROM '/path'`, which needs superuser or
`pg_read_server_files` and a shared filesystem and so does not fit a host-supplied connection. Round 5 measured
`COPY FROM STDIN` (psql `\copy`): within noise of the file path (links, 512 MB: 15.64 vs 15.79 median; shipped
23.26 vs 22.12, the largest gap, +1.1 s). STDIN is the design's transport. A Go or Rust driver (`CopyFrom`) is unmeasured.
**Cheap levers (round 4)**, 512 MB profile, links: `STORAGE EXTERNAL` on the two large columns +1.5 s (worse);
unlogged tables then `SET LOGGED` +3 s (COPY 4.5 s faster, `SET LOGGED` takes 6 s); index build order, more
maintenance workers and one session per FK changed less than the 2 s drift between run sets. None kept
(`results-round4-2026-12-15.txt`).

**Memory against the 1,200 MB first-start gate.** ADR-013 measures the gate in PSS. macOS has no PSS
(`/proc/PID/smaps_rollup` is Linux), so the sampler sums resident set sizes (shared pages counted once per
process: PSS cannot exceed it). Peak sums, one stdin run each, postmaster tree plus loader, psql sessions and
driver: **shipped profile: nodes 519 MB, links 894 MB: PASS** (PSS is at most that). **512 MB profile: nodes
1,413 MB, links 2,910 MB: not derivable; the gate is NOT demonstrated** (it holds at least 512 MB of buffers plus
per-backend memory; a macOS `footprint` sample counted the shared buffers per process too, and was unusable). It
needs a Linux PSS run before the profile is offered as a product setting.

### What each extra piece buys (earlier designs)

| Piece | Seconds | Guarantee | Alternative |
|---|---|---|---|
| Shadow set plus swap at publish | none (swap 11.8 to 13.1 s against live 13.4 to 15.7, 512 MB) | Readers never see a partial graph | The single transaction: readers block on locks and see the graph at commit. The swap also drops 9 functions silently, queues readers behind `ACCESS EXCLUSIVE`, ends snapshot isolation across the swap |
| Durable load row, takeover, session lock | none | Crash recovery | One transaction needs none; the fast mode needs them |
| In-database full verify | none; costs 5.7 s | Every stored row recomputed | The audit, on demand |
| Weft control operations (begin, build, verify, publish) | none | none | Plain SQL; Weft's role is the audit |
| Staging tables, SQL validation in N sessions | none: slower (20 to 30 s) | Validation by the installed routines | App-side loader |

**The swap hazard, measured.** `DROP TABLE ... CASCADE` silently drops nine functions; recreating them from
`pg_get_functiondef` is not a fixed point (`graph_changes_answer` gains `AS int8`, changing the closure hash).
Another reason not to swap.

## Equivalence: what the differential test proves, and what it does not

- 10,000-document corpus (40,098 records), app-side load against `ApplyBatch`: item text, props, bucket and guard
  rows 40,098 of 40,098, edges 29,998 of 29,998 (`compare-ref.sql`; the reference snapshot is built by
  `make-ref.sql`).
- 100,000-document corpus (400,498 records) against the PL/pgSQL set-based pipeline: all five tables equal.
- Value validity (`diff-values.py`; `TRUSS_PG_BIN`, `TRUSS_PG_USER`, `TRUSS_PG_DB` select the server): 14 cases, 13 agree. **One
  differs:** a string containing NUL. UMF accepts it, PostgreSQL refuses it in `jsonb`. The loader therefore refuses
  NUL itself, before any work, with `LOADER_NUL_REFUSED` (tested: nothing is written).
- **This proves a string-only, four-type corpus and nothing wider.** Integer, decimal, timestamp, date,
  binary, array and map properties, facets, collections, key components other than strings, and lone
  surrogates are untested. **ADR-014 makes slice S1 an acceptance gate**: all families and facets, with
  the UMF evaluator against the PL/pgSQL on every case, before the bulk path is in force.

## UMF's native library: what it provides and what is missing

- **Key tuples** (`prepare_core_key_tuples`, then `encode_hex`): 33 microseconds per key per thread.
- **Record values.** `validate_core_record_values` revalidates the whole document on every call (5.8 ms per
  record). The internal evaluator costs 0.049 ms per record once the document is validated and is `pub(crate)`
  today. **UMF must expose a prepared evaluator:** [umf-prepared-evaluator-request.md](umf-prepared-evaluator-request.md)
  (one UMF PR, about 230 lines in 4 files). The prototype's patch is the only change.
- **Build and version.** The loader is a Rust program with a path dependency on a UMF checkout. Packaging it with the
  Python wheel and a CI job that checks out UMF are slices (below). The loader's UMF commit is pinned in the
  installation marker and a different version is refused (`LOADER_UMF_SKEW`).

## Audit (the back-check)

An on-demand check that re-reads stored rows against the contract. Two halves: **SQL checks**
(`audit-checks.sql`: row counts against each other and against the load receipt, orphans in every direction,
duplicates, guard hashes, endpoint types, and every column the loader writes) and **the Rust check**
(`umf-loader audit`: re-validates values with UMF, recomputes key tuples, rebuilds props from the item,
recomputes link ends). `audit.rs` is its own code; it calls the same UMF functions as the loader but shares none of
its rendering, so a bug common to UMF's evaluator and key encoder is invisible to both.

**Cost, 400,498 records, 8 threads:** dump 3.4 to 4.0 s, SQL checks 3.4 to 3.5 s, Rust check 9.1 to 9.7 s:
**16.2 to 17.3 s end to end** (the earlier 12.6 s left out the SQL checks). A 1 in 100 sample of the Rust check takes
about 1 s plus the dump and SQL checks.

**What it caught.** Eleven defects chosen after the audit was written (`audit-inject.sh`), each run in a rolled-back
transaction, each triggered a finding. SQL alone caught deletions of an object, bucket or guard, a
wrong guard hash, and a duplicated object and bucket. Rust alone caught swapped edge targets and
an item text change without a corresponding property change. Both caught deletions of an item or
edge, swapped document IDs, and deletion of a whole record with incident edges. The loader's receipt count
also detects a whole-record deletion when the record has no edges. The earlier "6 of 6" was a unit
test of single-cell mutations the author designed, not a detection rate. **What escapes:** common-mode UMF bugs;
a record deleted from all five tables when there is no receipt count.

**Weft.** W1–W3 have since landed: Weft ships `records.read` (a read operation for whole stored
records), a check step that runs UMF's evaluator and key encoder, the prepared evaluator and sampling,
and the record-audit bridge (`weft-record-audit/0.1`) under protocol `truss-host/0.3`. They ride a verified
local build (umf-weft 0.4.62) and are published as `umf-weft==0.4.63` on PyPI (Weft tag v0.4.63 pins
UMF 0.10.22), which is the pin Truss ships.

**A1 runner (experimental).** `truss._bulk_load_audit.audit_bulk_load` composes them on Truss's side:
one read-only REPEATABLE READ transaction on an idle host-owned connection pages `records.read`
under the installed runtime's exact release manifest, feeds every checked page into the bridge under
the full policy, and compares the five written tables against the caller-held PR 99 `LoadReport` receipt
(a table the receipt omits was never COPYed and expects zero rows; drift makes the pass mismatched even
when everything audits clean, so drift stays distinct from dirt). Refusals raise named reasons before
any SQL when the bridge cannot serve `records.read`; dirty records are findings, never exceptions.
Weft 0.4.63 refuses relationship-bearing Truss catalogs at context preparation because
Truss keeps relationship and association record identities separate. Supporting those
identities in the edge audit remains a follow-up. The F4c lost-commit-reply test runs the
full audit over a complete node-only load, and a separate F4c case verifies recovery of
published relationship data.
`packages/python/tests/test_bulk_load_audit_native.py` gates it; see CONTRACT-016's bulk-load audit section.
The SQL-check half of this section stays where it is (`scripts/measure-bulk-load/`); the entry point adds
the record-path back-check the Rust check could not provide outside Weft.

**The gate.** The audit and the optional in-database comparison run outside the timed bulk path.
Before the small-change path moves its validation out of the database, the audit must run clean on
the differential corpus and pass this defect suite and a suite with defects someone else chose
(ADR-014 Part B, gate G1).

## The 926 second run

Round 2's single N=4 link phase took 926 s against 7 s at N=8. **Cause found:** the link
statement joins a materialized common table expression of distinct link ends
(`ends`, with `jsonb` equality) to the staged links. `EXPLAIN` shows an estimate of 378 rows
for it against about 75,000 real, so the planner picks nested loops over the expression: the
work is quadratic in the range size and flips with it. With `enable_nestloop=off` the same N=4 run's link phase took
**9.62 s**. The recommended design has no per-session SQL join (the loader resolves ends in
memory), so the defect does not carry over; any SQL link path must stage the ends in an analyzed table.

## Cheap levers for the with-links time (round 4)

Measured with guards off on the 100,000-document, 3-links corpus, 512 MB profile, 3 to 4
runs each (`results-round4-2026-12-15.txt`). The experiments yielded no clear improvement.
The first implementation uses the guards-on transaction on shipped settings, with a measured
median around 30 s and a separate 10 s target.

| Lever | Result |
|---|---|
| `STORAGE EXTERNAL` on `object.props` and `graph_copy_item.item` | **Worse**, +1.5 s (more bytes written; pglz was not the limit) |
| Unlogged tables during load, then `SET LOGGED` | COPY 4.5 s faster, but `SET LOGGED` takes 5.9 to 6.4 s: **net +3 s**. Leaving them unlogged is not crash-safe |
| Index build order (heaviest first), more maintenance workers, one session per FK | No change; effects (up to 0.2 s) are smaller than the 2 s drift between run sets |
| COPY order, deferring FK checks to one validation at the end | Already the design: no indexes during COPY (order irrelevant), FKs built at the end (0.5 to 0.9 s) |
| Skip WAL (`wal_level=minimal` with a table truncated in the same transaction) | Not applicable: COPY runs in separate sessions |

The tuned pipeline spent 8 to 9 s on loader plus COPY and about 2.5 s on index builds before
finishing the foreign keys and publication. The next section measures the shipped profile directly.

## The 10-second budget with links

### Shipped-profile baseline (round 6)

The reference corpus is 100,000 documents, 500 folders and 299,998 links. Each record writes an
object, a key bucket, a key guard and a feed item. A link also writes an edge. The 10 s budget
is about 40,050 logical records per second, or 25 µs of elapsed time per record including commit.

Tests used PostgreSQL 18.7 (Homebrew) on the same 24-logical-core Apple Silicon host with a private
Unix socket, the shipped 8 MB shared buffers, synchronous I/O, `wal_level=replica`, 1 GB
`max_wal_size`, `fsync=on` and `synchronous_commit=on`. Index-build sessions use the prototype's
1 GB `maintenance_work_mem` cap and two requested maintenance workers per build in the parallel
case or eight in the one-connection case, subject to the server's eight-worker pool. The
loader uses eight threads and the patched UMF from round 5 (`compact=false`).

The end-to-end trials use `bulk-e3.py --pipeline --stdin --verify none`, with
`--single-txn` or `--live --copy-sessions S` and 20,000-record chunks. Generated JSONL input is
ready before the clock starts. The clock includes catalog context, client row generation, COPY,
constraint work, all index builds, ANALYZE, staging-file cleanup and commit. The five committed
table counts were checked after each run. Audit, corpus generation, layout capture and emptying
the store were outside the clock. The recorded prototype still used a session lock and committed
scratch bookkeeping in `--single-txn`. The revised prototype uses one transaction with the
transaction lock described above. The [round 6 results](../../../scripts/measure-bulk-load/results-round6-2026-12-15.txt)
record the original trials.

Each configuration ran three times. The run order was 1/4/8/12, 12/8/4/1, then 1/4/8/12.
Reported 1-minute system load was 6–18. Each phase shows min / median / max seconds.

| COPY sessions | Loader + COPY | Deferred checks | Build 17 indexes | Full load | Individual totals, in order |
|---|---:|---:|---:|---:|---|
| 1, one transaction, guards on | 20.25 / 20.49 / 22.74 | 1.79 / 1.82 / 1.86 | 6.74 / 6.87 / 7.67 | 30.46 / 30.84 / 34.95 | 34.95, 30.84, 30.46 |
| 4, guards off | 11.77 / 11.92 / 12.94 | — | 7.30 / 7.81 / 8.35 | 20.63 / 21.28 / 22.88 | 22.88, 21.28, 20.63 |
| 8, guards off | 11.78 / 11.96 / 12.69 | — | 6.08 / 6.15 / 6.76 | 19.43 / 20.23 / 20.63 | 20.23, 20.63, 19.43 |
| 12, guards off | 10.37 / 11.12 / 11.77 | — | 7.19 / 7.46 / 7.96 | 19.57 / 20.59 / 20.63 | 20.59, 20.63, 19.57 |

The 8-session median is about 50.5 µs of elapsed time per logical record. About 30 µs is the
overlapped loader and COPY phase and 15 µs is building indexes. Foreign keys took around a
second and trigger restoration plus ANALYZE around half a second. The 8-session loader itself
ran for about 8 s inside the overlapped phase. Adding 4 more COPY connections shortened the
COPY phase in this run set, with no end-to-end gain. The one-transaction guard limits the load to
one writing session. Round 5's direct on/off test found no measurable statement-trigger overhead.

Three standalone loader runs (eight threads, no PostgreSQL work) took 7.53 / 7.80 / 7.84 s.
This includes building the node map, resolving typed link endpoints, UMF key and value evaluation,
and rendering all five COPY inputs. Round 5's full-minus-keys-only comparison estimated
49 µs per record for the value evaluator on one thread.

For the storage replay, run `scripts/measure-bulk-load/link-storage-floor.py SOCKET_DIR` against
the populated scratch graph. It exports the five tables in physical block ranges, replays the
same rows over STDIN into fresh logged tables, and rebuilds the installed indexes with parallel
DDL. One or eight sessions each commit their own COPY transaction. The clock excludes the
export, clone creation and count check. The clone computes the generated columns and applies
CHECK constraints. It has no graph guard or foreign keys. The replay isolates storage and
format costs and omits the loader, ANALYZE and feed publication.

The replay used 1.34 GB of text or 1.17 GB of binary input. Three repetitions per cell,
min / median / max seconds. Session counts alternated within each format. Binary ran first.

| Format, COPY sessions | COPY + commit | Build 17 indexes | Storage replay | Individual totals, in order |
|---|---:|---:|---:|---|
| Text, 1 | 14.60 / 15.05 / 15.26 | 5.44 / 6.14 / 6.37 | 20.70 / 20.97 / 21.19 | 20.97, 21.19, 20.70 |
| Text, 8 | 4.34 / 4.90 / 4.99 | 5.52 / 5.90 / 7.94 | 10.24 / 10.42 / 12.93 | 10.24, 10.42, 12.93 |
| Binary, 1 | 11.47 / 11.82 / 12.28 | 5.61 / 5.89 / 9.37 | 17.71 / 17.89 / 20.84 | 20.84, 17.89, 17.71 |
| Binary, 8 | 4.39 / 4.48 / 11.18 | 6.08 / 6.54 / 7.33 | 10.47 / 11.02 / 18.52 | 18.52, 11.02, 10.47 |

**The best observed storage replay was 10.24 s.** Its configuration's median was 10.42 s.
Binary reduced wire bytes by 13% and improved one-session COPY. The eight-session ranges
overlap, so the replay provides no basis for replacing text with binary on the parallel path.
Even one binary session took at least 11.47 s before the first index build. The real
single-transaction load adds a serial index phase and deferred checks. Using parallel COPY in the
live graph requires the durable load state, reader gating and recovery in Part A2.

**What reaching 10 s would take.** Keep the first release to the single transaction with
guards on, typed resolution in the loader, and bulk builds after COPY. The 10 s target remains
open. At the best shipped-profile median, the overlapped loader and COPY phase alone took
11.96 s. With about 1.5 s for foreign keys, ANALYZE and publication in the parallel prototype,
the two large phases together need to fit in about 8.5 s. The single transaction has about
1.8 s of deferred checks to fit into its budget as well. With sequential phases, the parallel
mode could allocate 6 s to loader/COPY and 2.5 s to index builds. The measured loader alone takes
about 8 s and the shipped-profile index phase takes 6–8 s. Shaving a link lookup, growing from
eight to twelve COPY sessions, or changing transport alone leaves substantial work over budget.

### Link storage experiments (round 7)

PostgreSQL 18.7 on the 24-logical-core Apple M2 Ultra, private Unix socket, warm filesystem
cache, synthetic round 6 corpus. The storage replay uses 48 text shards per table (1.333 GB
of input); 4, 8, 12 and 16 sessions each process an equal number of shards. The edge export
uses ID ranges to let the partition variants consume the same input. The other four exports
use physical block ranges. Clones retain defaults, generated columns and CHECK constraints.
Each trial starts from a checkpoint. Autovacuum is disabled in the scratch cluster.
The clock includes any index drops, COPY and its commits, logged conversion and attachment
where applicable, and index builds. Exports, creating the empty clone, an explicit checkpoint
and verification sit outside the clock. “Prebuilt” means the indexes already exist on the
empty tables at the start of the load. Every replay checks the five row counts,
an order-independent fingerprint over all edge columns, the number of indexes and final
table persistence. Foreign keys, graph guards, the loader, ANALYZE and feed publication
belong to the full-load trials.

The full-load harness found a trigger restoration error in the live prototype. Its psql
wrapper terminates SQL with a semicolon, which turned the final meta-command into invalid
`\gexec;`. The prototype now executes the generated SQL directly. The full-load trials
below compare the restored trigger states, constraints and indexes to the installed catalog
after each run. The single-transaction trials start with the installed guards enabled.

The baseline uses the shipped settings (8 MB shared buffers, synchronous I/O, 256 kB WAL
buffers, `max_wal_size=1GB`, replica WAL level, full-page writes, `fsync=on` and synchronous commit).
Eight COPY sessions, the 17 installed indexes built after COPY, 1 GB maintenance memory per
index build and two requested parallel maintenance workers are the defaults unless the row
specifies a change. Each row is three shuffled trials, measured in seconds as
minimum / median / maximum.

| Storage replay variant | COPY and commits | Total |
|---|---:|---:|
| 4 COPY sessions | 5.37 / 5.62 / 5.77 | 11.16 / 12.73 / 13.50 |
| 8 COPY sessions (baseline) | 4.59 / 4.62 / 4.82 | 10.73 / 11.77 / 12.55 |
| 12 COPY sessions | 4.67 / 4.79 / 5.17 | 11.44 / 11.56 / 12.78 |
| 16 COPY sessions | 5.22 / 5.65 / 6.62 | 11.80 / 12.04 / 12.80 |
| Drop all indexes on the empty clone, then rebuild | 4.35 / 4.70 / 4.78 | 10.83 / 10.93 / 11.06 |
| Keep all five edge indexes through COPY | 5.63 / 5.72 / 6.54 | 10.54 / 10.76 / 13.05 |
| Submit deferred builds largest first by index bytes | 4.34 / 4.98 / 5.10 | 12.73 / 13.11 / 14.57 |
| Build indexes serially per table, with tables in parallel | 4.57 / 5.01 / 5.13 | 12.06 / 12.81 / 12.95 |
| 64 MB maintenance memory per build | 4.32 / 4.76 / 5.94 | 11.35 / 12.77 / 14.97 |
| 256 MB maintenance memory per build | 4.34 / 4.39 / 5.36 | 11.26 / 11.59 / 13.26 |
| Asynchronous COPY commits plus synchronous publication fence | 4.42 / 4.42 / 4.64 | 12.01 / 12.28 / 12.63 |
| zstd WAL compression | 4.37 / 4.42 / 4.96 | 8.68 / 9.49 / 9.59 |
| Five unlogged tables, then parallel `SET LOGGED` | 2.36 / 2.43 / 2.49 | 12.80 / 13.36 / 13.39 |
| Reorder edge columns by alignment | 4.17 / 4.60 / 4.76 | 10.97 / 11.63 / 13.52 |
| Omit `edge_in`, `edge_out` and `edge_association_key` | 4.50 / 5.24 / 6.45 | 11.99 / 13.46 / 13.97 |
| Eight logged edge ID range partitions, one per COPY stream | 4.49 / 4.64 / 5.05 | 11.81 / 12.12 / 12.16 |
| Eight unlogged edge leaves, convert to logged and attach | 4.98 / 5.07 / 5.29 | 11.82 / 12.04 / 13.07 |

zstd reduced median WAL volume from 1.93 GB to 1.13 GB and median requested checkpoints
from three to two. The index phase fell from 7.18 s to 4.63 s. The eight- and twelve-session
totals overlap. Sixteen sessions made COPY slower than eight in all three runs.
Dropping the indexes took 15–17 ms, so the different drop-and-rebuild total shows the
size of the timing variation around the deferred baseline. Reordering kept the column
types and reduced the edge heap from 39.22 MB to 36.67 MB. Loading all five tables unlogged
cut the COPY median by 2.19 s, then the rewrite alone cost 4.45 / 4.51 / 4.62 s.
Converting and attaching only the edge leaves took 0.31 / 0.31 / 0.36 s with
the other four tables still logged.

The follow-up replay repeated the baseline and timed cleaning the GIN pending list when
indexes stayed in place. Building the constraint indexes separately uses concurrent
sessions with ordinary `CREATE UNIQUE INDEX`, then installs the original PK and UNIQUE
constraints with `ADD CONSTRAINT ... USING INDEX`. [PostgreSQL 18 ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html)

| Follow-up on the shipped profile | Storage replay |
|---|---:|
| Repeat 8-session baseline | 11.30 / 11.61 / 12.56 |
| Keep all 17 indexes, with final GIN cleanup | 10.66 / 10.84 / 11.64 |
| Keep all 17 indexes plus zstd, with final GIN cleanup | 9.57 / 10.03 / 10.43 |
| Build unique indexes separately, then attach constraints | 15.66 / 17.73 / 18.58 |
| Build unique indexes separately, then attach constraints, with zstd | 10.59 / 11.12 / 13.80 |
| lz4 WAL compression, deferred builds | 9.97 / 10.51 / 10.87 |
| zstd WAL compression, deferred builds, 12 COPY sessions | 8.77 / 9.44 / 10.34 |
| `wal_skip_threshold=0`, replica WAL level | 11.02 / 11.65 / 12.55 |

The combined host profile sets `shared_buffers=512MB`, `wal_buffers=16MB` and
`max_wal_size=4GB`, retaining synchronous I/O, replica WAL level, full-page writes,
`fsync=on` and synchronous commit. No timed storage trial on this profile requested
a checkpoint. Its fastest replay retained all 17 indexes with deferred builds and used
eight streams. zstd reduced WAL from 998 MB to 866 MB in that comparison, while the
median replay went from 6.96 s to 7.42 s.

| Combined host profile | COPY and commits | Storage replay |
|---|---:|---:|
| 8 COPY sessions, deferred builds | 3.91 / 4.11 / 4.36 | 6.82 / 6.96 / 7.12 |
| 12 COPY sessions, deferred builds | 4.30 / 4.76 / 4.81 | 7.60 / 7.66 / 7.83 |
| 16 COPY sessions, deferred builds | 4.34 / 4.38 / 4.49 | 7.03 / 7.29 / 7.32 |
| 8 COPY sessions, deferred builds, zstd | 4.20 / 4.49 / 4.83 | 6.98 / 7.42 / 7.71 |
| 12 COPY sessions, deferred builds, zstd | 4.62 / 4.90 / 5.00 | 7.49 / 7.71 / 7.85 |
| 8 COPY sessions, keep all indexes, zstd | 10.81 / 11.21 / 11.68 | 10.84 / 11.23 / 11.71 |

The host setting isolation runs change one parameter at a time from the shipped profile,
with eight COPY sessions, deferred builds and compression off. The 8 MB combined profile
then raises WAL buffers and the WAL size limit together while keeping the shipped
shared buffers.

| Host setting change | COPY and commits | Storage replay | Median requested checkpoints |
|---|---:|---:|---:|
| Only `max_wal_size=4GB` | 4.31 / 4.68 / 4.92 | 7.24 / 7.74 / 7.96 | 0 |
| Only `wal_buffers=16MB` | 2.39 / 2.40 / 2.42 | 5.69 / 5.74 / 5.90 | 3 |
| Only `shared_buffers=512MB` | 4.82 / 5.22 / 5.28 | 10.55 / 10.80 / 11.29 | 3 |
| `wal_buffers=16MB` and `max_wal_size=4GB` | 2.35 / 2.39 / 2.40 | 5.13 / 5.24 / 5.37 | 0 |
| Same two WAL settings plus zstd and 12 COPY sessions | 2.22 / 2.24 / 2.25 | 5.07 / 5.16 / 5.49 | 0 |

Increasing just WAL buffers yielded the largest isolated replay improvement. Increasing
the WAL size limit alone eliminated timed checkpoint requests and mainly sped index builds.
Increasing shared buffers alone had a smaller effect. The profiles were run in separate
blocks with a restart between them. Their ranges include host drift.

On a repeat with only `wal_buffers=16MB`, storage replay took 5.55 / 5.77 / 5.93 s.
Adding session zstd to that profile took 5.58 / 5.62 / 6.07 s, with median WAL volume
falling from 1.87 GB to 1.32 GB. The fastest observed replay across all profiles was
**5.07 / 5.16 / 5.49 s** with 8 MB shared buffers, 16 MB WAL buffers, a 4 GB WAL
limit, zstd, 12 COPY sessions and all 17 indexes rebuilt.

### Full-load trials with the leading levers

The full trials start from an emptied copy of the same installed graph. They use
`bulk-e3.py --pipeline --stdin --verify none`, 20,000-record chunks and the round 6
patched UMF build with `compact=false`. The clock includes loader validation and key
derivation, COPY, index maintenance, foreign-key validation, ANALYZE, staging file
cleanup and publication. zstd applies to COPY and index-build sessions. A retained
GIN index has its pending list cleaned before publication. Catalog and row checks
sit outside the clock.

| Shipped server settings, guards off during COPY | Loader + COPY | Index work | Full load |
|---|---:|---:|---:|
| 8 COPY sessions, deferred builds | 10.78 / 11.23 / 11.97 | 5.59 / 6.05 / 7.94 | 18.34 / 18.40 / 21.56 |
| 16 COPY sessions, deferred builds | 11.66 / 12.19 / 12.72 | 7.96 / 8.07 / 8.34 | 21.63 / 21.80 / 22.33 |
| 12 COPY sessions, deferred builds, zstd | 10.69 / 11.17 / 12.51 | 4.04 / 4.94 / 5.05 | 17.30 / 17.64 / 18.21 |
| 8 COPY sessions, keep all indexes, zstd | 15.37 / 16.10 / 16.43 | 0.02 / 0.02 / 0.02 | 19.85 / 20.74 / 21.86 |

The shipped full-load comparison used eight loader threads throughout. Keeping indexes
through COPY moved the work into the overlapping phase and led to a slower full load.
Foreign-key validation in that variant also took 2.94 s median, against 0.91 s for
12 COPY sessions with deferred builds and zstd. The comparison retains and verifies
both inbound FKs from the other tables in the final schema.

| Combined host profile | Loader + COPY | Index work | Full load |
|---|---:|---:|---:|
| 8 loader threads and 8 COPY sessions | 8.91 / 9.09 / 9.16 | 2.74 / 2.76 / 2.88 | 13.25 / 13.27 / 13.32 |
| 8 loader threads, 12 COPY sessions, zstd | 8.84 / 9.08 / 9.40 | 2.75 / 2.80 / 3.27 | 13.19 / 13.47 / 13.68 |
| 12 loader threads and 12 COPY sessions | 9.12 / 9.92 / 11.06 | 2.71 / 2.78 / 2.85 | 13.27 / 14.07 / 15.39 |
| 12 loader threads and 12 COPY sessions, zstd | 8.94 / 9.19 / 9.97 | 2.71 / 2.75 / 2.75 | 13.12 / 13.41 / 14.15 |
| Guards on, one transaction, 8 loader threads, zstd | 18.10 / 18.37 / 18.64 | 6.27 / 6.32 / 6.36 | 27.58 / 27.89 / 28.29 |

Reducing the chunk to 5,000 records lets COPY start earlier. In the matched 12-loader,
12-COPY comparison with compression off, the overlapped phase dropped from 9.92 s to
6.62 s median while index time held at 2.78 s. Eight COPY streams gave the lowest
full-load median with the smaller chunks. The timings include durable commits and
restoring all 17 indexes, foreign keys and guard states.

| Combined host profile, 5,000-record chunks | Loader + COPY | Index work | Full load |
|---|---:|---:|---:|
| 12 loader threads and 8 COPY sessions | 5.99 / 6.06 / 6.27 | 2.71 / 2.75 / 2.83 | **10.12 / 10.24 / 10.60** |
| 12 loader threads and 12 COPY sessions | 6.27 / 6.62 / 6.81 | 2.67 / 2.78 / 2.80 | 10.37 / 10.79 / 11.05 |

A separate load with the 10.24 s configuration passed the stored SQL checks and the
Rust audit for all 400,498 records, with no findings. The observed storage floor on
this profile was **6.82 / 6.96 / 7.12 s**. The full result is close to 10 s and still
exceeds the strict 10 s deadline. It uses the experimental parallel writer. Shipping
that mode requires the durable load state, reader gating and crash recovery in
ADR-014 Part A2 as well as the host memory qualification. The guards-on single
transaction remains the first implementation.

The 8 MB combined WAL profile ran the same 12-loader, 8-COPY, 5,000-record
configuration in **10.33 / 10.59 / 10.79 s**. Loader plus COPY took
5.92 / 6.07 / 6.30 s and index builds took 2.76 / 2.87 / 2.88 s.
It retains the shipped shared-buffer size and comes within 0.35 s of the 512 MB
profile's full-load median. Both require Linux PSS measurements before a first-start
memory claim.

Raising only WAL buffers on the 8 MB profile gave full-load times of
10.67 / 10.91 / 11.08 s with zstd off and 10.61 / 11.01 / 11.07 s with it on,
using the same 12-loader, 8-COPY, 5,000-record configuration. Compression
made the largest difference with the default small WAL buffers. Deferred index
builds, larger WAL buffers, and earlier COPY overlap account for the strongest
repeatable gains. Narrower edges, fewer edge indexes, partitioning, async commits,
and unlogged staging provided no sufficient gain to warrant a layout or durability
change.

`synchronous_commit=off` may lose recently acknowledged commits after a crash. The
replay tests it on COPY transactions and includes a logged synchronous commit after all
streams complete. A live loader would have to gate publication on that durability point
and be able to abort or restart an interrupted load. WAL compression preserves the
configured durability and replication level. PostgreSQL can set it per session with
the required privilege and codec support. `wal_skip_threshold` applies at
`wal_level=minimal` to transactions that create or rewrite a permanent relation. The
shared tables in this parallel replay are created before the COPY transactions and use
`wal_level=replica`. `max_wal_size` is a host reload setting. `wal_buffers` and
`shared_buffers` require a host restart. [PostgreSQL 18 WAL settings](https://www.postgresql.org/docs/18/runtime-config-wal.html)

Unlogged staging is disposable until the logged rewrite commits. The measured attach
uses logged leaves with matching range CHECKs, so an interrupted load can discard its
stage and a published partition can survive a crash. Direct COPY into a leaf would need
its own guard and access checks. Edge ID range partitioning can keep both installed
unique keys, which include edge ID, but endpoint lookups can span all leaves. Reordering
edge columns preserves their types and values and still requires a layout migration.
Removing the three nonunique edge indexes leaves the keys intact and would change
forward, inverse and association lookup plans. Each layout needs read, write and
installation parity before adoption. [PostgreSQL 18 partitioning](https://www.postgresql.org/docs/18/ddl-partitioning.html)

The Linux PSS run is a separate qualification step. On a quiet Linux host with PostgreSQL
18.7 and the same synthetic corpus, sample `Pss:` from `/proc/PID/smaps_rollup` throughout
the full load through the real host driver, starting before the postmaster and client
warm-up. Sum each sample across the postmaster and its children, the loader, the driver
and COPY clients, including transient index workers. Report the peak simultaneous sum
against the 1,200 MB first-start gate and repeat the timings for the shipped and candidate
profiles with full durability. The Weft audit and optional in-database comparison stay
outside the load deadline.

## Decisions for the owner

1. **Direction:** accept app-side validation for the bulk path (the first step needs only the
   single-transaction mode and the UMF evaluator). The proposed ADR-014 lists the contracts to
   amend for bulk-loader key encoding. Ordinary groups and imports keep database key derivation.
2. **Build order and target (decided, item 124).** Build the guards-on single transaction first.
   The 10 s target covers the full link corpus. Report it as unmet until a complete load qualifies.
3. **Performance follow-up.** Decide whether to qualify the parallel writer and the tuned host profile
   after the one-transaction implementation. The 10.24 s median requires reader gating, a durable load
   record and crash recovery before the parallel writer is eligible to ship.
4. **Server settings.** Decide whether to qualify the 8 MB combined WAL profile alongside the
   512 MB profile on Linux. Raising the WAL size limit changes disk and recovery budgets. Decide
   whether to make session zstd available on the shipped server profile where codec support
   and parameter permissions permit it.
5. **UMF change:** approve sending the [request](umf-prepared-evaluator-request.md).
6. **Weft:** the audit's operations, proposed upstream (three jobs).
7. **Small-change path:** keep in-database checking; ADR-014 Part B lists the gates for moving it. Key lookups,
   backfill and rebind stay in the database until a separate ADR designs them.

## Slices

Each slice is one Qwen4 job (at most 5 files and about 250 lines) with its own test. Dependency order is the
order listed; a slice depends on the letters in brackets.

- **U** UMF prepared evaluator (UMF repository; the request; two-PR fallback in the request).
- **S1a** Differential corpus: catalog and records for every value family, facet, collection and non-string key
  component (fixtures only).
- **S1b** Differential harness: UMF evaluator against the PL/pgSQL on every S1a case, plus the loader rows against `ApplyBatch`, as a CI
  test [U, S1a]. This is ADR-014's acceptance gate.
- **L1** Generic catalog reader in the loader: types, keys, properties and relationships from the installed catalog (replaces the
  hard-coded four types), the stored-document read and digest check, the canary key check [none].
- **L2** Loader record path: validate, derive key, build object, bucket and guard rows for any type [U, L1].
- **L3a** Loader item text and edge rows, with typed link-end resolution from the node map. Include
  missing, duplicate and wrong-type end fixtures [L2].
- **L3b** Enforce `LOADER_NUL_REFUSED` and the UMF version check against the marker, with refusal fixtures [L3a].
- **T1** COPY-over-STDIN transport: chunk stream from the loader to `COPY FROM STDIN` on the owner connection (Python) [L3b].
- **H1** Python load driver, single-transaction mode: lock, emptiness check, `copy_begin`, drop, stream, build, `copy_end`, commit [T1].
- **H2** Crash and cleanup tests: failure at every phase leaves the empty graph; reader blocks and sees the graph at commit; writer lock [H1].
- **P1** Package the Rust loader with the Python wheel and a CI job that builds it with the pinned UMF dependency (replacing the
  `../../umf` path) [L3b].
- **Scalar cells only.** The shipped loader renders scalar cells only while Part A stays experimental:
  collections refuse every present cell with `LOADER_CELL_FAMILY_UNSUPPORTED`, temporal values fail UMF record
  evaluation (`LOADER_RECORD_REFUSED`) before any cell renders, and `ApplyBatch` still accepts both families.
  Until the S1b differential corpus covers every family and ADR-014 Part A is in force, loads needing collections
  or temporal values take the small-change path. Stated also in `loader/README.md`.
- **M1** Run the link-corpus benchmark through the shipped Python driver, three interleaved repetitions per configuration.
  Report phase min/median/max, row counts and Linux PSS (benchmark driver and result summary) [H2, P1].
- **M2** Extend the storage replay on the qualification host with WAL byte counts and per-table index
  timings. Use those phases to locate the cost a driver or storage change would need to remove [M1].
- **M3** If the remaining budget warrants it, prototype a native binary STDIN encoder and compare against text on identical
  rows. Include the differential on the same fixtures. Schedule a subsequent acceptance slice only if the full timed load earns it [M2, S1b].
- **A1** Audit runner and SQL checks in Truss, with the receipt count recorded by the loader [H1].
- **W1, W2, W3** Weft: read operation for stored records (W1); check step with UMF's evaluator and key encoder, needs U (W2);
  sampling parameter and findings format (W3). Three jobs in the Weft repository.
- **A2** Audit defect suite as a CI test, including defects chosen by a second author [A1, W2].
- **F1–F4** Fast mode, gated on an owner decision and the link measurements [M1]. F1 adds the load-state table and
  installation inventory. F2 adds begin, end and abort with takeover tests [F1]. F3 adds the reader gate to graph entrypoints
  and regenerates their closure evidence [F2]. F4 wires up bounded COPY sessions and tests the feed and crash recovery [F3].
  Split F3 by entrypoint group if its generated files would take it over five.
- **G1a** Expose the prepared evaluator through the UMF WASM ABI with an ABI test [U].
- **G1b** Add the Go wazero binding and its fixture test [G1a]. Split generated bindings or packaging
  into follow-on jobs if they exceed the five-file cap.
- **G2** Wire the Go loader driver to the binding [G1b].
- **D1** Move small-change value validation and rendering one host and one operation family at a time
  (ADR-014 Part B, gates G1 to G4). Use separate jobs for the host call and parity test, then each
  SQL routine file with its closure evidence. Split manifest and migration changes into follow-on jobs
  as needed. Include tests and generated files in each five-file cap.
- **D2** A separate ADR for database-owned key derivation in lookups, backfill, rebind, imports and ordinary groups (no code).

No throughput claim goes in README until CI exercises the mode (AGENTS.md); until then it is experimental.
