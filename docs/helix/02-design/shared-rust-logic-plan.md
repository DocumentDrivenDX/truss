---
ddx:
  id: shared-rust-logic-plan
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

# Plan: shared Rust logic and native I/O hosts

**Status** Draft for owner review, with [ADR-015](adr/ADR-015-shared-rust-logic-native-io-hosts.md).
Sizes are in engineer-weeks and include the work in UMF's repository that
Truss depends on. Line counts are from main at `ed22e8dc8`. The plan assumes the
recommended answers to ADR-015's questions.

| Stage | Delivers | Size | Depends on |
|---|---|---|---|
| 1 | **First Node-free delivery**: a `umf-truss` release containing PR 136, with a CI `python` job that has no Bun or Node | S (under 1 week) | Nothing. Does not wait for stage 0 |
| 0 | ADR-015 accepted, the acceptance edits (D12), and the function-by-function inventory | S (1 week) | Owner review |
| 2 | Contract fixtures, run through the Python host's public interface | L (4 to 6 weeks), sliced | Stage 0 |
| 3 | The shared logic in Rust, one operation family at a time, behind the Python host | XL (16 to 26 weeks) | Stage 2 slice for each family; UMF |
| 4 | TypeScript, Go and Rust hosts as minimal I/O over UMF's interfaces | M each (2 to 4 weeks) | The first family in stage 3, in each interface |
| 5 | In-database logic deleted; the database holds the layout, triggers and privileges | M (2 to 3 weeks) | Stage 3 complete |

The critical path is stages 0, 2 and 3. It is bound by UMF's capacity, because
the logic is written there (ADR-015 Q1). Stage 4 starts as soon as one family,
install and read, exists in all interfaces. The first milestone after
stage 1 is **install and read with identical fixtures through the Python,
TypeScript, Go and Rust hosts**.

## Stage 1: first Node-free delivery

PR 136 is merged (`ed22e8dc8`). What remains:

- **Make the CI `python` job a real no-Node gate** (draft PR 153). Remove its
  `oven-sh/setup-bun` step, remove the JavaScript runtimes from the runner, and
  fail if `node`, `bun` or `deno` is still on `PATH`. A local fast-subset run
  without Bun or Node had 7 subtest failures, all in one test: the canonical
  wire tree parity check, which ran a TypeScript tool through Bun. That test now
  reads the tool's recorded outputs from a fixture. The `build-lint` job keeps
  Bun for the TypeScript code.
- Release: bump `packages/python/pyproject.toml` (0.2.0 to 0.3.0, because
  `query_current_*` is now unavailable), add the CHANGELOG section and tag
  `v0.3.0` on main. In the release notes, state the narrower `umf-core` platform
  coverage.

Moved out on purpose: removing the leftover `bun_executable` keyword arguments
(a breaking change) and porting the `scripts/build-python-*.ts` generators.
Both happen when their families move in stage 3.

**Gate (ADR-015 V1):** the `python` job passes with no Bun or Node on `PATH`. The
`quickstart` job's closure check passes on the release commit.

**Consumer follow-up (not Truss work):** the consumer re-locks against the
release and drops `mini-racer`.

## Stage 0: acceptance and inventory

- The owner answers ADR-015's questions. The D12 edits land in the same change.
- **Function-by-function inventory** of the 532 installed functions and 228
  Python modules. Each item is classified as layout, enforcement trigger
  closure, logic (with its operation family), I/O, or entry point. For each
  logic item, the list also records whether it loops over rows, and so becomes
  a step function. For triggers, it records which functions each of the 63
  triggers reaches. ADR-015 D4 is the per-file summary.

**Gate:** the inventory is committed as data, and its totals match D4. The owner
has answered Q1 to Q3.

## Stage 2: contract fixtures

Written from the contracts by someone other than the author of the code under
test. Each fixture holds a setup, an operation, the expected outcome and the
expected canonical dump, and cites a contract clause.

| Slice | Covers | Size |
|---|---|---|
| F1 | Canonical dump specification; install, verify, migrate; installation inspect; catalog view; object, edge and incident reads; feed and history reads | L (2 to 3 weeks) |
| F2 | Catalog accept and revision; group writes; imports; graph interface writes (CONTRACT-016); bulk (ADR-014) | L (2 to 3 weeks) |

A fixture runner drives the Python host's public interface, and later each host's
CLI (CONTRACT-015). The CONTRACT-015 parity fixtures fold in.

**Gate:** Python passes every fixture in the slice on PostgreSQL 18.7, and every
fixture cites a clause.

## Stage 3: the shared logic, one family at a time

Written in Rust (in UMF, or in a Truss crate under ADR-015 Q1(b)). Each family is
a sans-I/O step function exposed through UMF's Python wheel, WebAssembly and
C ABI interfaces and as crates. The Python host switches to it behind unchanged
public names. A family switches in one release, after an old-versus-new
differential run over the fixtures and the ADR-014 S1 corpus is clean and its
round-trip cost is measured (Q6).

| Family | Replaces (installed SQL / Python) | Size |
|---|---|---|
| L1 Install, verify, migrate, contract versions (D9) | `layout`, `migrations` application; `_catalog_installation`, `migrations`, `_migration_verify` | M (2 to 3 weeks) |
| L2 Reads and query shaping | class E (104 functions); `_query_runtime`, `_temporal_query_execution` | L (3 to 5 weeks) |
| L3 Values and keys | class C (72 functions); Python value, record and key modules, PR 136's UMFK1 codec | M (2 to 4 weeks), mostly existing UMF operations |
| L4 Catalog accept and revision, preparation | catalog parts of class D; `preparation`, `catalog_runtime` preparation path | L (3 to 4 weeks) |
| L5 Group writes, imports, graph writes, bulk | the rest of class D (planning, `groups`, `operations`, `imports`, `graph-apply-batch`, `graph-replace`, `graph-copy`); Weft's `truss_graph` module | XL (5 to 8 weeks) |
| L6 Audits and security | classes F and G (Q3); security and access modules; `umf.security` evaluation re-enables `query_current_*` | M (2 to 4 weeks) |

**Gate per family (V8):** the old-versus-new differential is clean, the fixtures
pass, and no Truss source outside the Python host's I/O implements the family.

## Stage 4: TypeScript, Go and Rust I/O hosts

Each host is written from CONTRACT-015, D2 and its platform's conventions. It
holds no logic (V3).

| Host | Work | Needs |
|---|---|---|
| Rust | Rebuild `hosts/rust` as the step loop over the crates, with `tokio-postgres` | L1 and L2 |
| TypeScript | Rebuild `hosts/typescript` on UMF's WebAssembly interface (`pg` on Node, `Bun.sql` on Bun). Delete `packages/umf-bun`, `postgresql`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling` and `browser`, and keep `pg-runtime` only if it is used | L1 and L2 in WebAssembly |
| Go | Move `hosts/go` to UMF's cgo interface in one change. Delete `scripts/build-go-runtime.py`'s copy, `hosts/go/umf.go`, wazero and the Python-prepared catalog (ADR-015 D11). Until then Go is held and labelled | UMF's C ABI static libraries and the CI platform matrix |

Each host extends its operation set as families land.

**Gate per host:** every fixture for its advertised operations passes through its
CLI, with outcomes and dumps identical to Python's (V2). The host-thinness check
passes (V3). For Go, V7.

## Stage 5: the database holds only what it must

Once every family has moved, delete classes C to F from `_catalog_runtime`, and
G according to Q3. Regenerate the installation manifest and the closure
baseline (ADR-011, re-scoped to the trigger functions). Add the layout migration
that drops the routines.

**Gate:** V6 (the enforcement triggers refuse injected faults, and the audit
catches a wrong key and an invalid value). The fixtures pass through every host.
The installed function count equals the trigger closure plus any entry points
that Q3 keeps.

## Upstream requests to UMF

| Request | Needed by |
|---|---|
| Ruling on ADR-015 Q1: UMF owns the Truss storage logic, or Truss ships a crate through UMF's interfaces | Stage 3 |
| A sans-I/O step interface, the same in the Python wheel, WebAssembly, C ABI and crates | L1 |
| An operation that reports the core's contract versions | L1 |
| Key tuples in every interface | L3 |
| Prepared record-value evaluator ([request](umf-prepared-evaluator-request.md)) | L3 |
| Native `umf.security` evaluator | L6 |
| C ABI static libraries per platform, with Weft linked inside, for Go | Stage 4 Go |
| macOS x86_64 and Windows wheels for `umf-core` | Python platform coverage |

Weft gets no new Truss-specific requests. Its `truss_graph` module retires with
L5.

## Risks

| Risk | Mitigation |
|---|---|
| UMF capacity bounds the whole migration | Families are independent. L1 and L2 first, so that four hosts are verified early |
| Host-driven loops are slower than PL/pgSQL loops | Set-based steps; measure each family before switching (Q6) |
| An error in the shared logic reaches every host | Fixtures written from the contracts by someone other than the logic's author; UMF's fixtures through every interface; the audit |
| The Python host mixes old and new paths on one database | One family switches per release, with a migration where the stored form changes (D8) |
| cgo distribution for Go | ADR-015 D11's table |
