# Bulk load for an initial graph load

**Status** Design for owner review, with measurements and a prototype. No library change ships
with it. Owner target: 100,000 documents in 10 seconds. `ApplyBatch` today: 258 to 308
documents per second (325 to 390 s for 100,000). This mode is separate from the small-change path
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
Scripts and raw output: `scripts/measure-bulk-load/` (`results-round5-2026-12-15.txt` is the
evidence for this version; round 3 is the earlier run set; rounds 1 and 2 are PL/pgSQL pipelines).

## Short answer

Owner direction: Postgres only stores. Validation, key derivation and rendering run in the loader with
the UMF native (Rust) library, in parallel; rows go in by `COPY FROM STDIN`; an audit checks stored data
afterwards. Seconds, minimum / median / maximum, with the runs each range pools:

| 100,000 documents | Shipped server (8 MB buffers) | 512 MB profile |
|---|---|---|
| Nodes only, round 5 | 9.72 / 10.30 / 14.82 (10 runs: 5 file + 5 stdin) | 7.95 / 8.49 / 8.91 (6 runs: 3 + 3) |
| Nodes only, round 3 | 8.59 / - / 9.92 (5 runs, loader-then-COPY and pipelined N=8) | 7.67 / - / 8.61 (5 runs) |
| With links, round 5 | 21.80 / 22.66 / 24.19 (6 runs: 3 file + 3 stdin, N=8) | 14.74 / 15.71 / 17.32 (10 runs: 5 + 5, N=12) |
| With links, round 3 | 19.05 / - / 21.44 (9 runs: N=8, 12, 16 at 3 each) | 11.67 / about 13.5 / 15.68 (9 runs: N=8, 12, 16 at 3 each) |
| With links, PL/pgSQL set-based (round 2) | 28.0 to 30.5 | 20.2 to 23.0 |

Round 5 ran on a busier machine and with the loader built for the mode UMF will export
(`compact = false`, see the request); compare within a round, not across. **Reading it honestly:**

- **Nodes only on the shipped settings is at the edge of 10 s, not under it:** median 10.3 s, 3
  of 10 runs above 10.4 s. The margin is about 3% against 20% noise. The 512 MB profile reaches 8 to 9 s.
- **With links the 10 s target is not met by any configuration.** Round 3's best was 11.67 s, round
  5's 14.74 s, both on the 512 MB profile.
- **The 512 MB profile is not accepted**: its memory against the 1,200 MB first-start gate is not
  demonstrated (see "Memory"). Do not quote its 13 to 16 s as the product figure; the shipped
  settings give 19 to 24 s with links.
- The cost with links is storage work in Postgres (COPY of 400,498 rows into five tables, 17 indexes,
  FKs), not validation. The recommended design reaches these numbers without shadow tables.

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

1. **Begin.** Take the writer lock (`pg_try_advisory_lock` on the existing writer key). Open a
   transaction. Verify the five written tables are empty and no key reservation exists; refuse with a
   named error otherwise. Read the stored UMF document from `schema_doc`, check its digest (ADR-004),
   check the loader's UMF version against the installation marker, derive a canary key per type with UMF
   and with the in-database function and compare, and refuse on any difference. Call
   `copy_begin`. Drop the indexes and constraints of the five tables (and the two foreign keys from other tables).
2. **Load.** The loader validates each record with UMF's evaluator, derives the key tuple with UMF's key
   encoder, checks link ends against an in-memory key map, renders the five tables' rows (item xid = this
   transaction's xid) and writes COPY text in chunks. The host sends each chunk with `COPY FROM STDIN`
   on the same connection while the loader produces the next (pipelined). The loader refuses a string
   containing NUL before it does anything else (`LOADER_NUL_REFUSED`).
3. **Build.** `SET CONSTRAINTS ALL IMMEDIATE` (fires the deferred commit checks; `CREATE INDEX` refuses
   while trigger events are pending), rebuild indexes and foreign keys, ANALYZE.
4. **End.** `copy_end`, commit, release the lock.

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

**That is about 2x slower, and 28 s with links is still 12 times faster than `ApplyBatch`.** Recommendation:
build this mode first (it needs no new database object). The owner decides whether the second mode
below is worth its machinery.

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

### Measured (seconds, one run per entry in `results-round5-2026-12-15.txt`)

Phases, round 3, links, 512 MB profile, pipelined N=8: loader plus COPY 8.1 to 9.6, index build 2.6 to
3.3, foreign keys 0.75, triggers and ANALYZE 0.4. Shipped: loader plus COPY 11.3 to 11.8, index build 6.1 to 7.6.
Round 5, links, 512 MB, guards off: loader plus COPY 10.1 to 12.1, index build 2.7 to 3.7, FKs 0.7 to 1.8.
The loader alone takes 40.4 s on one thread with value validation and 20.6 s without (**0.049 ms per record for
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
transaction: every one was caught by at least one half, but by different ones. Deleting an object, bucket, item,
guard or edge row, a wrong guard hash and a duplicated object and bucket were caught by the SQL checks only; swapping two
edges' targets and changing an item's text without its props were caught by the Rust check only; swapping the ids of two
documents was caught by both (205 endpoint-type findings; edge ends differ). Deleting a whole record from all five tables is
caught only by the receipt count (and by the orphan-edge check when the node had edges). The earlier "6 of 6" was a unit
test of single-cell mutations the author designed, not a detection rate. **What escapes:** common-mode UMF bugs;
a record deleted from all five tables when there is no receipt count.

**Weft.** Not yet possible: Weft compiles requests and never executes. It lacks (1) a read operation for whole
stored records, (2) a check step that runs UMF's evaluator and key encoder, (3) the prepared evaluator, (4) sampling.
These are separate jobs in three repositories (slices below).

**The gate.** In-database validation is removed only after the audit has run clean on the differential corpus,
passes this defect suite and a suite with defects someone else chose (ADR-014 gate G1).

## The 926 second run

Round 2's single N=4 link phase took 926 s against 7 s at N=8. **Cause found:** the link
statement joins a materialized common table expression of distinct link ends
(`ends`, with `jsonb` equality) to the staged links. `EXPLAIN` shows an estimate of 378 rows
for it against about 75,000 real, so the planner picks nested loops over the expression: the
work is quadratic in the range size and flips with it. With `enable_nestloop=off` the same N=4 run's link phase took
**9.62 s**. The recommended design has no per-session SQL join (the loader resolves ends in
memory), so the defect does not carry over; any SQL link path must stage the ends in an analyzed table.

## Cheap levers for the with-links time (round 4)

Measured on the 100,000-document, 3-links corpus, 512 MB profile, 3 to 4 runs each
(`results-round4-2026-12-15.txt`). **None paid, so none is kept** and the recommended design is
unchanged at 11.7 to 15.7 s (12 to 13 s typical on this machine).

| Lever | Result |
|---|---|
| `STORAGE EXTERNAL` on `object.props` and `graph_copy_item.item` | **Worse**, +1.5 s (more bytes written; pglz was not the limit) |
| Unlogged tables during load, then `SET LOGGED` | COPY 4.5 s faster, but `SET LOGGED` takes 5.9 to 6.4 s: **net +3 s**. Leaving them unlogged is not crash-safe |
| Index build order (heaviest first), more maintenance workers, one session per FK | No change; effects (up to 0.2 s) are smaller than the 2 s drift between run sets |
| COPY order, deferring FK checks to one validation at the end | Already the design: no indexes during COPY (order irrelevant), FKs built at the end (0.5 to 0.9 s) |
| Skip WAL (`wal_level=minimal` with a table truncated in the same transaction) | Not applicable: COPY runs in separate sessions |

The floor with links is the COPY of 400,498 rows (8 to 9 s while the loader also runs) plus the
2.5 s index build; the remaining ideas (fewer indexes on the bulk path, building the 17th
index, `object_key_query_string_order` at 2.6 s alone, more loader cores) change the schema or
need a quiet machine and are not recommended without an owner decision.

## Decisions for the owner

1. **Direction:** accept app-side validation for the bulk path (the first step needs only the single-transaction mode
   and the UMF evaluator). ADR-014 is proposed; it **reverses** the 2026-10-15 rule that ordinary calls do not
   require client key encoding, so it lists every contract to amend.
2. **Guards:** single transaction (about 28 s with links, no new database object, no crash recovery) or the fast
   mode (about 15 s, five new database objects and a read-routine change). Recommendation: single transaction first.
3. **Target:** 10 s is at the edge for nodes only on shipped settings (median 10.3 s) and is not met with links by any
   configuration measured. Say whether the target means nodes only, or authorizes schema-level experiments (fewer
   indexes on the bulk path, more loader cores).
4. **512 MB profile:** needs a Linux PSS run against the 1,200 MB gate before it is offered.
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
- **L3** Loader item text and edge rows, link end resolution, `LOADER_NUL_REFUSED`, UMF version check against the
  marker [L2].
- **T1** COPY-over-STDIN transport: chunk stream from the loader to `COPY FROM STDIN` on the owner connection (Python) [L3].
- **H1** Python load driver, single-transaction mode: lock, emptiness check, `copy_begin`, drop, stream, build, `copy_end`, commit [T1].
- **H2** Crash and cleanup tests: failure at every phase leaves the empty graph; reader blocks and sees the graph at commit; writer lock [H1].
- **P1** Package the Rust loader with the Python wheel and a CI job that builds it with the pinned UMF dependency (replacing the
  `../../umf` path) [L3].
- **A1** Audit runner and SQL checks in Truss, with the receipt count recorded by the loader [H1].
- **W1, W2, W3** Weft: read operation for stored records (W1); check step with UMF's evaluator and key encoder, needs U (W2);
  sampling parameter and findings format (W3). Three jobs in the Weft repository.
- **A2** Audit defect suite as a CI test, including defects chosen by a second author [A1, W2].
- **F1, F2** Fast mode (only if the owner wants it): load-state table and `begin`, `end`, `abort` routines with recovery (F1); read-routine
  check, closure-hash regeneration and live-mode feed tests (F2) [H1].
- **G1** UMF binding for Go (WASM through wazero), then **G2** Go loader driver [U, G1].
- **D1** Small-change path moves out of the database, per host and per routine file (ADR-014 Part B; gates G1 to G4).
- **D2** A separate ADR for key lookups, backfill and rebind (no code).

No throughput claim goes in README until CI exercises the mode (AGENTS.md); until then it is experimental.
