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
