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
