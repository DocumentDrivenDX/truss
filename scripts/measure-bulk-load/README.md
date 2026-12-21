# measure-bulk-load

Measurement tools behind `docs/helix/02-design/graph-bulk-load.md`. Invented data only; nothing here ships.
Run only against a scratch copy of a store that `examples/go-batch-scale` loaded, on a private
PostgreSQL started on a Unix socket (never TCP), with build and data directories outside the repository.

| File | Measures |
|---|---|
| `floor.py`, `floor-matrix.sh` | COPY of the real four tables (binary files exported from the loaded store) with the twelve real indexes first or built after, logged or unlogged, one transaction, 4 and 10 concurrent sessions |
| `prep-setup.sql`, `prep-range.sql`, `prep-parallel.sh` | validation, key derivation and item rendering with the installed UMF functions, set-based, N sessions |
| `verify-range.sql`, `verify-parallel.sh` | the `verify_rows` comparison over id ranges, N sessions |
| `bulk-e2e.py` | the whole prototype pipeline: stage, validate and write shadow tables, indexes, foreign keys, verify, publish rename |
| `bench-shipped.py` | one `load_single_transaction` of the shipped driver against an invented corpus: phase seconds, receipts, loader report, child roots and the five table counts (M1a; experimental until a CI test exercises a claim) |
| `../../hosts/go/bulk_measure_test.go` | Weft compile cost per document and its scaling across goroutines (`-tags bulkmeasure`) |
| `results-2026-12-15.txt` | the raw output the design document quotes |

## Round 2 (review of 57ca8197)

- `bulk-e2e2.py` is the second-generation pipeline: begin committed in its own transaction,
  a session advisory lock, a second open transaction that owns the xid, a Go `CopyFrom` stage
  that reads JSONL from disk, nodes and links (with endpoint checks), per-index parallel builds,
  FKs, triggers, verify and a publish that swaps the tables and recreates the 9 dependent
  functions. `bulk-e2e.py` is the superseded first version (nodes only, placeholder xid).
- `bulk_sql.py` holds its SQL templates; `catalog/docs.umf.json` is the two-relationship,
  four-record-type catalog (build it with `scripts/build-go-catalog.py`); `bulk-client/` is the
  Go client (`gen`, `stage`, `load`; needs `TRUSS_BATCH_SCALE=1`).
- `bulk-tests.py` runs the reader, crash/takeover and feed tests; `compare-ref.sql` compares
  the published rows with an ApplyBatch load of the same corpus; `empty-store.sql` empties a
  SCRATCH store between runs (never run it on real data); `rss-sample.py` samples peak RSS;
  `purecopy.py` measures the pure COPY floor.
- Results: `results-round2-2026-12-15.txt`.

## Round 3 (app-side validation; owner direction)

- `umf-loader/` is a Rust program (path dependency on a UMF checkout at `<projects>/umf`, see its `Cargo.toml`) that reads the
  corpus, validates records with UMF's native evaluator, derives key tuples with UMF's key encoder, renders the five tables'
  rows and writes COPY files in chunks (`rows`), checks stored rows against the contract (`audit`), and runs the throughput
  probes (`keys`, `compact`, `probe`). The `patched` feature calls UMF's record-value evaluator, which is `pub(crate)` in
  UMF today: make `evaluate_core_record_values_body` `pub` in a scratch copy of UMF, point the path dependency there, and
  build with `--features patched`. Without the feature the loader derives keys only.
- `bulk-e3.py` is the app-side pipeline: `--live` loads into the empty live tables (simplest), without it a shadow set and the
  publish swap of `bulk-e2e2.py` are used; `--pipeline` overlaps loader and COPY; `--verify full` runs the in-database
  comparison. `diff-values.py` is the value differential test; the audit dump query is `audit-dump.sql` (writes `/tmp/ub/audit.tsv`; edit the path).
- Results: `results-round3-2026-12-15.txt`. `bulk-e2e2.py` also prints a plan for the link statement when
  `BULK_EXPLAIN_LINKS=1` (the 926 s diagnosis); `bulk_sql.py` recreates `graph_changes_answer` from its install source.

## Round 5 (review of f22e81d8)

- `bulk-e3.py` flags: `--stdin` (COPY FROM STDIN through psql `\copy`, no server-side file), `--single-txn` (one transaction and connection,
  guard triggers stay enabled; implies `--live`), `--keep-rows`. The loader refuses NUL (`LOADER_NUL_REFUSED`) and is built with
  `compact = false`. All scripts take the server from `TRUSS_PG_BIN` (directory of psql, default: from PATH), `TRUSS_PG_USER` and
  `TRUSS_PG_DB`; no path is hard-coded.
- `make-ref.sql` snapshots an `ApplyBatch`-loaded scratch store as schema `ref` (run before `empty-store.sql`; `compare-ref.sql` then compares).
- `audit-dump.sql` (variable `audit_path`), `audit-checks.sql` (SQL half of the audit) and `audit-inject.sh` (defect suite) are the audit tools;
  `footprint-sample.py` is a macOS memory sampler that proved unusable for PSS (see the results file).
- Results: `results-round5-2026-12-15.txt`. Loader build: a UMF checkout at `<projects>/umf` (commit `1fc933724f28`) with
  `evaluate_core_record_values_body` made `pub` in a scratch copy, `--features patched`.

## Round 6 (the 10-second budget with links)

- [Results](results-round6-2026-12-15.txt) for the complete 400,498-record corpus on
  shipped settings. `bulk-e3.py --pipeline --stdin --verify none` uses eight loader
  threads with `--single-txn` or `--live --copy-sessions S` (4, 8 or 12).
  The current single-transaction prototype uses the graph writer's transaction advisory lock and
  keeps its setup and writes together through commit.
- Run `python3 link-storage-floor.py SOCKET_DIR` against the populated scratch store.
  This replays text and binary STDIN with one and eight COPY sessions and rebuilds the
  installed indexes. Run the replay before emptying the scratch store.

## M1a (the shipped-driver bench runner)

- `bench-shipped.py` times the production path -- `truss._bulk_load_driver.load_single_transaction`,
  the release `truss-bulk-loader` binary from this checkout's `loader/` crate and the installed copy
  store -- not the patched `bulk-e3.py` prototype. Its corpus generator is a direct port of
  `bulk-client/main.go`'s `gen` (same seed derivation, word list, layout), so data is seeded and
  repeatable without Go; a `TRUSS_BATCH_SCALE=1 go run . gen -dir DIR -docs N -folders M` corpus
  converts identically because both read the same JSONL fields (`s k p i t n sp si tp ti l`).
- Build first, with the scratch target directory outside the repository:
  `export CARGO_TARGET_DIR=/mnt/scratch/cargo-target/$(basename "$PWD") CARGO_INCREMENTAL=0
  CARGO_BUILD_JOBS=4 && cargo build -j 4 --release --manifest-path loader/Cargo.toml`.
  Then `python scripts/measure-bulk-load/bench-shipped.py --work WORK --documents 25 --folders 5
  --runs 1`. The runner finds the binary via `--loader-bin`, `TRUSS_BULK_LOADER_BIN` or
  `$CARGO_TARGET_DIR/release/truss-bulk-loader` before falling back to `loader/target/release`.
  The UMF root must be a checkout at the revision `loader/Cargo.toml` pins (git worktrees
  count); pass `--umf-root` when more than one candidate exists.
- Catalog setup per trial installs the empty store and accepts `catalog/docs.umf.json` (built by
  `scripts/build-go-catalog.py`) through the same adoption/prepare/accept flow as the native tests;
  `bun` must be on PATH (`TRUSS_BUN_EXECUTABLE` overrides). PostgreSQL comes from `LocalPostgres`
  (pgserver-pg18, private Unix socket, never TCP); the runner verifies the server version band,
  fsync/synchronous_commit durability and reports the actual shared_buffers rather than assuming
  them. Corpus generation, catalog install, corpus conversion to authored records, sequence
  probing and the post-load count check are all outside the clock; request JSON encoding and
  loader rendering happen inside it. The first phase ends at the first COPY segment; the second
  includes COPY draining overlapped with later batch rendering; the final phase covers
  constraint/index rebuild, ANALYZE, staging cleanup and commit.
- Output is one line set per trial plus a JSON results file under `--work` (written even when a
  count check fails, with an `all_counts_match` flag); every trial checks all five counts
  (`object`, `edge`, `key_bucket_guard`, `object_key_bucket`, `graph_copy_item`) against
  the corpus formula and captures the roots: driver, postmaster tree and loader spawns. The
  postmaster-tree peak is a per-sample sum across the whole tree (which is what attributes shared
  pages proportionally); the largest single process in the tree is reported alongside it. Peak
  memory is PSS where the kernel exposes it and RSS otherwise — the metric used
  is reported, and a root that was never cleanly sampled says `unavailable` instead of a fake
  zero. The sampler pauses longer after expensive scans to spend at most about 10% of its
  elapsed time sampling. F4m reuses the timed region through
  `prepare_plan(connection, umf_root, binary, records)` and
  `timed_trial(connection, plan, postmaster_pid=...)`; keep everything expensive in `prepare_plan`.
- Smoke coverage: `packages/python/tests/test_bench_shipped_native.py`
  (`test_bench_corpus_named_counts`, `test_bench_shipped_smoke`) runs the converter and one full
  small trial on a private socket; it skips where cargo or a pinned UMF checkout is absent.
  The full-trial test carries `@pytest.mark.slow` because it cargo-builds the release loader;
  run it explicitly with `-m slow`.
