---
ddx:
  id: umf-prepared-evaluator-request
  type: design
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: graph-bulk-load
      kind: informed_by
    - id: ADR-014
      kind: informed_by
---

# Request to UMF: prepared record-value evaluator

Audience: the UMF repository (`crates/umf-core`). Requested by Truss for the
bulk loader (`graph-bulk-load.md`, ADR-014). Invented data only.

## Problem

`validate_core_record_values(engine, source, identity, values, ctx)` revalidates the
whole UMF document on every call (`engine.validate_document`), copies the source into
the receipt (`with_full_record_source`), and re-validates the result JSON
(`finalize_record_result`). Measured on a 1-type, 12-field Truss document: **5.8 ms
per call**. A 400,000-record load would spend 39 minutes on this on one core.

The internal function `evaluate_core_record_values_body` already does the per-record
work once the document is validated: **0.045 ms per record** (compact flag off). It is
`pub(crate)`, so Truss cannot call it. Truss patched it to `pub` locally to measure
that figure and does not want to carry a patch.

## API requested

In `crates/umf-core/src/record_values.rs`, re-exported from `lib.rs`:

```rust
pub struct PreparedCoreRecordValues { /* source: Value, document_validation: Validation */ }

impl PreparedCoreRecordValues {
    /// Validate the source document once. Errors exactly like
    /// validate_core_record_values_admitted does today (CORE_RECORD_VALUE_SOURCE
    /// for a non-0.10.0 or invalid source).
    pub fn prepare(engine: &Engine, source: Value, ctx: &mut Context<'_>)
        -> Result<Self, EngineError>;

    /// Evaluate one record. No document validation, no source copy, no receipt.
    /// Returns the body evaluate_core_record_values_body returns today.
    pub fn evaluate(&self, engine: &Engine, identity: &Value, values: &Value,
        ctx: &mut Context<'_>, compact: bool) -> Result<Value, EngineError>;
}
```

Requirements:

1. Prepare once per document (Truss prepares once per catalog document, then evaluates
   every record of every type in it).
2. `PreparedCoreRecordValues: Send + Sync`, asserted at compile time. `evaluate` takes
   `&self`; the caller supplies its own `Context` per thread, as `validate_*` does.
   The `Engine` is already shared as `Arc<Engine>` by `CoreKeyTupleRuntime`.
3. Byte-identical results. For every `(source, identity, values)`, `evaluate` returns
   the object that `validate_core_record_values` returns after two documented changes:
   `source` is absent and `sourceRef` is present (public API puts the full source
   under `source` and drops `sourceRef`). Errors are identical: same `code`, `path`,
   `message`.
4. `compact` keeps its present meaning (the 24 rec/s/core compact path vs 7 full in the
   dataset validator is unrelated; Truss uses `compact = false`).
5. No new behavior, no new crate features, no new dependency. Works with
   `default-features = false, features = ["full-core"]`.

Out of scope: a batch API, a dataset validator change, caching inside `Engine`.

## Differential test (in the UMF PR)

New file `crates/umf-core/tests/prepared_record_values.rs`:

- For each fixture under `tests/rust-core/fixtures/r5-record-values/` (valid, invalid,
  wrong-identity, wrong-version, extension-warning cases), call both APIs and assert
  `serde_json`-order-preserving equality of the prepared result against the public
  result with `source` removed and `sourceRef` set to the prepared result's
  `sourceRef`; assert `sourceRef` equals the hash the public path would compute;
  assert equal `EngineError` on failures.
- A generated sweep: 1,000 records over the fixture document, including the Truss
  value carriers (`string`, `integerToken`, `decimalToken`, `boolean`, `binaryHex`),
  nulls, missing fields, unknown fields, and over-limit strings.
- Concurrency test: one prepared value, 8 threads, 1,000 records each, results equal
  to the single-thread run.
- A compile-time `fn assert_send_sync<T: Send + Sync>()` call for the type.

Truss repeats the identity check on its own corpus (400,498 records) in
`scripts/measure-bulk-load/diff-values.py` before it relies on the API; that run is
the acceptance test on the Truss side.

## Smallest change

| File | Change | Lines |
| --- | --- | --- |
| `src/record_values.rs` | struct, `prepare`, `evaluate`; make the internal body function `pub(crate)` callers share | ~70 |
| `src/lib.rs` | re-export `PreparedCoreRecordValues` | 1 |
| `tests/prepared_record_values.rs` | the tests above | ~150 |
| `docs/` or CHANGELOG entry | one paragraph | ~10 |

Four files, about 230 lines, one PR; fits a single Qwen4 job. If it must split: PR 1
adds the type and the fixture comparison; PR 2 adds the sweep and concurrency tests.
No Engine change is needed because the document validation result is a plain
`Validation` value the prepared struct stores.

## Acceptance

- `cargo test -p umf-core --features full-core` passes with the new test file.
- Release build of the Truss loader against the PR branch reproduces
  `diff-values.py`: 14 value cases, 13 agree, the NUL-character case is documented
  (UMF accepts, PostgreSQL `jsonb` refuses).
- Truss loader measures at or below 0.06 ms per record per core.
