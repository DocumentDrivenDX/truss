---
ddx:
  id: ADR-014
  type: adr
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: ADR-003
      kind: amends
    - id: ADR-002
      kind: informed_by
    - id: ADR-008
      kind: informed_by
    - id: ADR-011
      kind: informed_by
    - id: CONTRACT-016
      kind: informed_by
    - id: graph-bulk-load
      kind: informed_by
    - id: umf-prepared-evaluator-request
      kind: informed_by
---

# ADR-014: Validation, key derivation and rendering run in the writing host

Status: proposed 2026-12-15. Amends ADR-003 (supersedes its "Owner-directed database key
derivation — 2026-10-15" for writes). Not in force until the owner accepts it.

## Context

Writes validate property values, derive `umf-key-tuple-v1` key bytes and render item text in
PL/pgSQL (about 1,800 lines in `key-derivation.sql`, `containers.sql`, `temporal-profiles.sql`,
`graph-apply-batch.sql`, `graph-replace.sql`; called from 16 runtime SQL files). This is a second
implementation of UMF semantics inside Truss, and it is the work that keeps a 100,000-document load
at 20 to 30 seconds instead of about 12 (`graph-bulk-load.md`). The UMF native library does the same
work: 0.078 ms per document against 0.08 ms in PL/pgSQL for a single change, and about 0.045 ms per
record once UMF exposes a prepared evaluator (`umf-prepared-evaluator-request.md`).
ADR-008 already makes the embedding host trusted.

## Decision

1. **The writing host validates, derives keys and renders.** The host uses the pinned UMF native
   library. PostgreSQL stores rows and enforces structural constraints only: primary and unique
   keys, foreign keys, NOT NULL, column types.
2. **Bulk load is app-side first.** The loader (`graph-bulk-load.md`) is the first user.
3. **In-database validation is removed after the audit exists.** The audit is written in Weft: it
   re-reads stored data and checks it against the contract, in full or sampled. Removal is a
   separate change gated on the audit and the differential corpus passing in CI.
4. **This supersedes the 2026-10-15 database key derivation for writes.** That decision's reasons
   (no client encoding needing a per-key receipt, no Bun, no new Weft key API) hold: the UMF
   prepared key encoder returns bytes without receipts. Ordinary imports still need none of those.
5. **The small-change path stays in the database for now.** It costs 0.08 ms per document
   measured, and the Go and Python hosts do not both reach the UMF library yet. It moves out when
   (a) the audit exists, (b) every supported host can call the UMF library (Go needs a binding), and
   (c) the prepared evaluator is released in UMF. Until then both paths must produce identical rows;
   the differential corpus checks that.

## Migration

- **Key lookups, catalog key backfill and rebind** derive key bytes in the database today. Each
  needs the client to send key bytes, or the database keeps one derivation function. This is the
  expensive part, not writes. Plan: keep `derive_catalog_key_tuple` and the `umf_key_*` chain until
  reads take client-derived bytes; remove with the in-database validators in step 3.
- Routines removed in step 3: `runtime_graph_batch_values`, `valid_authored_object_cell`,
  `canonical_authored_object_cell`, `valid_property_value`, `valid_scalar_property`,
  `runtime_graph_replace_key` and dependents.
- The closure check pins function definition hashes: regenerate. The installation manifest and
  migrations change with each removal. `graph_changes_answer` must be recreated from install source
  when a table cascade drops it.

## Alternatives

- Keep PL/pgSQL: measured 28 to 30 s shipped, 20 to 23 s tuned, and a second semantics owner.
- Database extension calling UMF: nothing extra inside PostgreSQL was the owner's direction;
  extensions cost deployability on managed servers (ADR-012).
- Client validation with no audit: rejected; no back-check for non-host writers.

## Consequences

Single owner of validation (UMF). Faster bulk path. Non-host writers get no write-time refusal; the
audit finds bad rows afterwards. Hosts need the UMF library or a binding.

## Risks

- Divergence between client and in-database output while both exist. Mitigation: differential corpus
  (400,498 of 400,498 rows equal; 13 of 14 value cases agree, the NUL character case is documented:
  UMF accepts, `jsonb` refuses).
- UMF prepared evaluator is not released. Mitigation: the loader can run on the slower public API
  at 5.8 ms per record until it is.
- Audit cost. Measured 9.3 s on 8 threads for 400,498 records; a 1 percent sample about 1 s.

## Validation

Differential corpus in CI; Weft audit finding all injected defects; `quickstart.py` still works;
closure check regenerated and passing.

## References

ADR-002, ADR-003, ADR-008, ADR-011, CONTRACT-016, `graph-bulk-load.md`,
`umf-prepared-evaluator-request.md`.
