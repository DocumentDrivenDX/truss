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
work once the document is validated: **0.049 ms per record** (`compact = false`, Truss loader, one thread,
400,498 records; 0.045 ms was measured earlier with `compact = true`). It is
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

    /// Evaluate one record: no document validation, no source copy, no receipt.
    /// Calls evaluate_core_record_values_body with compact = false.
    pub fn evaluate(&self, engine: &Engine, identity: &Value, values: &Value,
        ctx: &mut Context<'_>) -> Result<Value, EngineError>;
}
```

**One mode: `compact = false`.** In `record_values.rs` the body function adds `sourceRef`
("#/source") only when `compact` is true, and the public API removes `sourceRef` and inserts the
full `source` after `version`. The first draft of this request, the prototype and the 0.045 ms
figure mixed the two modes. This request fixes `compact = false`: the body has no `sourceRef`
and no `source`; the public result is that body with `source` inserted after `version`. The
dataset validator keeps calling the body with `compact = true`; it is not touched. Truss
re-measured the loader in `compact = false` (see the doc `graph-bulk-load.md`).

Requirements:

1. Prepare once per document; Truss prepares once per catalog document and evaluates every
   record of every type in it.
2. `PreparedCoreRecordValues: Send + Sync`, asserted at compile time with
   `fn assert_send_sync<T: Send + Sync>() {}`. **The claim is unproven**: nothing in the
   struct is known to prevent it, but the type contains `Value`, whose thread-safety no test
   checks today. `evaluate` takes `&self` and the caller supplies one `Context` per thread.
   The `Engine` is shared as `Arc<Engine>` by `CoreKeyTupleRuntime`. If `Value` is not `Sync`
   the PR must say so and offer one prepared value per thread instead.
3. **Identity.** For every `(source, identity, values)` that does not hit a structural limit,
   `evaluate` returns the object that `validate_core_record_values` returns after removing its
   `source` key. Same key order, same values, byte-identical when serialized. Errors are
   identical (`code`, `path`, `message`).
4. **Structural-limit case.** The public API runs `validate_json` over the result *with the
   embedded source* (`finalize_record_result`), so a result near `max_values` or the nesting
   limit fails there because of the source. `evaluate` runs `validate_json` over the body only.
   The one allowed difference: a record whose body is under the limit and whose body plus source
   is over it is refused by the public API and accepted by `evaluate`. The test pins both
   outcomes. Truss records have a handful of scalar fields, so the case is unreachable for it;
   the alternative is to check body plus the source's value count, which is what the public
   API does and costs one pass over the source per record.
5. No new behavior, no new crate features, no new dependency. Works with
   `default-features = false, features = ["full-core"]`.

Out of scope: a batch API, a dataset validator change, caching inside `Engine`.

## Differential test (in the UMF PR)

Extend `crates/umf-core/tests/r5_record_values.rs` (it already exercises the public API on the
frozen fixtures in `tests/rust-core/fixtures/r5-record-values/`) rather than adding a file:

- For each fixture (valid, invalid, wrong-identity, wrong-version, extension-warning), call
  both APIs and assert that the prepared result equals the public result with `source`
  removed, compared as serialized JSON text (so key order is checked), and equal
  `EngineError` on failures.
- A generated sweep: 1,000 records over the fixture document with the Truss value carriers
  (`string`, `integerToken`, `decimalToken`, `boolean`, `binaryHex`), nulls, missing, unknown
  and repeated fields, strings of 0, 1 and 70,000 characters, and **the structural-limit case**
  from requirement 4 (body under, body plus source over `max_values`), pinning both outcomes.
- Concurrency: one prepared value, 8 threads, 1,000 records each, results equal to the
  single-thread run.
- The compile-time `Send + Sync` assertion.

Truss repeats the identity check on its own corpus in `diff-values.py` and its record
differential (S1 in `graph-bulk-load.md`) before it relies on the API.

## Smallest change

| File | Change | Lines |
| --- | --- | --- |
| `src/record_values.rs` | struct, `prepare`, `evaluate`; make the internal body function `pub(crate)` callers share | ~70 |
| `src/lib.rs` | re-export `PreparedCoreRecordValues` | 1 |
| `tests/r5_record_values.rs` | the tests above | ~150 |
| `docs/` or CHANGELOG entry | one paragraph | ~10 |

Four files, about 230 lines, one PR; fits a single Qwen4 job. Fallback split into two PRs if
the job overruns: PR 1 adds the type, the export and the fixture comparison; PR 2 adds the
sweep, the structural-limit case and the concurrency test.
No Engine change is needed because the document validation result is a plain
`Validation` value the prepared struct stores.

## Acceptance

- `cargo test -p umf-core --features full-core` passes with the extended `r5_record_values.rs` suite.
- Release build of the Truss loader against the PR branch reproduces
  `diff-values.py`: 14 value cases, 13 agree, the NUL-character case is documented
  (UMF accepts, PostgreSQL `jsonb` refuses).
- The Truss loader, built with `compact = false`, measures at or below 0.06 ms per record per
  core (the figure is re-measured in `graph-bulk-load.md`).
