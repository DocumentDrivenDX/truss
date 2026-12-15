# Bulk load for an initial or large graph load

**Status** Design for owner review, with measurements and a prototype. No library change ships
with it. Owner target: 100,000 documents in 10 seconds. `ApplyBatch` today: 258 to 308
documents per second. This mode is separate from the small-change path of
[graph-apply-batch-set-based.md](graph-apply-batch-set-based.md). Figures were measured on one
machine on 2026-12-15 (Apple Silicon, 24 logical cores, other users' load average 10 to 11, so
expect about 20% noise). Scripts and raw output: `scripts/measure-bulk-load/`
(`results-round3-2026-12-15.txt` is the evidence for this version; rounds 1 and 2 are the earlier
PL/pgSQL pipelines). Corpus: 100,000 documents, 500 folders and 299,998 links (3 per document),
four record types: 400,498 records.

## Short answer

Owner direction: Postgres only stores. Validation, key derivation and rendering run in the
loader with the UMF native (Rust) library, in parallel; rows go in by COPY; an audit checks
stored data against the contract afterwards.

| 100,000 documents | Shipped server | 512 MB bulk profile |
|---|---|---|
| Nodes only (100,500 records), app-side | **8.6 to 9.9 s** (5 runs, median 9.1) | **7.7 to 8.6 s** (5 runs) |
| With 3 links per document, app-side, pipelined | 19.0 to 21.4 s (9 runs) | **11.7 to 15.7 s** (9 runs) |
| With links, PL/pgSQL set-based (round 2) | 28.0 to 30.5 s | 20.2 to 23.0 s |

So **10 s is met for nodes only, even on the shipped settings, and is not met with links**:
the closest run was 11.7 s on the 512 MB profile. The cost with links is storage work in
Postgres (COPY of 400,498 rows into five tables, 12 to 17 indexes, FKs), not validation.
The simplest design below reaches these numbers; the shadow-table machinery of the earlier
versions bought no seconds.

## Why the current path validates in PL/pgSQL

Plain version for the owner. (1) UMF semantics live in UMF's Rust and JavaScript libraries, but
the Python wheel embeds a JavaScript engine and no Go or SQL-side caller could reach the Rust
library, so ADR-003 and the owner decision of 2026-10-15 put key derivation and cell checks in
the database as PL/pgSQL "native realizations" of UMF's grammar: any writer that goes through
the installed routines gets the same keys and the same refusals. (2) The small-change path
checks, derives keys, renders and writes in one transaction under the writer lock, so a bad
change refuses atomically. (3) Those routines are also a second implementation of UMF (five SQL
files of about 1,800 lines in all hold them, and 16 runtime SQL files call them, including reads and
key lookups), which is what ADR-003 says Truss must not define: the PL/pgSQL is the competing
validator, and the UMF crate is the owner. On speed the two are equal: the installed routines
cost 0.053 ms for a document's values and 0.030 ms for its key (warm, set-based), and UMF native
costs 0.045 ms and 0.033 ms. The app-side path wins because it uses more cores and does not
compete with storage work for the database's CPU.

**The small-change path** should keep in-database checking for now: the cost per change is
about 0.08 ms of a several-millisecond change, so moving it out saves nothing measurable.
It should move out later, as the owner's end state requires, only after the audit exists
(section "Audit") and every host can reach the UMF native library (Go has no binding today;
UMF's WASM build through wazero, as for Weft, is the likely route).

## The simplest design (recommended)

For an empty graph (or a whole-graph replacement under the Replace contract), in one loader
process plus S COPY sessions:

1. **Begin.** Take the writer lock (`pg_try_advisory_lock` on the existing writer key, held for
   the load), record a load row `loading`, open a transaction that owns the xid, and, on the empty
   live tables, disable the guard triggers and drop the indexes and constraints (the two foreign
   keys from other tables are re-added at the end).
2. **Load.** The loader (Rust, UMF native library, T threads) reads the documents and links,
   validates each record with UMF's record-value evaluator, derives the key tuple with UMF's
   key encoder, checks link ends and endpoint types against an in-memory key map, renders the
   five tables' rows (object, key bucket, key guard, edge, item; item xid = the open
   transaction's xid) and writes them in chunks. S sessions `COPY` each finished chunk
   into the live tables while the loader continues (pipelined).
3. **Build.** Rebuild the indexes (one session per index), foreign keys and ANALYZE; restore
   the triggers to their recorded states.
4. **End.** In the open transaction call `copy_begin`, `copy_end`, mark the load `loaded`, commit
   and release the lock. The commit is the one feed transaction that carries all items.

Any failure before step 4: `TRUNCATE` the five tables (the graph was empty by precondition),
restore triggers and constraints, and mark the load `failed`. A crashed loader leaves a `loading`
row and no lock: the next start does the same cleanup. The prototype is `bulk-e3.py --live`
with `umf-loader` (`scripts/measure-bulk-load/`).

**Reader behaviour.** Rows become visible to the feed and to reads as COPY sessions commit,
before the final commit, while the graph is not yet complete and has no indexes. For an initial
load that is acceptable if the host refuses graph reads while a load is `loading`; say so in the
contract. A store that must stay readable and consistent during a load needs the shadow-set
add-on below.

### Measured, simplest design (seconds; one run per line in the results file)

| Variant | Shipped | 512 MB profile |
|---|---|---|
| Nodes only, loader then COPY | 8.59, 9.02 | 8.58, 8.61 |
| Nodes only, pipelined, N=8 | 9.11, 9.88, 9.92 | 7.67, 7.73, 8.21 |
| Links, loader then COPY, N=8 | 20.96 to 23.12 (3) | 15.93 to 17.33 (3) |
| Links, pipelined, N=8 | 19.05 to 20.37 (3) | 12.77 to 13.50 (3) |
| Links, pipelined, N=12 | 19.34 to 21.44 (3) | 13.42 to 15.68 (3) |
| Links, pipelined, N=16 | 19.14 to 21.16 (3) | 11.67 to 13.62 (3) |
| Links, keys only (unmodified UMF, no value check), loader then COPY | 19.53 to 20.33 (3) | 14.16 to 15.34 (3) |

Phases, links, 512 MB profile, pipelined N=8: loader plus COPY 8.1 to 9.6, index build 2.6 to
3.3, foreign keys 0.75, triggers and ANALYZE 0.4. Shipped: loader plus COPY 11.3 to 11.8, index
build 6.1 to 7.6. The loader alone (reading from disk, writing COPY files) takes 38.99 s on one
thread, 7.65 s on 8 and 4.94 s on 16; without value validation 25.87, 5.33 and 3.63. The pure
COPY floor with ten sessions was 1.7 to 2.0 s for the 100,500 node rows (round 2).
**Not yet tried**: `STORAGE EXTERNAL`, unlogged shadow tables and 24 sessions, which round 1 showed
saving 0.5 to 5 s on nodes; they are the first things to try for the 10 s link target.

**Memory** (RSS summed over the postmaster tree and the loader, sampled every 0.2 s, against
the 1,200 MB first-start gate; the client column is the loader plus the Python driver). Shipped server, links, pipelined: N=8 845 to 892 MB (server 709 to 740, loader and
driver 212 to 218), N=12 845 to 892 MB, N=16 851 to 886 MB (client 326 to 333): inside the gate.
Nodes only: 526 to 607 MB. For the 512 MB profile the sum (2.5 to 4.6 GB) counts shared buffers
once per session and says nothing about real use; it is at least 512 MB of buffers plus the
figures above. Whether that profile fits the gate is open.

### What each extra piece buys

Each piece of the earlier design, what it buys, and the simplest alternative.

| Piece | Seconds it buys | Guarantee it buys | Alternative and its cost |
|---|---|---|---|
| Shadow set plus swap at publish | none: swap runs 11.8 to 13.1 s against live 13.4 to 15.7 (512 MB), 19.0 to 19.6 against 19.3 to 21.4 (shipped); FKs validated on the shadow set cost 0.8 s more | Readers never see a partial graph; a failed load leaves the live graph untouched | Live COPY into the empty graph; `TRUNCATE` on failure. Cost: partial visibility during the load. The swap also drops 9 functions silently (below), queues readers behind an `ACCESS EXCLUSIVE` lock for as long as any open transaction holds the tables (measured 2.39 s wait for a reader), and ends repeatable-read snapshot isolation across the swap |
| Session advisory lock plus durable load row plus takeover | none | Crash recovery of the writer role; stale-load cleanup | Keep it: it is one lock and one row, and the live variant needs it for the `TRUNCATE` cleanup |
| In-database full verify | none; costs 5.7 s | Every stored row recomputed and compared | The audit below, on demand |
| Weft control operations (begin, build, verify, publish) | none | none | Plain SQL from the loader; Weft's role is the audit |
| Staging tables, SQL validation in N sessions | none: slower (round 2: 20 to 30 s) | Validation by the installed routines | App-side loader |

**The swap hazard, measured.** `DROP TABLE ... CASCADE` silently drops nine functions (eight
taking the `truss.object` and `truss.edge` row types, and `graph_changes_answer`). Recreating
them from `pg_get_functiondef` is not a fixed point: `graph_changes_answer`, a `BEGIN ATOMIC`
function, gains `AS int8` on one column, which would change the definition hash that the
closure check pins. The prototype recreates it from its install source, after which all nine are
identical before and after. A swap add-on must do the same.

## Equivalence: the app-side output equals the in-database output

The differential test compares, for every record, the rows an app-side load wrote with the
rows the existing path wrote:

- 10,000-document corpus (40,098 records), app-side live load against `ApplyBatch`: item text,
  object props, key bucket and guard rows 40,098 of 40,098, edges including end keys 29,998
  of 29,998 (`compare-ref.sql`).
- 100,000-document corpus (400,498 records), app-side load against the PL/pgSQL set-based
  pipeline: all five tables 400,498 of 400,498 and 299,998 of 299,998 edges. Keys are UMF's
  encoder output; item text is rendered in the loader with PostgreSQL `jsonb` text ordering.
- Value validity (`diff-values.py`): 14 cases (ordinary, empty, astral, combining, 70,000
  characters, CR/LF/tab, U+2028, U+FFFE, wrong-family carriers, unknown field): 13 agree.
  **One differs:** a string containing NUL. UMF accepts it, PostgreSQL refuses it in
  `jsonb` (`unsupported Unicode escape`). A loader must refuse NUL itself, or the COPY fails
  the load, which is the correct refusal but a different message. Not covered: integer,
  decimal, timestamp, date and binary properties, facets, arrays and maps (the corpus is
  string-only), lone surrogates (JSON cannot carry them to the loader), and key components other
  than strings. Slice 0 adds them before any amendment lands.

## UMF's native library: what it provides and what is missing

- **Key tuples** (`prepare_core_key_tuples`, then `encode_hex` per key): 33 microseconds per key
  per thread, with the source validated once. This is what the loader uses.
- **Record values.** The public record-value operations revalidate the whole UMF document on
  every call: `validate_core_record_values` costs 5.8 ms per record (about 170 records per second per core);
  the dataset validator, which also builds receipts, 7 records per second per core (full) and
  24 (compact). With the document validated once, the evaluator
  (`evaluate_core_record_values_body`, `pub(crate)` today) costs **0.045 ms** per record. The
  prototype measured the loader against a local scratch copy of UMF with that one function made
  `pub`; unmodified UMF gives keys only. **UMF must expose a prepared record-value evaluator**
  (source admitted once, then per-record calls without receipts); until then app-side value
  validation is not available from the public API.
- **Build.** The loader is a small Rust program with a path dependency on a UMF checkout
  (`default-features = false, features = ["full-core"]`, UMF's `[patch]` table and lock file).
  Python and Go hosts need a binding: UMF has a Python extension and a WASM build; Go has none.

## Audit (the back-check)

An on-demand operation re-reads stored rows and checks them against the contract, the same code
path as the loader, so there is one source of truth. The prototype (`umf-loader audit`) takes a
dump of the stored rows and for each record re-validates the values with UMF, recomputes the
key tuple and compares it with the stored item key and bucket key, rebuilds the props map from
the item and compares it, and for links recomputes both end keys and compares them with the
edge's endpoints. Uniqueness, referential integrity and NOT NULL stay with the database's own
constraints.

**Measured, 100,000 documents with links (400,498 records):** dump from Postgres 3.3 s; audit
48.7 s on one thread, **9.3 s on 8 threads, 5.6 s on 16**; a 1 in 100 sample takes 1.05 s
(plus a smaller dump). On a clean store it finds nothing. On a store with six injected defects (three
tampered props, an item key cell changed, a wrong-family value inside an item, an edge
re-pointed) it reported every one (`props_differ` 4, `item_key_differs` 1, `bucket_key_differs` 1,
`value_invalid` 1, `edge_target_differs` 1); a seventh defect, a flipped bucket key, was refused
by the database foreign key at write time. A sample finds a single bad row with probability
equal to the sampling fraction, so a sample is a spot check and the full audit is the proof.

**Can it be written in Weft?** Not yet. Weft compiles a request (document, binding, query)
into SQL and checks result rows; it never connects or executes. It lacks (1) a read operation
that returns whole stored records (cells, key bytes, endpoint keys) with decode instructions, (2) a
check step that runs UMF's record-value evaluator and key encoder over those rows, (3) the prepared
evaluator above, and (4) a sampling parameter. With those, the host runs the compiled read,
streams rows to the check and gets findings on any backend, which is the property the owner
asked for. The prototype above is what the check step has to compute and what it costs.

**What the audit proves that the in-database path proved:** every stored record's values are
valid, its keys are the encoder's output for its key cells, its props agree with its item, and
its edge ends agree with its item. **What is lost:** write-time refusal of bad rows by a writer
that is not the app (psql, another language, a bug): the database no longer refuses, the audit
finds it later. That matters little under ADR-008 (the host is trusted and owns the database;
the guard triggers already refuse writes outside the guarded writer). It matters for any
consumer that reads rows directly and trusts them; for those, run the audit after loads and on
a schedule.

## Proposed ADR-003 amendment (text for the owner)

> **Amendment, proposed 2026-12-15 — validation, key derivation and rendering run in the
> writing host.** Writers validate values, derive `umf-key-tuple-v1` keys and render item text with the pinned UMF
> native library; PostgreSQL stores rows and enforces its structural constraints (primary and unique keys,
> foreign keys, NOT NULL, types). This supersedes "Owner-directed database key derivation —
> 2026-10-15" for writes: that decision's reasons (no client encoding that needs a per-key
> receipt, no Bun, no new Weft key API) are met by UMF's prepared key encoder, which returns
> bytes without receipts. UMF remains the only owner of validation and key semantics; Truss
> carries no second implementation, which the installed PL/pgSQL routines were. Conformance is
> a differential corpus (client output equals stored rows) and an on-demand audit written in
> Weft that re-reads stored data and checks it against the contract, in full or sampled. Write-time
> refusal of bad rows by non-host writers is not provided; ADR-008 trusts the host.

**Removal plan and migration cost.** (1) Slice 0 builds the corpus and the audit. (2) Bulk path
goes app-side (this design). (3) Small-change path moves out per host once the host can reach the
UMF library. (4) The routines are then removed: `runtime_graph_batch_values`,
`valid_authored_object_cell`, `canonical_authored_object_cell`, `valid_property_value`,
`valid_scalar_property` and friends, and the key-derivation chain (`derive_catalog_key_tuple`,
`umf_key_*`, `runtime_graph_replace_key`): in `key-derivation.sql`,
`containers.sql`, `temporal-profiles.sql`, `graph-apply-batch.sql` and `graph-replace.sql` (about 1,800 lines
in all, only part of it these routines), called from 16 runtime SQL files. **The expensive part is reads, not writes:** lookups by key, catalog key
backfill and rebind derive key bytes in the database, so each needs the client to send key
bytes or keeps a derivation function. Also: the closure check pins function definition hashes
(regenerate), the installation manifest and migrations change, and the Go host needs a UMF
binding. This is a multi-release migration, not a slice; do the bulk path first because it needs
none of it.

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

1. **Direction:** accept app-side validation for the bulk path now (no amendment needed to
   start; the prototype only needs UMF's prepared evaluator exposed), and the ADR-003 amendment
   above for the end state. The amendment supersedes the 2026-10-15 owner-directed database
   key derivation.
2. **Target:** nodes only is met (8.6 to 9.9 s shipped). With links the measured best is 11.7 s on a
   512 MB bulk profile and the cheap levers (`STORAGE EXTERNAL`, unlogged tables, index and FK
   ordering) did not help; say whether the 10 s goal means nodes only, or authorizes schema-level
   experiments (fewer indexes on the bulk path, more loader cores).
3. **Reader behaviour during a load:** refuse graph reads while `loading` (simplest), or add the
   shadow set and swap (no seconds, more machinery, snapshot caveats).
4. **Bulk server profile** (512 MB, `wal_level=minimal`): it saved 6 to 8 s with links and 0.5 to 1
   s nodes only; named, reversible, out of the default. Its memory against the 1,200 MB
   gate is not measured.
5. **UMF change:** request written ([spec](umf-prepared-evaluator-request.md)); approve sending it. ADR-014 is proposed, awaiting acceptance.
6. **Weft:** the audit's read and check operations (section "Audit"), proposed upstream.
7. **Small-change path:** keep in-database checking until the audit and the host bindings
   exist.

## Slices

Each slice is one job sized for a Qwen4 worker (at most 5 files, about 250 lines) with its own test.

Written, not built: [umf-prepared-evaluator-request.md](umf-prepared-evaluator-request.md) (UMF PR,
slice U) and [ADR-014](adr/ADR-014-app-side-validation-and-key-derivation.md) (proposed; the
ADR-003 amendment text above is its source).

- **U** UMF prepared evaluator (UMF repository; the request spec, about 230 lines in 4 files).
- **S1** Corpus of all property families and facets for the differential test, including NUL and
  surrogate handling (fixtures and one test file).
- **S2** Loader crate on the UMF native library: reads the catalog and documents, validates, derives
  keys, writes COPY chunk files (`rows.rs` port from the prototype; 3 files).
- **S3** Python host: begin routine, session lock, drop and rebuild of indexes and FKs, pipelined COPY
  sessions, end routine and failure cleanup (one module, one test).
- **S4** Crash and cleanup tests: failure at each phase leaves an empty graph; reader refuses reads
  while `loading` (tests only plus one small fix).
- **S5** Audit read and check operations in Weft (separate repository; request, then implementation).
- **S6** Go host loader, after the UMF binding exists.
- **S7** Small-change path out of the database and routine removal (ADR-014 step 3): multi-release, split
  per routine file.

No throughput claim goes in README until CI exercises the mode (AGENTS.md); until then it is
experimental.
