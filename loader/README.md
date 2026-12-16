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

An optional `"kind"` member selects the request kind: absent or `"load"` is the load
above; `"canary"` is the key-derivation probe below. Any other value refuses.

On refusal nothing reaches stdout; one JSON line `{"error": reason, "detail": detail}`
goes to stderr and the exit code is non-zero. A refused batch leaves no loader state, so
the whole run is retryable.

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

Stdout is a sequence of frames until EOF. Each frame is:

```
[u32 big-endian body length][body bytes]
```

The first body byte is the frame tag:

- `S` — one COPY segment. Body: `S`, then a 1-byte table-name length `N`, the `N`-byte
  UTF-8 table name, then the chunk bytes. The chunk is COPY text: tab-separated cells,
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
 "umf_rev": "4577ea6ddf84be9c8649d428ed38216925009342",
 "resource_digests": "<the five per-resource SHA-256 digests concatenated, in ENGINE_RESOURCES order>",
 "tables": {"object": {"rows": 3, "bytes": 412},
            "key_bucket_guard": {"rows": 3, "bytes": 96},
            "object_key_bucket": {"rows": 3, "bytes": 318},
            "graph_copy_item": {"rows": 3, "bytes": 705},
            "edge": {"rows": 1, "bytes": 88}}}
```

`rows` counts rendered rows over the whole run; `tables` maps each bare table name to its
row count and its COPY byte count (LF-terminated lines, escaping applied); the two
high-water marks are what the driver reserves against `truss.id_seq` and
`truss.key_storage_row_seq` before ordinary writes continue (0 means nothing stored yet).
The report also names the dependency this binary compiled: `umf_rev` is the umf-core git
revision embedded at build time from `Cargo.toml`, and `resource_digests` holds the five
per-resource SHA-256 digests of that revision's engine resources, concatenated. A host
binds its own installation record to those members rather than to a pin copied from a
manifest, so the load records the dependency the binary actually runs.
The library's own `LoadReport::report()` emits the same totals and marks with `tables`
as bare per-table row counts; the pin and digests ride on the CLI frame alone.

The library mirrors this format: `LoadReport::segments()` groups rows into
`(table, chunk)` runs, `encode_segment_body`/`encode_report_body` build bodies, and
`decode_frames` parses a stream back; a truncated frame, bad tag, NUL chunk or missing
report is a named refusal (`LOADER_FRAME_INVALID`).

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