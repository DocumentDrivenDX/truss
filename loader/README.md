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

On refusal nothing reaches stdout; one JSON line `{"error": reason, "detail": detail}`
goes to stderr and the exit code is non-zero. A refused batch leaves no loader state, so
the whole run is retryable.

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
 "tables": {"object": 3, "key_bucket_guard": 3, "object_key_bucket": 3,
            "graph_copy_item": 3, "edge": 1}}
```

`rows` counts rendered rows over the whole run; `tables` breaks them down per table;
the two high-water marks are what the driver reserves against `truss.id_seq` and
`truss.key_storage_row_seq` before ordinary writes continue (0 means nothing stored yet).

The library mirrors this format: `LoadReport::segments()` groups rows into
`(table, chunk)` runs, `encode_segment_body`/`encode_report_body` build bodies, and
`decode_frames` parses a stream back; a truncated frame, bad tag, NUL chunk or missing
report is a named refusal (`LOADER_FRAME_INVALID`).