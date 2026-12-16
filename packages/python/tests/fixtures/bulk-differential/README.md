# Bulk-load differential corpus (slice S1a)

Fixtures only, for slice S1b — ADR-014 Part A's acceptance gate: UMF's evaluator against the
in-database PL/pgSQL on every case, plus the loader's rows against `ApplyBatch`. All data is
invented; nothing here touches a real store. Part A remains experimental until the full family
corpus matches. The gates fail closed where cargo or a UMF checkout is missing
(`TRUSS_ALLOW_SKIP_DIFFERENTIAL=1` opts out deliberately); CI runs them against cargo's own
checkout of the pinned revision.

- `catalog.json` — UMF 0.10.0 catalog (`bulkdiff`) declaring every value family, every facet in
  the native exact-value subset (`integerWidth`, decimal `precision`/`scale`, string and binary
  `length`), array/map collections with faceted and nested item chains, and primary keys over the
  admitted key components: `KeyNumeric` (required string tag + integer + decimal),
  `KeyTemporalBin` (required string tag + binary), `KeyBoolean` (required string tag + boolean,
  the admitted boolean-key coverage), and `CellSample` (string baseline). Timestamp and date are
  not key components: the domain policy gives them `equality: false`, so UMF refuses temporal
  equality and the engine reports `KEY_EQUALITY`; they remain ordinary members. Every record also
  declares the `truss.graph` vocabulary version and a copy-store `scope` extension naming its
  first (required-string) primary-key field, which `person_graph_apply_batch` requires before it
  admits a graph into the copy store.
- `cases.jsonl` — one value case per line: `{"id", "field", "value", "expect", "probe"?,"note"?}`.
  `value` uses the canonical wire cell shape (`_import_runtime._cell`: `{kind,text}`, boolean
  `{kind,value}`, `sequence`/`map` carriers). `expect` is `valid`, `refused`, or `unmeasured`;
  probes mark the divergence dimensions: `LOADER_NUL_REFUSED` (UMF accepts, PostgreSQL
  cannot store, the loader refuses before any work), `LONE_SURROGATE_UNTESTED` (measured by the
  gate: both paths refuse the cell at JSON parsing — UMF's wire parse fails on the hex escape,
  PostgreSQL's jsonb rejects the lone surrogate — before any evaluator runs; the corpus keeps the
  authoring-time marker) and `DUPLICATE_MAP_KEY` (refused by the wire parser on both paths before
  any evaluator runs).
- `records.jsonl` — whole-record instances for key derivation and loader-row comparison, covering
  minimal, explicit-null, empty-container, full-family and boolean-key records. Measured on the
  binary path (`truss-bulk-loader`): only scalar carriers (string, integerToken, decimalToken,
  boolean, binaryHex, null) load; temporal cells are refused by UMF record evaluation and
  collection carriers by `LOADER_CELL_FAMILY_UNSUPPORTED`, while `ApplyBatch` accepts every
  record. Those record-path divergences were measured by probe, not guessed;
  `test_bulk_differential_loader_native.py` pins exactly these outcomes: the per-record verdict
  of both paths, and row-for-row equality of the content projections for the records both accept.

`test_bulk_differential_corpus.py` checks reference integrity, carrier shape against the declared
schema, and coverage of every dimension the gate names. Verdict semantics are S1b's job.