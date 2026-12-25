# truss-bulk-loader

The bulk-load record path (slices L2–L3b) as a library plus a command-line binary.
It validates each record with UMF's prepared evaluator, derives keys with UMF's native
encoder, and renders COPY text rows for the five written tables. Everything around it —
catalog reads, the writer lock, `copy_begin`, the commit — is the host driver's job.

## Binary: `truss-bulk-loader`

Reads one JSON load request on stdin and writes a framed stream on stdout:

```json
{"umf_root": "<UMF checkout root>",
 "context": { ...RecordLoader context... },
 "sources": {"<document_id>": "<stored UMF document text>"},
 "batches": [{"xid": "<writer xid>", "records": [ ... ]}]}
```

An optional `"kind"` member selects the request kind. Absent or `"load"` uses the
format above, validating and rendering each explicit batch before inspecting the next.
`"canary"` is the key-derivation probe below.

Python sets `"render_chunks": true` on its logical batch. The CLI scans the batch
for NUL before evaluating any records, then renders in chunks of up to 5,000 records.
It emits one guard row per distinct guard key across that batch, including keys that
recur in later chunks.

On refusal, one JSON line `{"error": reason, "detail": detail}` goes to stderr and
the exit code is non-zero. Frames from earlier completed batches may already be on
stdout; the host must roll back the surrounding transaction. A refused batch leaves no
loader state, so the whole run is retryable.

Every engine resource read from `umf_root` (`spec/core/schema.json` and the four others
the engine consumes) is digest-checked against the SHA-256 digests of the pinned revision
embedded at build time; a tree that does not belong to the compiled dependency refuses
with `LOADER_UMF_RESOURCE_MISMATCH` even when its installation marker carries the pin
(`LOADER_UMF_SKEW`).

### Canary request

A canary derives one type's native key tuple without loading anything, through the same
Rust encoder that writes the rows' key bytes, so a host preflight can compare its own
derivation (Bun bridge, SQL, or a stored-key lookup) against what the loader would store:

```json
{"kind": "canary", "umf_root": "<UMF checkout root>",
 "context": { ...RecordLoader context... },
 "sources": {"<document_id>": "<stored UMF document text>"},
 "type": {"module": "<module>", "element": "<element>"},
 "key_values": [ <UMF dataset-value field-state carriers, in the type's key order> ]}
```

Stdout is exactly one JSON line, `{"key_hex": "<hex>"}`, terminated by LF; there are no
segment frames. Refusals (unknown type, wrong key arity, an encoder rejection) follow
the same stderr-and-nonzero-exit rule as the load path, and the same gates apply:
`umf_marker`, the resource digests and the NUL scan all run before the derivation.

### Frame format

Stdout is a sequence of frames until EOF. The loader writes each completed batch's
table-grouped COPY frames immediately, so the host can begin COPY while later batches
are still rendering. A later refusal exits non-zero; the host rolls back the surrounding
transaction, keeping the load all-or-nothing. Each frame is:

```
[u32 big-endian body length][body bytes]
```

The first body byte is the frame tag:

- `S` — one COPY segment. Body: `S`, then a 1-byte table-name length `N`, the `N`-byte
  UTF-8 table name, then the chunk bytes. Each completed batch emits at most one
  segment for each non-empty table, in the fixed order `object`, `edge`,
  `key_bucket_guard`, `object_key_bucket`, `graph_copy_item`; rows within each table
  preserve record order. The chunk is COPY text: tab-separated cells,
  every line LF-terminated, PostgreSQL COPY escaping applied (`\\` for backslash, `\t`,
  `\n`, octal for other control bytes), bytea columns in the doubled-backslash hex form
  (`\\x<hex>`). Table names are the bare keys the transport's `LOAD_COLUMNS` expects:
  `object`, `key_bucket_guard`, `object_key_bucket`, `graph_copy_item`, `edge`; the
  driver qualifies the schema when it builds `COPY truss.<table> (...) FROM STDIN`.
  Chunks never contain NUL (the loader refuses NUL at every gate); segments may split
  anywhere the transport streams them verbatim.
- `R` — the final report. Body: `R`, the report JSON as UTF-8, terminated by LF. Exactly
  one report frame closes every stream:

```json
{"rows": 13, "id_high_water": 900, "key_storage_high_water": 502,
 "umf_rev": "554679eb508367c4449ff989718ee335322b27f4",
 "resource_digests": "<the five per-resource SHA-256 digests concatenated, in ENGINE_RESOURCES order>",
 "tables": {"object": {"rows": 3, "bytes": 412},
            "key_bucket_guard": {"rows": 3, "bytes": 96},
            "object_key_bucket": {"rows": 3, "bytes": 318},
            "graph_copy_item": {"rows": 3, "bytes": 705},
            "edge": {"rows": 1, "bytes": 88}}}
```

`rows` counts rendered rows over the whole run; `tables` maps each bare table name to its
row count and its COPY byte count (LF-terminated lines, escaping applied); the two
high-water marks report the greatest rendered values for `truss.id_seq` and
`truss.key_storage_row_seq` (0 means nothing stored yet). The Python driver reserves both
sequences from the stored rows; the Go host reserves them from these marks.
The report also names the dependency this binary compiled: `umf_rev` is the umf-core git
revision embedded at build time from `Cargo.toml`, and `resource_digests` holds the five
per-resource SHA-256 digests of that revision's engine resources, concatenated. A host
binds its own installation record to those members rather than to a pin copied from a
manifest, so the load records the dependency the binary actually runs.
The library's own `LoadReport::report()` emits the same totals and marks with `tables`
as bare per-table row counts; the pin and digests ride on the CLI frame alone.

The library mirrors this format: `LoadReport::segments()` groups a batch's rows into
`(table, chunk)` segments in fixed table order; the CLI writes frames as each batch
finishes instead of retaining the whole run's output in memory. The
`encode_segment_body`/`encode_report_body` helpers build bodies, and
`decode_frames` parses a stream back; a truncated frame, bad tag, NUL chunk or missing
report is a named refusal (`LOADER_FRAME_INVALID`).

## Go guest (G2r)

The same typed ends, allocation and rendering are reachable from Go through a small
wazero-compatible guest (`src/wasm.rs`), so a Go host never carries a second loader
implementation. The release cdylib builds only under the explicit `go-guest` feature:

```sh
export CARGO_TARGET_DIR=/mnt/scratch/cargo-target/truss
CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4 \
cargo build -j 4 --release --lib --target wasm32-unknown-unknown \
  --features go-guest --manifest-path loader/Cargo.toml
# -> $CARGO_TARGET_DIR/wasm32-unknown-unknown/release/truss_bulk_loader.wasm
```

Parity is verified by the crate suite: `loader_guest_matches_native_frames` drives the
library API exactly as `main.rs` does over one open run and asserts the guest stream is
byte-identical to the native framed stream; `loader_guest_resources_required` walks the
resource gate and handle rules; `loader_guest_native_path_unchanged` keeps the file-rooted
open intact.

```sh
TRUSS_BULK_LOADER_UMF_ROOT=<cargo checkout of the pinned umf-core rev> \
cargo test -j 4 --release --manifest-path loader/Cargo.toml
```

### ABI

Profile `truss.loader-abi/1`, following the G1a prepared guest's conventions
(`umf.prepared-abi/1`): plain C signatures over linear-memory spans, i32 status returns
(0 OK, 1 BAD_ARGUMENT, 2 DIGEST_MISMATCH, 3 OUT_OF_SPACE, 4 ENGINE_ERROR,
5 INVALID_HANDLE), JSON envelopes `{"profile", "status", ...}`, with errors carrying
`code`, `path` and `message`, and a monotonic handle table, so one host binding drives
both guests alike. Exports:

- `loader_guest_revisions(out, out_cap)` — the guest's profile, the convention, the
  embedded `umf_rev` and the five resource digests; hosts bind their installation record
  to these rather than to a copied pin.
- `loader_guest_open(context_ptr, context_len, resources_ptr, resources_len,
  sources_ptr, sources_len, out, out_cap)` — opens a run. `resources` is one JSON object
  carrying the five engine resources as the exact text of each pinned-revision file,
  keyed by `RESOURCE_MEMBERS`; every text is SHA-256 checked against the build-time pin
  before the engine builds, so `LOADER_UMF_RESOURCE_MISMATCH` (status DIGEST_MISMATCH)
  applies on the guest path exactly as on the file path. Returns `{"handle": <u64>}`.
- `loader_guest_batch(handle, xid_ptr, xid_len, records_ptr, records_len, out,
  out_cap)` — renders one batch through the open loader and returns
  `{"segments": [{"table", "chunk"}], "report": {...}}`: the existing `(table, chunk)`
  COPY segments plus the library's per-batch report body verbatim. Node-before-link,
  stable ids across batches of one run and every named refusal carry over unchanged;
  a refused batch leaves the run retryable. The whole-run report frame stays the host's
  composition from these batches plus `loader_guest_revisions`, mirroring `main.rs`.
- `loader_guest_close(handle)` — drops the run; unknown or reused handles refuse
  `LOADER_ABI_HANDLE` (INVALID_HANDLE).

Loader refusals travel verbatim in the envelope's `code` member — no existing `LOADER_*`
name is lost or renamed crossing the boundary.

### Size bounds

Input spans cap at 32 MiB per call (`MAX_SPAN_BYTES`); an output span too small for the
response refuses OUT_OF_SPACE and nothing partial is written, so batch size in practice
is bounded by the guest's linear memory and the host-chosen output capacity. The G1b Go
host currently provisions the instance with a 4 GiB maximum memory, a 1 MiB default
output capacity and discards poisoned instances on trap; large loads split into multiple
batch calls accordingly.

## Scalar cells only

This loader renders scalar cells only, while the bulk path stays experimental:

- Collections (array and map values, list properties) refuse every present cell with
  `LOADER_CELL_FAMILY_UNSUPPORTED`; a later slice adds them.
- Temporal values (timestamps, dates) fail UMF record evaluation
  (`LOADER_RECORD_REFUSED`) before any cell renders, which matches the pinned differential
  gate's treatment of them.
- `ApplyBatch` still accepts both families. Until the S1b differential corpus covering
  every value family passes and ADR-014 Part A is in force, a load that needs collections
  or temporal values must use the small-change path.
