# go-batch-scale

A measurement tool for the embedded Go host's `ApplyBatch` import at scale
(docs/helix/02-design/graph-copy-batch-write.md). It loads deterministically
invented markdown-shaped documents (~2–4 KB each) into a fresh copy store in
wire-bounded parts (`BatchDefaultBytes - 8 KiB`, `BatchDefaultOperations`),
proves the count after every committed part by streaming the feed forward from
a reader cursor, applies 20 small change batches (two value updates, one new
node, two deletes each) through a feed reader whose position was taken *before*
the load — proving it resumes from that position instead of starting over —
then stops cleanly and reopens the same store for a clean-restart reading. The
tool asserts the old postmaster pid is gone before the restart and that a new
one serves it, because `Store.Close` can return nil while masking `errLocked`.

The count proof is by feed key count: `graph_changes` folds each key to one
entry per answer (as it is now or as a delete), so per-part deltas, resume
ranges and full-copy live-row counts are counted in keys, not in independent
row scans — the `graph` role deliberately cannot select internal tables.

The program changes no library code and refuses to start unless
`TRUSS_BATCH_SCALE=1` is set; CI never invokes it. Memory is measured from
outside the process by the committed sampler `sample-rss.sh`: every 0.2 s it
sums, with `ps(1)`, the resident set size of the program plus the Postgres
process tree (postmaster matched by its `-D` path under the run's scratch
directory, plus all descendant backends). RSS sums double-count shared pages,
so they are conservative against the target. A 0.2 s `ps` sampling interval can
miss short peaks. Phase markers written by the program let the samples be
attributed to open / load / changes / stop / clean restart.

## Limits of the data

The invented corpus exercises one type with two fields and no edges or links,
and its prose draws on a fixed 40-word vocabulary that repeats heavily across
documents, so it compresses well. Stored size and memory figures here are
therefore optimistic relative to real-world varied text; they bound this tool's
workload, not production imports.

## Run

```sh
python3 scripts/build-go-runtime.py          # stages hosts/go/release (gitignored)
cd examples/go-batch-scale && go build -o /tmp/go-batch-scale .
bash sample-rss.sh /tmp/truss-bs-25000 /tmp/truss-bs-25000.csv &   # external memory sampler
TRUSS_BATCH_SCALE=1 /tmp/go-batch-scale -count 25000  -workdir /tmp/truss-bs-25000
# when the tool exits: kill %1, then read the CSV per phase
TRUSS_BATCH_SCALE=1 /tmp/go-batch-scale -count 100000 -workdir /tmp/truss-bs-100000
```

Each run uses an empty scratch directory outside the repository and removes it
at exit (`-keep` retains it). Run each size once. Built and run with the Go
1.27.5 toolchain (go1.27.5 darwin/arm64); the module declares language version
go 1.24.0, matching examples/go-graph.

## Results (macOS, Apple Silicon, other work on the machine)

| Metric | 25,000 docs | 100,000 docs |
|---|---|---|
| Parts committed | 171 | 681 |
| Total load time | 79.8 s | 325.1 s |
| Throughput | ~313 docs/s | ~308 docs/s |
| Part time p50 / p95 / max | 403 / 426 / 436 ms | 410 / 438 / 629 ms |
| `too_large` splits | 0 | 0 |
| Change phase (20 batches) | 0.25 s | 0.25 s |
| Peak RSS, program plus Postgres process tree | 268 MB (load phase) | 346 MB (changes phase) |
| Peak RSS at clean-stop trough | 150 MB | 140 MB |
| **Clean restart** (warm OS cache, open plus full feed read) | **10.4 s = 0.15 s open + 10.19 s feed; peak 236 MB** | **41.8 s = 0.15 s open + 41.60 s feed; peak 231 MB** |
| Restart feed items = pre-stop live rows | 24,980 ✓ | 99,980 ✓ |
| Postmaster pid changed across restart | ✓ (8953→15715) | ✓ (16325→42550) |
| Resume from pre-load position | 25,019 keys, no replay ✓ | 100,019 keys, no replay ✓ |

The 1,200 MB first-start limit holds at 100,000 documents with wide margin:
the program-plus-Postgres-process-tree sum peaked at 231 MB during the clean
restart, and even the overall run peak (during the change-phase feed reads)
stayed at 346 MB. Load throughput is steady at ~310 docs/s because each part
commits one short transaction (~0.4 s at the recommended 512 KiB wire bound);
the bound, not memory, sets the pace. No part ever needed the split-and-retry
path. Almost all of the clean-restart time is the full feed read, not `Open`
(0.15 s at both sizes).