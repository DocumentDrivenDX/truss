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
Sizes are engineer-weeks of Truss work. Waiting for UMF or Weft releases is
not included; it is listed separately and shown on the critical path. Line
counts are from main at `9f708c9f7`. The plan assumes the recommended answers
to ADR-015's questions. Where an answer changes a stage, the stage says so.

| Stage | Delivers | Size | Depends on |
|---|---|---|---|
| 0 | ADR-015 accepted, its questions answered, and its acceptance edits made (ADR-015 D8) | S (under 1 week) | Owner review |
| 1 | **First Node-free delivery**: a `umf-truss` release whose run-time closure and build have no JavaScript engine, Node or Bun | S (1 week) | PR 136 green on Linux CI |
| 2 | The specification as data: the normative layout with its enforcement triggers, the canonical dump, the conformance vectors. Python passes them | L (6 to 9 weeks) | Stage 1 |
| 3 | Domain code moved to UMF and Weft inside the Python implementation | XL (8 to 12 weeks, plus upstream lead time) | Stage 2, UMF, Weft |
| 4 | TypeScript and Bun cleanup, and Python API follow-ups | M (2 to 3 weeks) | Stage 1; runs alongside stage 2 |
| 5 | The Rust clean-room implementation | XL (13 to 20 weeks) | Stage 2; upstream operations for R2 |
| 6 | The TypeScript clean-room implementation (ADR-015 Q1 option a) | XL (13 to 20 weeks) | Stage 2; upstream operations in the TypeScript interfaces |
| 7 | Go: labelled and held (ADR-015 D11), moved to the cgo interfaces when they exist, or rewritten if counted | S if held; M to move; XL if rewritten | UMF and Weft cgo interfaces |

## Critical path

To two counted implementations (Python and Rust): stages 1, 2 and 5. That is
**20 to 31 engineer-weeks of Truss work, plus upstream lead time**:

- R2 (Rust writes) cannot finish until Weft ships the logical write-plan
  operation in its Rust crates, and UMF exposes the key-tuple operation, because
  Rust may not write its own copy of either. Stage 3a needs the same UMF
  operation in the Python interface, and stage 3e needs the Weft plan in the
  Python interface.
- Those upstream deliveries sit on the critical path. If they arrive after R1,
  the Rust work waits for them.

To three counted implementations: stage 6 runs in parallel with stage 5 only
if a separate group of implementers is available. D2 does not let the Rust
implementers also write TypeScript. With one group, add 13 to 20 weeks.
Stage 6 also waits for the same upstream operations, in their TypeScript
(WebAssembly) interfaces.

**Staffing.** Stage 2 is done by the specification owner role. Stages 5 and 6
are done by implementers who have not worked on the Python database layer or
on each other's implementation. Calendar time therefore depends on staffing as
well as on size.

## Stage 0: acceptance

The owner accepts ADR-015 and answers its questions. The acceptance edits in
ADR-015 D8 are made in the same change: AGENTS.md (boundaries, decisions in
force), the ADR-001, ADR-003, ADR-010 and ADR-013 status blocks,
`architecture.md`, PRD FR-57, `hosts/README.md` and CONTRACT-015.

## Stage 1: first Node-free delivery

**Work** (only what a Node-free wheel needs):

- Land PR 136. It moves catalog preparation to `umf-core` 0.10.24, adds the
  clean-room UMFK1 Python codec, makes `query_current_*` return
  `QueryUnavailable('compiler')`, deletes the dead embedded owners, and adds
  `test_no_javascript_engine.py` and the fresh-venv closure check.
- Add a CI job on a runner with no `node` or `bun` on `PATH`. It builds the
  wheel, installs `dist/*.whl[local,native,query]` in a fresh venv, runs the
  fast Python suite and runs `examples/quickstart.py`.
- Release: bump `packages/python/pyproject.toml`, add the CHANGELOG section and
  tag. In the release notes, state the narrower `umf-core` platform coverage
  (no macOS x86_64 or Windows wheels) and that `query_current_*` is unavailable.

Moved out of this stage on purpose: porting the `scripts/build-python-*.ts`
generators (their outputs are committed, so the wheel build does not run them)
and removing the leftover `bun_executable` keyword arguments (a breaking API
change for the consumer). Both are in stage 4.

**Gate (ADR-015 V1):** the no-Node job passes on Linux. The no-engine test and
the closure check pass. The fast suite has no new failures against main. The
quickstart passes.

**Consumer follow-up (not Truss work):** the consumer re-locks against the
release and drops `mini-racer` from its lock file.

## Stage 2: specification and conformance vectors

**Work**

- Split the normative layout out of `_catalog_runtime` into a specification
  directory, with a digest: tables, constraints, indexes and the enforcement
  trigger families of ADR-015 D10. Review that trigger list. The Python
  implementation installs the layout from there and keeps its other routines as
  private routines.
- Write the canonical dump specification, so that every implementation's dump
  of the layout tables compares byte for byte.
- Define the vector format: setup, operation, expected outcome, expected dump,
  and the contract clause cited.
- Write vectors from the contracts, not from the Python code, for every
  operation the Python package advertises: installation inspect, install and
  migrate, catalog accept and revision, object read, group write, import, feed
  and history read, and the graph interface (CONTRACT-016). Fold in the
  CONTRACT-015 parity fixtures and the ADR-014 S1 differential corpus.
- Record the installation-marker profiles of ADR-015 D9, and add the
  `IMPLEMENTATION_PROFILE_SKEW` refusal to Python.
- Add a Python vector runner, a CI job, and the differential generator (run
  Python against itself on two databases to check it is deterministic).

**Gate (V2, V6, V7):** every advertised operation has vectors. Every vector
cites a clause. Python passes all vectors on PostgreSQL 18.7. The vectors were
reviewed by someone other than the Python implementer. A profile mismatch is
refused. The injected-fault suite is refused by the enforcement triggers.

## Stage 3: domain code moves to UMF and Weft

Each part is a separate change. It is gated by a differential run of the old
path against the new path over the vectors and the S1 corpus, and it lands only
when the two agree or a difference has been ruled on.

| Part | Work in Truss | Needs upstream (in the Python interface; the Rust and TypeScript interfaces for stages 5 and 6) | Size |
|---|---|---|---|
| 3a UMFK1 | Replace the Python codec with UMF's key-tuple operation. Replace `keys.sql`, `key-derivation.sql` and `key-read.sql` as ADR-015 Q2 decides | UMF key-tuple operation | M (2 to 3 weeks) |
| 3b Values and rendering | ADR-014 Part B: remove the in-database value validation and rendering routines | UMF prepared record evaluator (ADR-014 G2) | L (3 to 4 weeks) |
| 3c Row images | Replace hand-written stored-map and record conversion | UMF record codec or Weft operation (Q5) | M (2 weeks) |
| 3d Exact value codecs | Replace CONTRACT-010 encoders and decoders | Weft Truss-backend codec operation | M (1 to 2 weeks) |
| 3e Group and import planning | Replace planning with Weft's logical plan. Keep Python's own lowering to SQL | Weft logical write-plan operation | L (3 to 4 weeks) |
| 3f Envelope parsers | Replace hand-written JSON parsers with JSON Schema validation against the specification's schemas | None | S (1 week) |
| 3g Current query and disclosure | Re-enable `query_current_*` | UMF native `umf.security` evaluator | S (1 week) |

**Gate (V5):** for each part, no Truss source still holds that semantics, and
the old-versus-new differential run is clean. At the end of the stage, a search
of the Truss tree finds no UMFK1 encoder, value validator or UMF document parser
outside calls to UMF or Weft. The Go host's pinned copy (ADR-015 D11) is the
recorded exception.

## Stage 4: TypeScript and Bun cleanup, and Python API follow-ups

**Work**

- Delete `packages/umf-bun`.
- Retire `packages/postgresql`, `weft`, `weft-bun`, `weft-pg-probe` and `browser`:
  freeze them, then remove them.
- Run the provenance review (ADR-015 D2) of the kept candidates:
  `hosts/typescript`, `packages/pg-runtime` and `packages/tooling`. Code that
  fails the review is removed before stage 6 starts.
- Turn `tests/*.ts` checks (50 files, about 2k lines) that cover specification
  behaviour into vectors. Delete checks that only cover retired packages.
- Port the `scripts/build-python-*.ts` generators to Python, so that nothing in
  the Python product's path needs Bun.
- Deprecate the `bun_executable` keyword arguments in one release and remove
  them in the next, with CHANGELOG entries.

**Gate:** the V1 job still passes. `bun test` covers only the kept TypeScript
code. No Python build, test or release step calls Bun or Node.

## Stage 5: Rust clean-room implementation

Rust is written by implementers who have not worked on the Python database
layer, in a new directory, in a checkout without `packages/python` (ADR-015 D2).
The existing `hosts/rust` is not reused. It is removed once R1 passes the
CONTRACT-015 parity slice. Rust uses UMF's and Weft's crates.

| Slice | Operations | Size |
|---|---|---|
| R0 | Layout install and verify from the specification. Installation marker and profiles. Private schema (Q3). Provenance record and similarity check in CI | M (2 to 3 weeks) |
| R1 | Reads: installation inspect, catalog view, object read, edge and incident reads, feed and history reads | L (4 to 6 weeks) |
| R2 | Writes: group writes and imports through Weft's logical plan, journal, locks and savepoints. **Waits for the Weft plan and the UMF key-tuple operation** | L (4 to 6 weeks) |
| R3 | Catalog accept and revision, and the graph interface write path | L (3 to 5 weeks) |

**Gate per slice (V3, V4):** Rust passes every vector for the slice. The
differential runs against Python agree. Interchange passes in both directions.
The provenance record and similarity check pass. Write slices are exposed only
after Rust's installed closure check passes (ADR-011).

## Stage 6: TypeScript clean-room implementation

Under ADR-015 Q1 option (a). It starts from the reviewed `hosts/typescript`
and is written like Rust, by a separate group, in a checkout without
`packages/python` or the Rust directory. It uses UMF's and Weft's TypeScript
(WebAssembly) interfaces, and runs on Node 22 or later and Bun. Slices T0 to T3
mirror R0 to R3, with the same sizes and gates. Interchange then covers all six
ordered pairs.

If the owner chooses Q1 option (b) instead, this stage becomes a TypeScript
interface over the Rust implementation compiled to WebAssembly: M (3 to 4
weeks) after R3. Rust's storage protocol must then be written without I/O
behind a driver port from R0 on.

## Stage 7: Go

- **Held (ADR-015 Q4 and D11 recommendation).** Label `hosts/go` and its
  release notes "derived from `umf-truss` X.Y.Z, experimental". Keep a pinned
  copy of the routines that derive keys and validate values in the database,
  and do not follow Python past stage 3a or 3b. Size S.
- **Moved to cgo.** When UMF and Weft publish their Go interfaces (cgo over a
  C ABI to the native core, static libraries, JSON in and out; ADR-015 D11), the
  Go host switches to them and deletes `hosts/go/umf.go` and its wazero use.
  CI builds Go with `CGO_ENABLED=1` on each released platform. Size M (2 to 3
  weeks) after the interfaces exist.
- **Rewritten, if counted.** Needs UMF's and Weft's Go interfaces, including
  Weft's new operations. Then rewrite Go clean-room like stage 5, delete
  `scripts/build-go-runtime.py`'s SQL copy and `hosts/go/umf.go`. Size XL (13
  to 20 weeks), gated like stage 5.

## Upstream requests

Each operation is needed in every interface a counted implementation uses:
Python (native binaries), Rust (crates), TypeScript (WebAssembly), and Go
(cgo over a C ABI) once the Go host moves to it.

| To | Request | Needed by |
|---|---|---|
| UMF | Core key-tuple operation in every interface | 3a, R2, T2 |
| UMF | Prepared record-value evaluator ([request](umf-prepared-evaluator-request.md)) | 3b |
| UMF | Record codec for CONTRACT-001 property maps, or a decision not to provide one | 3c |
| UMF | Native `umf.security` evaluator | 3g |
| UMF | macOS x86_64 and Windows wheels for `umf-core` | Platform coverage after stage 1 |
| UMF | A Go interface: cgo over a C ABI to the native core, a static library per platform, JSON in and out (ADR-015 D11) | Stage 7 |
| Weft | The same cgo Go interface, replacing its WebAssembly Go package, and a link test with UMF's library in one binary | Stage 7 |
| Weft | Exact value codec operation in the Truss backend | 3d |
| Weft | Logical group and import plan operation, returning data and not SQL | 3e, R2, T2 |
| Weft | Current Linux wheel digest for the pinned `umf-weft` | Stage 1 CI |

## Risks

| Risk | Mitigation |
|---|---|
| Vectors are written from Python's behaviour rather than the contracts, so the new implementations copy Python by proxy | Vectors cite clauses. They are reviewed by someone other than the Python implementer. A difference is ruled on against the contract |
| Upstream lead time stalls stage 3 and R2 or T2 | Parts are independent. R1 and T1 proceed. No implementation writes its own copy while it waits |
| Two interfaces of one UMF or Weft core disagree | Upstream vectors run against each interface Truss uses (ADR-015 D5.4). Profiles refuse writes on a mismatch (D9) |
| cgo static libraries per platform: cross compilation, CI matrix, module size, duplicate Rust symbols from two libraries | ADR-015 D11's table: release CI per platform, one documented cross toolchain, libraries kept off main, a combined-link test |
| Three implementations triple the cost of each specification change | Change the specification in batches. The differential generator finds disagreements before review |
| The canonical dump hides differences in implementation-private state | Private schemas are excluded on purpose. Interchange tests check behaviour that depends on them |
