# go-batch-scale

A measurement tool for the embedded Go host's `ApplyBatch` import at scale
(docs/helix/02-design/graph-copy-batch-write.md). It loads deterministically
invented markdown-shaped documents (~2–4 KB each) into a fresh copy store in
wire-bounded parts (`BatchDefaultBytes - 8 KiB`, `BatchDefaultOperations`),
proves the count after every committed part by streaming the feed forward from
a reader cursor, applies 20 small change batches (two value updates, one new
node, two deletes each) through a feed reader whose position was taken *before*
the load — proving it resumes from that position instead of starting over —
then stops cleanly and reopens the same store for a first-start reading. The
live count is never read from internal tables: the `graph` role deliberately
cannot select them, so every proof goes through the public graph interface
(per-part feed deltas, per-batch `BatchResult` counters, and full-copy live-row
counts, which fold repeated keys to one entry as `graph_changes` prescribes).

The program changes no library code and refuses to start unless
`TRUSS_BATCH_SCALE=1` is set; CI never invokes it. Server memory is measured
from *outside* the process: a shell sampler reads `ps(1)` every 0.2 s and sums
the resident set size of the measurement program plus the whole embedded
PostgreSQL process tree (postmaster matched by its `-D` path under the run's
scratch directory, plus all descendant backends). RSS sums double-count shared
pages, so they are conservative against the target. Phase markers written by
the program let the samples be attributed to open / load / changes / stop /
first-start.

## Run

```sh
python3 scripts/build-go-runtime.py          # stages hosts/go/release (gitignored)
cd examples/go-batch-scale && go build -o /tmp/go-batch-scale .
TRUSS_BATCH_SCALE=1 /tmp/go-batch-scale -count 25000  -workdir /tmp/truss-bs-25000
TRUSS_BATCH_SCALE=1 /tmp/go-batch-scale -count 100000 -workdir /tmp/truss-bs-100000
```

Each run uses an empty scratch directory outside the repository and removes it
at exit (`-keep` retains it). Run each size once.

## Results (macOS, go1.27.5, Apple Silicon, other work on the machine)

| Metric | 25,000 docs | 100,000 docs |
|---|---|---|
| Parts committed | 171 | 681 |
| Total load time | 81.2 s | 328.8 s |
| Throughput | ~308 docs/s | ~304 docs/s |
| Part time p50 / p95 / max | 404 / 495 / 594 ms | 406 / 500 / 916 ms |
| `too_large` splits | 0 | 0 |
| Change phase (20 batches) | 0.26 s | 0.25 s |
| Peak RSS, program + Postgres tree | 305 MB (changes phase) | 338 MB (changes phase) |
| Peak RSS at clean stop trough | 131 MB | 138 MB |
| **First start of same store** | **10.3 s, peak 209 MB** | **41.4 s, peak 233 MB** |
| First-start feed items = pre-stop live rows | 24,980 ✓ | 99,980 ✓ |
| Resume from pre-load position | 25,019 items, no replay ✓ | 100,019 items, no replay ✓ |

The 1,200 MB first-start limit holds at 100,000 documents with wide margin:
the whole server-side process tree peaked at 233 MB during the clean restart,
and even the overall run peak (during the change-phase feed reads) stayed at
338 MB. Load throughput is steady at ~305 docs/s because each part commits one
short transaction (~0.4 s at the recommended 512 KiB wire bound); the bound,
not memory, sets the pace. No part ever needed the split-and-retry path.