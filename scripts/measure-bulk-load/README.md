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
