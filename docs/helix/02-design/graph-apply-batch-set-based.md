# Set-based rewrite of the ApplyBatch write path

**Status** Design only, for owner review. No SQL or Go code changes with this document. It
changes the implementation, not the behaviour, of
[graph-copy-batch-write.md](graph-copy-batch-write.md) and
[CONTRACT-016](contracts/CONTRACT-016-graph-interface.md) `graph.apply_batch`. ADR-002,
ADR-011 and ADR-013 stand. "Measured" figures come from the prior investigation of 10,000
invented documents of about 3.5 KB. "Estimate" figures are this design's arithmetic and
the slices below confirm or replace them.

## Goals

1. At least 2.5 times the current 310 documents per second: 800 or more documents per
   second at 3.5 KB, measured with `examples/go-batch-scale` at 10,000 and 100,000
   documents on one machine.
2. No change to results. The same inputs on the same store write the same rows in the same
   tables with the same ids, versions, item text and tombstones, and return the same counts.
3. No change to errors. Every refusal keeps its reason, diagnostics, array order,
   truncation and place in the stage order. Every raised error keeps its SQLSTATE and
   message. The `DETAIL` text of a storage-constraint error may differ.
4. No change to limits: 2 MiB request, 2,048 operations, 65,536 candidate rows, 1,048,576
   bytes per item, 100 diagnostics, 64 KiB reply.
5. No change to change-feed semantics: one `graph_copy_item` row per changed key with the
   writer xid, the guard transitions, `second_write` and the durable high-water mark.
6. The ADR-011 D8 closure check passes again before the Go method is exposed on the new
   release.

Not in scope: a new wire format, larger limits, parallel writers, changes to Replace, UMF or Weft.

## Where the time goes today

Measured, 10,000 documents, 32.3 s wall:

| Part | Seconds | Per document |
|---|---|---|
| PostgreSQL CPU | 18.3 (64% of CPU) | 1.83 ms |
| Go and Weft WASM | 8.6 (30%) | 0.86 ms |
| Commit | under 0.9 (under 3%) | under 0.09 ms |
| Other (pgx, encoding, waits between parts) | about 4.5 | about 0.45 ms |

Plain set-based and row-by-row inserts into the four tables both cost 0.05 ms per document.
The real path costs 1.83 ms, so about 97% of PostgreSQL time is the pipeline around the
inserts. The writer is single by design (advisory lock, `FOR SHARE NOWAIT` on
`schema_head`, `FOR NO KEY UPDATE NOWAIT` on `graph_copy_state`) and stays so; one batch
holds the lock for a few hundred milliseconds, so the lock is not the bottleneck.

### The per-document pipeline in `graph-apply-batch.sql`

`graph_apply_batch` keeps the batch as a `jsonb[]` named `items` and makes separate passes
that each handle one entry per iteration and call a SQL function per entry:

1. **Wire check.** Set-based, cheap.
2. **Validation loop.** Per entry: `runtime_graph_batch_entries` re-parses the entry with
   `jsonb_to_record`; a type and key lookup; `runtime_graph_replace_key` (PL/pgSQL with an
   `EXCEPTION` block, so a subtransaction per call); `runtime_graph_batch_values` (per cell
   `valid_authored_object_cell`, `canonical_authored_object_cell`, `valid_property_value`);
   `to_jsonb(e)` and `array_append`, which copies the growing array, so the loop is
   quadratic in batch size.
3. **Duplicate check.** Set-based; re-derives keys only on a hash match.
4. **Lookup loop.** Per entry: re-parse, second key derivation, `runtime_graph_batch_lookup`
   (PL/pgSQL), `items[i]:=...`.
5. **Link-end loop.** Per link side: re-parse, lookups, two more key derivations.
6. **Incident and multiplicity.** Per deleted node and per affected side. Near zero for
   an import without relationship bounds. Bounded by the 65,536-row budget.
7. **Check-time render loop.** Per entry: re-parse; `runtime_graph_batch_render` validates
   every cell again and derives the key again; parses the old item; compares for
   "unchanged"; builds the text; for links two more `graph_copy_item` lookups.
8. **Write phases** in order put nodes, delete links, put links, delete nodes. Per entry:
   re-parse, **render again** (third cell validation), then `put_records` with a
   one-element array: four statements (`object`, `key_bucket_guard`, `object_key_bucket`,
   `object` update) that each re-parse the delta. Links add `put_edges` (two statements).
9. **Final loop.** Per changed entry: **render a third time**, `write_items` (upsert),
   `verify_rows` (nine-table join that rebuilds the item text from stored rows), an
   `EXISTS` check of `graph_copy_item` against the delta. Then one `count(*)` by xid.

Estimate until slice 0 measures it: each document pays three cell validations, about six key derivations, three renders, about ten re-parses and eight to twenty SPI statement starts at 50 to 80 microseconds each, which matches 1.75 ms of overhead beyond 0.05 ms of storage. `runtime_graph_replace_write` already writes a whole set with one call per phase over a `jsonb` delta using the same helpers; that is the model here.

## Target budget

800 documents per second is 1.25 ms per document end to end:

| Part | Today | Target |
|---|---|---|
| PostgreSQL | 1.83 ms | 0.55 ms or less |
| Go and Weft WASM | 0.86 ms | 0.45 ms or less |
| Other and waits | 0.45 ms | 0.25 ms or less |
| Total | 3.23 ms measured | 1.25 ms |

The SQL rewrite alone gives 3.23 - 1.83 + 0.55 = 1.95 ms, about 510 documents per second
(1.65 times). **The SQL rewrite cannot meet the goal by itself.** The Go side, part size or
overlap of Go work with the server call must also improve. Open question 1 asks the owner
to confirm this reading.

## Proposed set-based pipeline

Keep `graph_apply_batch(bytea,text,text)` with the same signature, owner, settings and
stage order. Replace each per-entry loop with one statement over the whole batch. A
stage's refusal still returns before the next stage starts, so refusal order is unchanged.

### Staging

Parse the request once into a plan table with one row per entry: preferred form is a
transaction-local `pg_temp.graph_batch_plan` created with `ON COMMIT DROP` and referenced
by qualified name so the pinned `search_path` stays pinned. `second_write` allows one batch
per transaction, so names cannot clash. It is not a graph catalog object, so ADR-002 is
untouched. Columns: `seq` (primary key; the order of `putNodes, putLinks, deleteNodes,
deleteLinks`, which `items` uses today, so diagnostics and ids keep their order),
`operation, idx, kind, body`, resolved `type_id, record_type, key_num`, `key_bytes,
key_hash`, source and target `type, bytes, hash, id`, `named, props, invalid, fields`,
stored `old_live, old_version, old_object_id, old_edge_id, old_source, old_target`, and
`object_id, edge_id, change, version, item`.

Temp tables carry no statistics, and the function pins `enable_seqscan=off`,
`enable_hashjoin=off`, `enable_mergejoin=off`, which forces nested loops with index probes.
At 2,048 rows that is fast if the plan table has a primary key on `seq` and an index on
`(kind, type_id, key_hash)` and the function runs `ANALYZE` once after staging (about a
millisecond). Slice 2 checks every statement with `EXPLAIN`. Fallback if the temp table is
rejected: one `WITH ... MATERIALIZED` chain per stage over `jsonb_to_recordset`; similar
speed, more code.

### Stages

1. **Stage the plan.** One `INSERT ... SELECT` from `jsonb_array_elements ... WITH
   ORDINALITY` for the four arrays. Removes `array_append` growth and every
   `runtime_graph_batch_entries` re-parse. The wire-shape check stays first.
2. **Resolve types.** One `UPDATE ... FROM type_def JOIN key_def` for nodes and one for
   links (`rel_def`). A null `type_id` adds field `type`.
3. **Derive keys once.** One `UPDATE` calls `runtime_graph_replace_key` once per entry and
   once per link end, keeping the 1..2688 byte guard on link key text. Null adds `key`,
   `source` or `target` as now. Calls are cached by `(type_id, key_num, key jsonb)` within
   the statement; the function is deterministic while `schema_head` is held `FOR SHARE`,
   and only byte-identical spellings share a call. `key_bytes` stays in the plan. The
   contract says the plan holds hashes and compares full keys on a match without
   accumulating copies. These bytes derive from the 2 MiB request and sit in a spillable
   table, not in a function variable, and old bodies and retained spellings are still not
   held. Open question 2.
4. **Validate values once per cell.** One statement joins each put to `prop_def` and
   expands `jsonb_each(values)`. Each cell calls `valid_authored_object_cell`,
   `canonical_authored_object_cell` and `valid_property_value` once, and aggregates to
   `named`, `props` and `invalid` by the rules of `runtime_graph_batch_values`: the cells
   are the active properties that are authored, or required and not key properties; an
   authored key property is invalid; unknown names are invalid; names sort in collation C
   and cut at six. UMF's installed functions are called, not reimplemented.
5. **Refusal `invalid`.** Rows with fields, in `seq` order, first 101, same refusal call.
6. **Duplicates.** `GROUP BY kind, type_id, key_hash HAVING count(*) > 1`. More than one
   distinct `key_bytes` in a group raises the `55000` collision error, then `duplicate`
   is refused with the first 101 rows. The collision still precedes `duplicate`.
7. **Look up stored items.** One join to `graph_copy_item` on `(kind, type_id,
   key_sha256)` fills `old_*`; a differing stored `key_bytes` raises `55000`. One join to
   `edge` fills `old_source` and `old_target`. The writer lock makes a set join see what
   per-entry probes saw.
8. **Resolve link ends.** One join of each side to the plan's node entries (a put gives
   its id or a negative placeholder, a delete gives none) and otherwise to the stored live
   node. All node references (entries, sides, stored rows) group by `(type_id, key_hash)`;
   more than one `key_bytes` raises `55000`, as the first-seen comparison of `ref_owners`
   does today. A side without an id adds `source` or `target`, then `missing_end` is
   refused. Collision precedes `missing_end` as now.
9. **`has_edges`, incident rows, multiplicity.** Keep `runtime_graph_batch_incident`,
   `runtime_graph_batch_degree` and the sequential budget. The budget is order dependent
   (each probe's cap is `least(budget, 2049)` and `work_limit` fires when a probe reaches
   the remainder), so a set form would change whether `work_limit` or `has_edges` wins.
   The loop stays, fed from the plan. What leaves it: new-node sides, which today cost a
   loop turn each with no probe, become one aggregate that checks the planned delta
   against the bounds and charges the budget by their count in the same order.
   `runtime_graph_batch_multiplicity` takes the plan instead of `jsonb[]`.
10. **Render once.** One statement fills `change`, `version` and `item`: content from
    `jsonb_build_object`, link ends from the stored item key (retained spelling) or the
    submitted key, "unchanged" by comparing with the old item parsed once (new keys parse
    nothing), text from `runtime_graph_copy_item_text`. The item size check in the same
    statement refuses `too_large` with the first 101 diagnostics.
11. **Counts** with `count(*) FILTER`.

### Write

`runtime_graph_batch_write` becomes set-based with the same phase order and the same
`runtime_graph_copy_begin` and `runtime_graph_copy_end` guard transitions.

1. **Allocate ids** in one `SELECT ... WHERE change = 'created' ORDER BY seq` that calls
   `nextval` for the object id and then, for links, the edge id. Same order and same count
   of values as today, so ids and gaps after a rollback are identical.
2. **Build one delta** with one `jsonb_agg` of the plan, in Replace's `changes` shape.
3. **Call the Replace-shared helpers once per phase with the whole delta** (Option A):
   `put_records`, `delete_edges`, `delete_records('link')`, `put_records` and `put_edges`
   for links, `delete_records('node')`, `write_items`. Replace and ApplyBatch then share
   one writer. `ROW_COUNT` checks become per-phase totals against the plan. A plan row
   matches a table row by primary key, so equal totals mean every row matched once.
   Option B (new helpers that read the plan, skipping the `jsonb` hop) only if slice 5
   shows the hop costs over 10% of the remaining PostgreSQL time. Estimate under 0.05 ms
   per document.
4. **Verify once per batch**, next section.

Immediate foreign key and unique checks now run at the end of each set statement, not
after each entry. The phase order already writes parents before children and removes
children before parents, so no statement needs a row a later statement of the same phase
writes. The `EXCEPTION WHEN integrity_constraint_violation` wrapper stays.

## Which re-checks go and why every guarantee survives

| Today | New | Why the guarantee holds |
|---|---|---|
| Validate every cell at check time, write time and in render | **Once.** Validated cells live in the plan and are written from it | Validation is a pure function of the catalog and the request. `schema_head` is held `FOR SHARE` and the advisory lock is held to commit, so the catalog cannot change between check and write. Writing the validated value is stronger than re-deriving it |
| Render at check, write and final loop; compare `change` | **Once** | Keys in a batch are distinct (duplicate refusal), so a render reads only its own `graph_copy_item` row and no other entry's write changes it. A link end's spelling comes from the end's stored item key, which is retained and not rewritten, or from the submitted key of a node the batch creates. Two renders cannot differ |
| Six key derivations per entry | **One per entry, two per link** | Same pure function, same bytes |
| Per-entry `ROW_COUNT` comparison | **Per-phase totals** | Primary-key matching, as above. Extra rows from nested triggers are still refused by `runtime_graph_copy_nested_row` and the guard, which do not change |
| Per-entry `EXISTS` of `graph_copy_item` against the delta | **One set comparison**: first half of `runtime_graph_replace_verify` (full join of the plan to `graph_copy_item WHERE xid = writer_xid`) plus the existing `count(*)` by xid | Same predicate over the same rows in one pass; it also catches a stored row absent from the plan, which the per-entry form cannot |
| Per-entry `verify_rows` | **Kept**, one call over the whole delta | It is the only check that stored `object`, `object_key_bucket` and `edge` rows reproduce the item text, including each link end's key read from the end node's values. Nothing else replaces it. Per-row cost stays the same; only call and join startup per entry goes |
| Whole-graph count of `runtime_graph_replace_verify` | **Not used** | Unchanged: the contract forbids a per-batch whole-graph count |

Unchanged: `runtime_graph_copy_require` and `_grants`, the advisory and `NOWAIT` locks,
`second_write`, the guard transitions and trigger, `runtime_graph_copy_nested_row`, the
refusal builder and its clipping, `synchronous_commit` on, and the Weft host savepoint
rollback. Replace is not touched.

If slice 5 shows `verify_rows` over a quarter of the remaining PostgreSQL time, the only
further saving would verify fewer rows in production. That weakens a guarantee and needs
an ADR amendment, so it is not in this design. Open question 6.

## The Go and WASM side

8.6 s per 10,000 documents is 0.86 ms per document. This design has not profiled it and
does not guess its split. What `hosts/go/apply_batch.go` and `install.go` show:

- `ApplyBatch` builds each entry as a Go map, charges its wire size, encodes the whole
  request with `wireJSON`, scans it again in `wireLen`, and calls `catalog.operation`.
- `operation` reads `manifest.json` and base64-encodes it into the input on every call,
  then `weft.run` does a Weft compile, the server call and a Weft check that decodes the
  bounded result. How much request data WASM reads in each step is not visible from Go.
- The example sends about 146 documents per part (`BatchDefaultBytes - 8 KiB`, about
  504 KiB), so 10,000 documents are about 69 parts. A fixed per-part Weft cost is spread
  over few documents.

Whether the 8.6 s scales per document or per part decides the fix, so slice 0 measures
encode, compile, server wait, check and decode at three part sizes with Go timers and
`pprof`. Options in the order to try:

1. **Larger parts inside the limits.** The hard limits stay 2 MiB and 2,048 operations.
   The 512 KiB and 1,000-operation default is a default (the batch design says to start
   there and split on refusal). 1.2 MiB is about 340 documents. If the WASM cost is mostly
   per part, this cuts it about 2.3 times with no code change and cuts per-part commit
   and lock work too. Changing the shipped default is an owner decision (question 4).
2. **Remove per-call fixed work.** Cache the base64 manifest on the `Catalog`. Reuse the
   compiled plan across calls if the Weft protocol allows it for an unchanged release and
   catalog; Weft owns that protocol and must confirm.
3. **Trim encoding.** Encode straight into one buffer with running size accounting and drop
   the `wireLen` second pass. Pure Go, modest gain unless the profile shows encoding is
   large.
4. **Overlap Go work with the server call.** Prepare, compile and encode part N+1 while
   part N runs in PostgreSQL. The server stays single writer. It needs a second Weft
   instance or concurrent compile, and every instance counts in the ADR-013 process total
   (1,200 MB gate), so it is the last option and needs a memory measurement (question 5).
   With overlap, wall time is the larger side, not the sum, which is the only route to 800
   if Go stays above 0.5 ms per document.

The Go API, wire format, limits and diagnostics do not change in any option.

## Compatibility and migration of the SQL install

- **Functions.** `graph_apply_batch` and `person_graph_apply_batch` keep names,
  signatures, owner, `SECURITY DEFINER`, settings and grants. Removed or replaced by set
  statements: `runtime_graph_batch_entries`, `_values`, `_node_key`, `_lookup`,
  `_node_ref`, `_render`. New signatures: `_multiplicity`, `_write`. Unchanged: `_array`,
  `_diagnostic`, `_refusal`, `_incident`, `_degree` and every function in
  `graph-replace.sql` and `graph-copy.sql`. No table, column, trigger or index change.
- **Files.** Only `_catalog_runtime/graph-apply-batch.sql` changes. Its digest in
  `_catalog_runtime/manifest.json`, the file entry in `installation.json`, the baseline
  `_migrations/<digest>.json` (via `scripts/regenerate-migration-baseline.py`) and the Go
  copy staged by `scripts/build-go-runtime.py` move together. The release digest changes,
  so pinned hosts are rebuilt.
- **No in-place upgrade.** CHANGELOG states there is no upgrade path between releases
  before 1.0, and owner decision 6 of the batch design qualifies fresh or rebuilt copy
  generations only. A store built with the old routines keeps the old release, refuses the
  new host (`runtime_graph_copy_require` compares release and digest) and is rebuilt from
  the source. No store holds both versions. The old routine survives only as a test
  fixture.
- **Release.** Normal Python and Go releases per AGENTS.md; no release note claims the speed-up until slice 7 records a measurement and CI runs the equivalence suite.

## Rerunning the ADR-011 D8 closure check

Changed bodies and new calls invalidate the last pass, so:

1. Regenerate the baseline and manifest digests. The closure check compares routine
   bodies with the packaged baseline, so a body change without regeneration fails at once.
2. `truss.graph_closure.inspect_graph_closure` takes the static call closure of the
   release's definitions. The new body calls the same catalog functions
   (`derive_catalog_key_tuple`, `valid_authored_object_cell` and the others) and the same
   copy helpers, so it is picked up without editing `graph_closure.py`. Any helper added
   in slices 2 to 5 is `REVOKE ALL ... FROM PUBLIC`, has the pinned `search_path` and
   owner, and must appear in the closure.
3. The temp table is the one new object kind. Slice 2 adds a test that module writer and
   reader roles have no `TEMP` privilege, that the plan table never exists after commit,
   and that no new privilege is granted. If the owner role needs `TEMP`, that goes into
   ADR-011 D8 as a documented finding.
4. Run `test_graph_closure_native.py` and
   `test_graph_apply_batch_native.py::test_batch_admission_checks_wrapper_guard_and_attachments`
   in CI. The Go method is not exposed against the new release until both pass. The Weft
   compile/check pair for `graph.apply_batch` does not change, so Weft needs no release
   unless slice 0 finds it must.
5. Update ADR-011 D8 and CONTRACT-016 notes with the date and digest.

## Test plan

The old path is the oracle. Keep today's `graph-apply-batch.sql` as a **test-only
fixture** (`tests/fixtures/graph-apply-batch-v1.sql`, installed under a separate schema
with its entry and batch helpers renamed), outside the release manifest and the closure
check, and delete it one release after the rewrite ships.

### Equivalence suite

New `test_graph_apply_batch_equivalence_native.py`. For each corpus input, clone a
template store twice (`CREATE DATABASE ... TEMPLATE`), apply the batch with the old
routine on one clone and the new on the other, and compare:

- the returned bytes exactly (counts, or reason, diagnostics, order, fields, `truncated`);
- the SQLSTATE and message of raised errors (`22023`, `55000`, `0A000`, lock errors); for
  storage-constraint errors the SQLSTATE and message, not `DETAIL`;
- every row of `object`, `object_key_bucket`, `key_bucket_guard`, `edge` and
  `graph_copy_item`, all columns except timestamps and xids, which are compared by count
  and uniqueness, including ids, versions, `props`, `rev`, item text, tombstones and key
  transport;
- `truss.id_seq` position, so id gaps match;
- `graph_copy_state` (`write_xid`, `writing`, high-water mark);
- the `graph_changes` answer read from a position taken before the batch.

Corpus, drawn from the existing native tests so every refusal the current suite exercises
runs on both paths:

- **Applies.** Create, change, unchanged, delete, resurrect for nodes and links, in one
  batch and across batches; absent, explicit null and omitted values; composite keys with
  retained spelling; links that rebind ends; a link to a node created in the same batch.
- **Every refusal.** `invalid` (bad type, key, value, end type, end pair; over five fields;
  over 100 entries), `duplicate` (within and across arrays; put and delete of one key),
  `missing_end` (absent, tombstoned, deleted in batch, wrong type), `has_edges` (stored,
  cross-scope), `multiplicity` (minimum, maximum, move, swap at maximum, self-loop,
  parallel links, new node with a minimum), `work_limit` (in the has_edges loop, in the
  multiplicity loop, and where both could fire), `too_large` (2 MiB, 2,049 operations,
  1,048,577-byte item), `busy`, `second_write` in both orders with Replace, and the
  `22023` wire errors (not an object, duplicate member, extra member, number, missing
  array, zero entries).
- **Hash collision**, forced in the fixtures only by a digest function that returns a
  constant for chosen keys: stored versus input, input versus input, link end. This
  compares the `55000` error and its order against `duplicate` and `missing_end`.
- **Rights and mode.** Denied reader, denied writer, nested value owner, ordinary store.
- **Fault injection** from the existing `test_bad_dml_rolls_back_...` cases: a trigger that
  raises, adds a row or removes a row at each DML phase. Both paths refuse with `55000`,
  leave identical rows after the savepoint rolls back, and the savepoint stays reusable.
- **Randomized test.** Seeded random valid and invalid batches over a small catalog with
  composites, optional properties and bounded relationships, applied as two or three
  batches per case: 200 cases in CI, more nightly. Any difference fails.

### Unit tests for the new statements

Value staging equals `runtime_graph_batch_values` on shared inputs; id allocation order
(two values per created link); per-phase totals with a missing or extra row raising `55000`;
`EXPLAIN` of each stage shows index probes and no `Seq Scan` of `graph_copy_item`, `object`
or `edge` on empty and 100,000-document stores; a 2 MiB request with maximum-size keys keeps
the plan bounded; `apply_batch_test.go` runs unchanged against the new release.

The full native suite (`pytest -n 4 -m "not slow"`) and `quickstart.py` run at the end, as
AGENTS.md requires. CI runs the equivalence suite on Linux.

## Measurement plan

Tool: `examples/go-batch-scale` with `TRUSS_BATCH_SCALE=1` and `sample-rss.sh`. One quiet
machine for before and after, the same Go toolchain and the private Unix-socket PostgreSQL.
Record versions and settings, including part size, Weft caps, shared buffers, work memory.

1. **Baseline.** Current code at 10,000 and 100,000 documents, three runs each: load
   seconds, documents per second, parts, part p50 and p95, PostgreSQL and Go CPU seconds,
   peak process-tree RSS, WAL bytes, clean-restart reading. This should reproduce 310
   documents per second and the 64% / 30% split.
2. **Phase split** (slice 0): per-part encode, compile, server and check times in the tool,
   and a per-function PostgreSQL table from `track_functions='all'` and
   `pg_stat_statements`. It replaces this document's estimates.
3. **After each slice** that claims a gain, three runs at 10,000 documents; a slice that misses its stated gain is not merged.
4. **Part-size sweep.** 10,000 documents at 146, 250, 340 and 500 per part, all inside
   the limits, to separate fixed per-part cost from per-document cost on both sides.
5. **Acceptance.** 800 or more documents per second at 3.5 KB at 10,000 and 100,000
   documents, median of three runs; peak memory no more than 5% above today's (the example
   README lists them); clean-restart reading unchanged. Reaching 2.5 times but not 800 is
   reported as partial with the split.
6. **Small batches and links.** The 20 change batches and a one-document batch, old against new; and a run with six links per document (the corpus has none), which reports its own speed-up.

## Slices

Each slice is one worker: about 250 changed lines or five files. Slices 2 to 5 merge
separately but ship as one release, since a half-rewritten function is not releasable.
Slice 6 can run in parallel with 2 to 5.

| # | Slice | Files | Gate |
|---|---|---|---|
| 0 | Profile and baseline. `-profile` and `-partsize` flags in the tool; per-part timings; per-function PostgreSQL table; results in the README. No library change | `examples/go-batch-scale/main.go`, `README.md`, `sample-rss.sh` | Baseline for 10,000 and 100,000; per-part or per-document WASM split; part-size sweep |
| 1 | Oracle fixture and equivalence harness: copy of the old routine, clone-and-compare harness, hash-collision fixture | `tests/fixtures/graph-apply-batch-v1.sql`, `test_graph_apply_batch_equivalence_native.py`, one helper | Old against old passes on the full corpus; a planted one-row difference fails |
| 2 | Stages 1 to 5 (stage, types, keys, values, `invalid`), with the old loops still behind it fed from the plan; temp table tests | `graph-apply-batch.sql`, manifest, baseline, test file | Equivalence on `invalid` and wire cases; `EXPLAIN` clean |
| 3 | Stages 6 to 8 (duplicates, lookup, ends, `missing_end`, collisions) | same | Equivalence on `duplicate`, `missing_end`, collision order |
| 4 | Stages 9 to 11 (incident, multiplicity from the plan, new-node sides in one statement, one render, counts) | same | Equivalence on `has_edges`, `multiplicity`, `work_limit`, `too_large` |
| 5 | Set-based write: ids, whole-delta helper calls, phase totals, set verification | same | Full equivalence incl. rows, ids, sequence, feed, fault injection; 10,000-document rerun |
| 6 | Go side from slice 0: manifest cache, encoding trim, part-size flag and default, optional overlap | `hosts/go/install.go`, `hosts/go/apply_batch.go`, `hosts/go/apply_batch_test.go`, example README | Go tests pass unchanged; memory within the gate; measured gain stated |
| 7 | Requalify and ship: closure check, ADR-011 D8 and CONTRACT-016 notes, CHANGELOG, version, final measurement | `test_graph_closure_native.py`, ADR-011, CONTRACT-016, `CHANGELOG.md`, `pyproject.toml` | Closure passes in CI; acceptance numbers; no unsupported claim in README |

If slice 0 shows PostgreSQL time dominated by a routine this design does not touch (for
example `derive_catalog_key_tuple` or `valid_property_value` inside UMF), work stops and
the findings go to the owner before slice 2 starts.

## Risks

1. **The SQL rewrite alone cannot reach the goal** (about 510 documents per second). If Go
   cannot reach 0.45 ms per document without overlap, the owner picks overlap (memory) or
   a lower target.
2. **Order-dependent behaviour.** The budget loops, first-seen collision comparisons,
   diagnostic order and `55000`-before-refusal ordering depend on iteration order. Kept by
   leaving the budget loops in place and by oracle comparison, including the collision
   fixture.
3. **Planner behaviour.** The function pins `enable_seqscan`, `enable_hashjoin` and
   `enable_mergejoin` off; Replace pins `enable_nestloop` off instead. Set statements on an
   unanalyzed temp table can pick a poor nested loop. Mitigation: `ANALYZE`, the plan
   indexes, `EXPLAIN` tests, and a stage-scoped `SET LOCAL` documented in the closure notes
   if one stage needs a hash join.
4. **Temp table in a `SECURITY DEFINER` routine.** Needs `TEMP` for the owner and adds a
   few `pg_class` rows per batch (about two per second at the target rate, cleaned by
   autovacuum). Fallback is the CTE form.
5. **Whole-delta `jsonb` hop.** A 2 MiB request holds about 590 documents; the delta carries
   item text and props about the size of the values, a few megabytes, far below the
   `jsonb` limit but added to backend memory. Check the 2,048-operation and 1 MiB item
   worst cases against the memory gate; use Option B for the largest phases if needed.
6. **`verify_rows` remains the largest cost** and cannot be cut without weakening a
   guarantee.
7. **Small-batch regression** from the plan's fixed cost; measure it (measurement item 6).
8. **Oracle drift.** The fixture must not be shadowed by new routines; a test checks it reproduces the released outputs.
9. **Claims.** Per AGENTS.md, a throughput claim needs a CI test. The scale tool needs
   `TRUSS_BATCH_SCALE=1` and CI never runs it, so the claim is labelled "measured on one
   machine" with the date; CI covers equivalence, not speed.

## Open questions for the owner

1. Is the 2.5 times goal joint for SQL and Go, with part size and overlap in scope? The
   SQL side alone reaches about 510 documents per second.
2. May the plan hold `key_bytes` (derived from the 2 MiB request, spillable), or must it
   hold hashes and recompute on a match as the contract text says? The first is faster; the
   second costs a few more key derivations and needs no wording change.
3. Is a transaction-local temp table acceptable in an installed `SECURITY DEFINER`
   routine, or must the stages use CTEs only?
4. Is the importer default of 512 KiB and 1,000 operations promised, or may the shipped
   default rise toward the hard limit if slice 0 finds a fixed per-part cost?
5. Is a second Weft instance for overlap acceptable under the 1,200 MB gate if it fits?
6. If `verify_rows` stays the largest cost, will you amend ADR-011 to allow a reduced form
   in production with the full check in CI, or must every row stay verified?
7. May the old routine live as a test-only oracle for one release and then be deleted?
