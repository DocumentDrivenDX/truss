---
ddx:
  id: clean-room-implementations-plan
  type: design
  activity: design
  status: proposed
  authoring:
    home: repo
  links:
    - id: ADR-015
      kind: informed_by
    - id: ADR-014
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
---

# Plan: clean-room implementations over UMF and Weft

**Status** Draft for owner review, with [ADR-015](adr/ADR-015-clean-room-implementations-over-umf-and-weft.md).
Sizes are in engineer-weeks of Truss work. They do not include waiting for UMF
or Weft releases, which are listed separately. Line counts are from main at
`9f708c9f7`.

| Stage | Delivers | Size | Depends on |
|---|---|---|---|
| 0 | ADR-015 and this plan accepted, with Q1 to Q8 answered | S (under 1 week) | Owner review |
| 1 | **First Node-free delivery**: a `umf-truss` release with no JavaScript engine, Node or Bun at run time or build time | S to M (1 to 2 weeks) | PR 136 |
| 2 | The specification as data: the normative layout and the conformance vectors. Python passes them | L (4 to 6 weeks) | Stage 1 |
| 3 | Domain code moved to UMF and Weft inside the Python implementation | XL (8 to 12 weeks, plus upstream lead time) | Stage 2, UMF, Weft |
| 4 | TypeScript and Bun removed from the repository | M (2 to 3 weeks) | Stage 2; runs in parallel with stage 3 |
| 5 | The Rust clean-room implementation: reads, then writes | XL (13 to 20 weeks) | Stage 2; stage 3 parts as they land |
| 6 | Go: labelled as derived, or rewritten clean-room (ADR-015 Q4) | S if labelled; XL if rewritten | Stage 5 |

The critical path to two counted implementations is stages 1, 2 and 5: about
18 to 28 weeks. Stage 3 runs alongside stage 5. Each part of stage 3 that lands
before Rust needs it saves Rust that work.

## Stage 1: first Node-free delivery

**Work**

- Land PR 136. It moves catalog preparation to `umf-core` 0.10.24, adds the
  clean-room UMFK1 Python codec, makes `query_current_*` return
  `QueryUnavailable('compiler')`, deletes the dead embedded owners and adds
  `test_no_javascript_engine.py` and the fresh-venv closure check.
- Remove the leftover `bun_executable` keyword arguments from the public API,
  with a CHANGELOG entry.
- Port or delete the generators that write into the wheel
  (`scripts/build-python-embedded.ts`, `build-python-installation-statements.ts`,
  `build-python-umf-keys.ts`). Their outputs are committed today, so the wheel
  build does not run them, but regenerating them must not need Bun either.
- Add a CI job on a runner with no `node` or `bun` on `PATH`. It builds the
  wheel, installs `dist/*.whl[local,native,query]` in a fresh venv, runs the
  fast Python suite and runs `examples/quickstart.py`.
- Release: bump `packages/python/pyproject.toml`, add the CHANGELOG section and
  tag. In the release notes, state the narrower `umf-core` platform coverage.

**Gate (ADR-015 V1):** the no-Node job passes on Linux. The no-engine test and
the closure check pass. The fast suite passes with no new failures against
main. The quickstart passes.

**Consumer follow-up (not Truss work):** the consumer re-locks against the
release and drops `mini-racer` from its lock file.

## Stage 2: specification and conformance vectors

**Work**

- Split the normative layout (tables, constraints, indexes, guard triggers)
  out of `_catalog_runtime` into a specification directory, with a digest. The
  Python implementation installs it from there and keeps its other routines as
  private routines.
- Define the vector format: setup, operation, expected outcome, expected
  canonical dump of the layout tables, and the contract clause cited. Write a
  canonical dump specification so that every implementation's dump compares
  byte for byte.
- Write vectors from the contracts, not from the Python code, for every
  operation the Python package advertises: installation inspect, install and
  migrate, catalog accept and revision, object read, group write, import, feed
  and history read, and the graph interface (CONTRACT-016). Fold in the
  CONTRACT-015 parity fixtures and the ADR-014 S1 differential corpus.
- Add a Python vector runner and a CI job that runs it.
- Build the differential generator from UMF models. It is not yet used across
  implementations, but it runs Python against itself on two databases to check
  that it is deterministic.

**Gate (V2):** every advertised operation has vectors. Every vector cites a
clause. Python passes all vectors on PostgreSQL 18.7. Vectors were written by
the specification owner role and reviewed by someone other than the Python
implementer.

## Stage 3: domain code moves to UMF and Weft

Each part is a separate change. It is gated by a differential run of the old
path against the new path over the vectors and the S1 corpus, and it lands only
when the two agree or a difference has been ruled on.

| Part | Work in Truss | Needs upstream | Size |
|---|---|---|---|
| 3a UMFK1 | Replace the Python codec with `umf-core`'s key-tuple operation. Replace `keys.sql`, `key-derivation.sql` and `key-read.sql` as ADR-015 Q2 decides | `umf-core` exposes the core key-tuple operation in its Python binding | M (2 to 3 weeks) |
| 3b Values and rendering | ADR-014 Part B: remove the in-database value validation and rendering routines | UMF's prepared record evaluator (ADR-014 G2) | L (3 to 4 weeks) |
| 3c Row images | Replace hand-written stored-map and record conversion | UMF record codec or Weft operation (Q5) | M (2 weeks) |
| 3d Exact value codecs | Replace CONTRACT-010 encoders and decoders | Weft Truss-backend codec operation | M (1 to 2 weeks) |
| 3e Group and import planning | Replace planning with Weft's logical plan. Keep the Python lowering to SQL | Weft logical-plan operation | L (3 to 4 weeks) |
| 3f Envelope parsers | Replace hand-written JSON parsers with JSON Schema validation against the specification's schemas | None | S (1 week) |
| 3g Current query and disclosure | Re-enable `query_current_*` | UMF native `umf.security` evaluator | S (1 week) |

**Gate (V5):** for each part, no Truss source still holds that semantics, and
the old-versus-new differential run is clean. At the end of the stage, a search
of the Truss tree finds no UMFK1 encoder, no value validator and no UMF document
parser outside calls to UMF or Weft.

## Stage 4: TypeScript and Bun removed

**Work**

- Turn `tests/*.ts` checks (50 files, about 2k lines) that cover specification
  behaviour into vectors or Python tests. Delete the rest.
- Delete `packages/umf-bun`, `packages/postgresql`, `pg-runtime`, `weft`,
  `weft-bun`, `weft-pg-probe`, `tooling`, `browser` and `hosts/typescript`.
- Port the remaining `scripts/*.ts` (45 files) that still produce committed
  artifacts to Python, and delete the others.
- Remove `package.json`, `bun.lock`, `bunfig.toml`, the Bun steps in
  `.github/workflows/*.yml`, the `truss-ts` CLI from `check-host-parity.py`,
  and the TypeScript row from `hosts/README.md` and CONTRACT-015.
- Mark ADR-001 superseded.

**Gate:** the repository has no `package.json`, and no workflow sets up Node
or Bun. Every check that was ported passes. `bun run lint:comments` is replaced
by a direct call to `python3 skills/helix/scripts/check-comments.py`, and
AGENTS.md is updated to match.

## Stage 5: Rust clean-room implementation

Rust is implemented by implementers who have not worked on the Python database
layer, in a checkout without `packages/python` (ADR-015 D2). It links
`umf-core` and the Weft crates.

| Slice | Operations | Size |
|---|---|---|
| R0 | Layout install and verify from the specification. Installation marker. Private schema (Q3). Provenance record and similarity check in CI | M (2 to 3 weeks) |
| R1 | Reads: installation inspect, catalog view, object read, edge and incident reads, feed and history reads | L (4 to 6 weeks) |
| R2 | Writes: group writes and imports through Weft's logical plan, journal, locks and savepoints | L (4 to 6 weeks) |
| R3 | Catalog accept and revision, and the graph interface write path | L (3 to 5 weeks) |

**Gate per slice (V3, V4):** Rust passes every vector for the slice. The
differential runs against Python agree. Interchange passes in both directions
for the slice's operations. The provenance record and similarity check pass.
Write slices are exposed only after Rust's installed closure check passes
(ADR-011).

If stage 3a, 3d or 3e has not landed when R2 starts, Rust calls `umf-core` and
Weft for the parts that exist upstream and waits for the rest. It does not
write its own copy of domain code.

## Stage 6: Go

- **If Go is not counted (Q4 recommendation):** label `hosts/go` and its
  release notes "derived from the Python implementation, experimental". Keep
  ADR-013's release process. Size S.
- **If Go is counted:** rewrite it clean-room like stage 5, with a UMF route
  for Go (UMF as WebAssembly, as Weft already runs). Delete
  `scripts/build-go-runtime.py`'s SQL copy. Size XL (12 to 20 weeks). Gated
  like stage 5.

## Upstream requests

| To | Request | Needed by |
|---|---|---|
| UMF | Core key-tuple operation in the `umf-core` Python binding | 3a |
| UMF | Prepared record-value evaluator ([request](umf-prepared-evaluator-request.md)) | 3b |
| UMF | Record codec for CONTRACT-001 property maps, or a decision not to provide one | 3c |
| UMF | Native `umf.security` evaluator | 3g |
| UMF | macOS x86_64 and Windows wheels for `umf-core` | Platform coverage after stage 1 |
| Weft | Exact value codec operation in the Truss backend | 3d |
| Weft | Logical group and import plan operation, returning data and not SQL | 3e, R2 |
| Weft | Current Linux wheel digest for the pinned `umf-weft` | Stage 1 CI |

## Risks

| Risk | Mitigation |
|---|---|
| Vectors are written from the Python behaviour rather than the contracts, so Rust copies Python by proxy | Vectors cite clauses. They are reviewed by someone other than the Python implementer. An observed difference is ruled on against the contract |
| Upstream lead time stalls stage 3 | Parts are independent. Rust uses whatever has landed upstream and does not reimplement the rest |
| Two implementations double the cost of each specification change | Change the specification in batches. The differential generator finds disagreements before review |
| The canonical dump hides differences in implementation-private state | Private schemas are excluded on purpose. Interchange tests check behaviour that depends on them |
