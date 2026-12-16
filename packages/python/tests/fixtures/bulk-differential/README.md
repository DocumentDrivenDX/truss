# Bulk-load differential corpus (slice S1a)

Fixtures only, for slice S1b — ADR-014 Part A's acceptance gate: UMF's evaluator against the
in-database PL/pgSQL on every case, plus the loader's rows against `ApplyBatch`. All data is
invented; nothing here touches a real store.

- `catalog.json` — UMF 0.10.0 catalog (`bulkdiff`) declaring every value family, every facet in
  the native exact-value subset (`integerWidth`, decimal `precision`/`scale`, string and binary
  `length`), array/map collections with faceted and nested item chains, and primary keys over
  every non-string key component (`KeyNumeric`: integer + decimal; `KeyTemporalBin`: timestamp +
  date + binary; `CellSample`: string baseline).
- `cases.jsonl` — one value case per line: `{"id", "field", "value", "expect", "probe"?,"note"?}`.
  `value` uses the canonical wire cell shape (`_import_runtime._cell`: `{kind,text}`, boolean
  `{kind,value}`, `sequence`/`map` carriers). `expect` is `valid`, `refused`, or `unmeasured`;
  probes mark the divergence dimensions: `LOADER_NUL_REFUSED` (UMF accepts, PostgreSQL
  cannot store, the loader refuses before any work), `LONE_SURROGATE_UNTESTED` (no
  implementation measured yet — S1b must measure both sides and record agreement, not guess)
  and `DUPLICATE_MAP_KEY` (refused by the wire parser on both paths before any evaluator runs).
- `records.jsonl` — whole-record instances for key derivation and loader-row comparison, covering
  minimal, explicit-null, empty-container and full-family records.

`test_bulk_differential_corpus.py` checks reference integrity, carrier shape against the declared
schema, and coverage of every dimension the gate names. Verdict semantics are S1b's job.