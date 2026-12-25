---
ddx:
  id: shared-rust-logic-plan
  type: design
  activity: design
  status: accepted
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

**Status** Accepted on 2026-12-25, with [ADR-015](adr/ADR-015-shared-rust-logic-native-io-hosts.md), whose questions the owner decided on 2026-12-23.
Sizes are in engineer-weeks and include the work in UMF's repository that
Truss depends on. Line counts are from main at `ed22e8dc8`. The plan follows
those rulings (ADR-015 D15 to D20).

| Stage | Delivers | Size | Depends on |
|---|---|---|---|
| 1 | **First Node-free delivery**: a `umf-truss` release containing PR 136 | S (under 1 week) | Nothing. Waits neither for stage 0 nor for PR 153 |
| 0 | The function-by-function inventory with per-family sizes, then ADR-015 accepted with its acceptance edits (D12) | M (2 weeks) | UMF ADR-010 merged with the Truss crate recorded (UMF PR 354, merged; ADR-015 D3). The owner's questions are decided |
| 2 | Contract fixtures, run through the Python host's public interface | L (4 to 6 weeks), sliced | Stage 0 |
| 3 | The shared logic in Rust, one operation family at a time, behind the Python host, starting with L0 (relocating Weft's Truss code) and with the privilege boundary (LP) no later than L2 | XL (16 to 26 weeks; least certain number, re-estimated per family in stage 0) | Stage 2 slice for each family; the stage 3 prerequisites (ADR-015 D13); UMF |
| 4 | TypeScript, Go and Rust hosts as minimal I/O over UMF's interfaces | M each (2 to 4 weeks) | The first family in stage 3, in each interface |
| 5 | In-database logic deleted; the database holds the layout, triggers and privileges | M (2 to 3 weeks) | Stage 3 complete |

The critical path is stages 0, 2 and 3. It is bound by UMF's capacity, because
the logic is written there (ADR-015 D3). Re-expressing about 18k lines of
PL/pgSQL and 26k lines of Python (the stage 0 inventory's moving modules) as Rust, inside the only shipping path, is the
plan's least certain estimate. Stage 0 gives a size per family before the owner
accepts the total. Stage 4 starts as soon as L0 to L2 exist in the interfaces a
host needs. The first milestone after stage 1 is **install and read with
identical fixtures through the Python and Rust hosts**.

## Stage 1: first Node-free delivery

PR 136 is merged (`ed22e8dc8`). What remains:

- **Make the CI `python` job a real no-Node gate** (draft PR 153). The release
  does not wait for it: the product is already Node-free, and the `quickstart`
  job's closure check already shows that. If PR 153 stalls, it lands after the
  release. Remove its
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

**Gate:** the `quickstart` job's package closure check and the fast Python suite pass
on the release commit. V1 in full (the `python` job without Bun or Node) applies
once PR 153 lands.

**Consumer follow-up (not Truss work):** the consumer re-locks against the
release and drops `mini-racer`.

## Stage 0: acceptance and inventory

- [x] The owner answers ADR-015's questions (2026-12-23; ADR-015 decisions D1 to D20).
- [x] ADR-015 accepted (2026-12-25, PR 167), after UMF PR 405 marked UMF ADR-010 and SD-039 accepted.
- [x] The D12 edits (AGENTS.md, ADR-010 superseded, ADR-001, ADR-003, ADR-013 blocks, architecture, PRD, hosts README in PR 167; CONTRACT-015 in PR 168; ADR-011 D8, CONTRACT-016 and FEAT-009 in PR 176, the prerequisite-8 edits).
- **Counting rule.** The counts come from catalog queries on an installed
  database, not text patterns (text patterns give 57, 62 or 63 triggers).
- **Function-by-function inventory** of the 530 installed routines (release baseline) and 228
  Python modules. Each item is classified as layout, enforcement trigger
  closure, logic (with its operation family), I/O, or entry point. For each
  logic item, the list also records whether it loops over rows, and so becomes
  a fixed pure function returning set-based statements. It also records each
  function's `SECURITY DEFINER` status from the catalog (252 in the release
  baseline, plus 36 in the security bootstrap), and its privilege class from
  ADR-015 D13. For triggers, it
  records which functions each
  triggers reaches. ADR-015 D4 is the per-file summary.

**Gate:**
- The inventory is committed as data with its counting rule, and gives a size
  for each family.
- [x] UMF ADR-010 records the Truss storage crate (ADR-015 D3; its decision 5, UMF PR 354, merged 2026-12-25).
- [ ] The inventory is committed as data (above).
- [ ] The home repository of the per-language host runners is settled with UMF
  ADR-010's open question 2 (ADR-015 D3, D14). L0 already changes what the
  Python host calls.

## Stage 2: contract fixtures

Written from the contracts by someone other than the author of the code under
test, in **the UMF core's fixture format**, run by the core's data-driven fixture runner
and compared by its comparison function (UMF ADR-010 decision 4). The canonical
dump comparison is done the same way. Pure fixtures live with the storage
contracts in UMF's workspace. Database-backed fixtures hold a setup, an
operation, the expected outcome and the expected canonical dump, and cite a
contract clause.

| Slice | Covers | Size |
|---|---|---|
| F1 | Canonical dump specification; install, verify, migrate; installation inspect; catalog view; object, edge and incident reads; feed and history reads | L (2 to 3 weeks) |
| F2 | Catalog accept and revision; group writes; imports; graph interface writes (CONTRACT-016); bulk (ADR-014) | L (2 to 3 weeks) |

The Python host runs the database-backed fixtures through its public interface,
and later each host runs them through its CLI (CONTRACT-015). The CONTRACT-015 parity fixtures fold in.

**Gate:** Python passes every fixture in the slice on PostgreSQL 18.7, and every
fixture cites a clause.

## Stage 3: the shared logic, one family at a time

Written in Rust, in the Truss storage crate in UMF's workspace (ADR-015 D3).
Each operation is a fixed, named list of pure functions behind UMF's one
dispatch (ADR-015 D2). The functions are exposed through UMF's Python wheel,
WebAssembly and C ABI interfaces and as crates. The Python host switches to it behind unchanged
public names. A family switches in one release, after an old-versus-new
differential run over the fixtures and the ADR-014 S1 corpus is clean and its
round-trip cost is measured (ADR-015 D18).

| Family | Replaces (installed SQL / Python) | Size |
|---|---|---|
| L0 Relocate Weft's Truss code | Move Weft's `truss_graph` module and the Truss compile/check pairs, which are existing sans-I/O Rust, into the Truss crate behind the dispatch. The Python and Go hosts call the dispatch instead of Weft. Proves the crate, the dispatch and the three interfaces before anything is rewritten | M (2 to 3 weeks) |
| LP Privilege boundary (ADR-015 D13) | The narrowed P and M boundary (module isolation and read disclosure), its grants, the refusal changes, the denial fixtures and the routine closure check's re-scope. Includes the class I isolation predicates and the grants of ADR-015 D13: a writer may `INSERT` journal and transition rows, and a reader may `SELECT` catalog, journal and transition rows, under the module policy. Journal and transition rows are generated by the shared logic and written by the host, not by new triggers. Ships no later than L2 | L (3 to 5 weeks, after a design and cost measurement) |
| L1 Install, verify, migrate, contract versions (D9) | `layout`, `migrations` application; `_catalog_installation`, `migrations`, `_migration_verify` | M (2 to 3 weeks) |
| L2 Reads and query shaping | file class 5 (104 functions); `_query_runtime`, `_temporal_query_execution`. Needs LP | L (3 to 5 weeks) |
| L3 Values and keys | file class 3 (72 functions); Python value, record and key modules, PR 136's UMFK1 codec | M (2 to 4 weeks), mostly existing UMF operations |
| L4 Catalog accept and revision, preparation | catalog parts of file class 4; `preparation`, `catalog_runtime` preparation path | L (3 to 4 weeks) |
| L5 Group writes, imports, graph writes, bulk | the rest of file class 4 (planning, `groups`, `operations`, `imports`, `graph-apply-batch`, `graph-replace`, `graph-copy`) | XL (5 to 8 weeks) |
| L6 Audits and security | audit readers (file class 6); security and access modules; the privilege classes R and F re-scoped to apply what the shared logic computes (they stay); `umf.security` evaluation re-enables `query_current_*` | M (2 to 4 weeks) |

**The families are not independent.** `groups`, `operations`, `imports`,
`owned`, `graph-apply-batch` and `graph-replace` call file class 3's key and value
functions. L3 therefore cannot delete file class 3 from the database while those
writers still run there. The order that holds:

1. L3 adds key and value operations to the shared logic, and the Python
   modules that encode keys and values switch to them. The in-database file class 3 functions stay for
   the in-database writers.
2. L5 moves the writers.
3. **The release that completes L5 removes in-database key derivation and value
   validation.** That is also the release at which the Go host stops following
   Python (ADR-015 D11).

L0, L1 and L4 do not depend on each other's removal. L2 depends on LP.

### Stage 3 prerequisites (ADR-015 D13)

This is the only list of these obligations. The threat model (draft PR 154)
keeps the reasoning and points here.

1. **The privilege change ships before L2, as family LP.** L2 moves queries into
   host-issued statements, and those need the narrowed P and M boundary of D13.
   That boundary is:
   - module-isolation and read-disclosure policies that call the class I
     predicates;
   - `SELECT` on catalog, journal and transition rows for readers;
   - `INSERT` on journal and transition rows for writers;
   - or the equivalent that the design chooses. Under today's
   `runtime_person`, a caller with any table privilege is refused, so every
   person call would fail with `P1403`. The privilege change therefore moves
   from L6 to a new family, **LP**, which ships no later than L2. Its design and
   cost measurement come first.
2. **Change the refusals in the same release as the grants.**
   `runtime_person`, `require_person_invocation`, `configure_module_access`'s
   `unsafe_role` check, the installer's ACL verification, the managed grants
   profile and the migration privilege profile all accept the new grants
   together.
3. **Inventory from the catalog.** Stage 0 uses `pg_proc.prosecdef`,
   `proconfig`, `proacl` and `proowner` on an installed database, including the
   36 `_security_bootstrap` routines and the triggers' call closure. It records
   each routine's privilege class (T, R, F, B, H, P, M, I). The text counts are
   retired.
4. **Add denial fixtures to the differential.** Old-versus-new runs (V8)
   include:
   - a write to another module, and a read of an unenrolled module;
   - a reader trying to write, and an unenrolled `PUBLIC` caller;
   - `SET ROLE`, a superuser person, and a person holding a table privilege
     outside the allowed set;
   - a direct `INSERT` of another module's journal or transition rows;
   - a direct `UPDATE` or `DELETE` on journal rows;
   - any direct write to feed and custody tables;
   - a direct `SELECT` on `module_access`.
5. **Keep the trigger closure under the routine closure check.** It keeps
   comparing the bodies, owner, definer flag and path of the class T routines,
   and of the class I predicates. It names
   `truss.graph_bulk_load` (whose stored DDL `runtime_bulk_restore_surface`
   runs) as part of the closure, and that table stays owner-only.
6. **Make host statements path-safe.** Every generated statement uses qualified
   names and does not depend on the caller's `search_path`. A fixture runs with
   a hostile `search_path` and temporary tables that shadow layout names.
7. **Decide on `row_security = off`** for the definers that remain, if
   row-level security policies become the isolation boundary.
8. **Update the documents in the same change as the boundary design.**
   - ADR-011 D8: the routine closure check's re-scope.
   - CONTRACT-016 and FEAT-009: module-role semantics, including that
     membership, not the ability to act as the role, decides enrolment.
   - AGENTS.md: the routine closure check's name and scope.
   - ADR-008 is not amended. Its native checks of session identity and
     effective privileges stay, in the kept routines and the policies.
9. **Remove a person wrapper only together with its gate.** When a P wrapper
   goes, its admission checks (enrolment, owner identity, release digest) move
   into the isolation boundary. The original never becomes callable by
   `PUBLIC`.

**Gate per family (V8):** the old-versus-new differential is clean, the fixtures
pass, and no Truss source outside the Python host's I/O implements the family.

## Stage 4: TypeScript, Go and Rust I/O hosts

Each host is written from CONTRACT-015, D2 and its platform's conventions. It
holds no logic (V3).

| Host | Work | Needs |
|---|---|---|
| Rust | Rebuild `hosts/rust` as minimal I/O over the crates, calling each operation's fixed functions in order, with `tokio-postgres`. First after Python: no binding work, and the natural fixture reference | L0 to L2 |
| TypeScript (on demand; no named consumer) | Rebuild `hosts/typescript` on UMF's WebAssembly interface (`pg` on Node, `Bun.sql` on Bun). Delete `packages/umf-bun`, `postgresql`, `weft`, `weft-bun`, `weft-pg-probe`, `tooling` and `browser`, and keep `pg-runtime` only if it is used | L1 and L2 in WebAssembly |
| Go | Move `hosts/go` to UMF's cgo interface in one change. Delete `scripts/build-go-runtime.py`'s copy, `hosts/go/umf.go`, wazero and the Python-prepared catalog (ADR-015 D11). Until then Go is held and labelled | UMF's C ABI static libraries and the CI platform matrix |

Each host extends its operation set as families land.

**Gate per host:** every fixture for its advertised operations passes through its
CLI, with outcomes and dumps identical to Python's (V2). The host-thinness check
passes (V3). For Go, V7.

## Stage 5: the database holds only what it must

Once every family has moved, delete file classes 3 to 6 from `_catalog_runtime`,
and the P and M routines of file class 7 that the LP boundary replaced. Delete
the class H helpers with their families. Regenerate the installation manifest
and the routine closure check's baseline. Add the layout migration that drops
the routines.

**Gate:** V6 (the enforcement triggers refuse injected faults, and the audit
catches a wrong key and an invalid value). The fixtures pass through every host.
The installed functions are the D10 trigger closure plus the T, R, F, B and I
routines.

## Upstream requests to UMF

| Request | Needed by |
|---|---|
| Record the Truss storage crate in UMF ADR-010 (ADR-015 D3's one-line addition); done in UMF PR 354 | Stage 0 |
| The one dispatch, the native-failure classifier, and the fixture format, fixture runner and comparison, in every interface (UMF ADR-010 decision 4) | L0 |
| An operation that reports the core's contract versions | L1 |
| Key tuples in every interface | L3 |
| Prepared record-value evaluator ([request](umf-prepared-evaluator-request.md)) | L3 |
| Native `umf.security` evaluator | L6 |
| C ABI static libraries per platform, with Weft linked inside, for Go | Stage 4 Go |
| macOS x86_64 and Windows wheels for `umf-core` | Python platform coverage |
| A classifier row, or a per-operation SQLSTATE override, mapping Truss's `P1403` to `DENIED` with the code `authorization_denied`, kept apart from `42501` (CONTRACT-015, "Native failures") | L5 |
| Dispatch names for Truss's fixed functions as `truss/<family>/<function>`, and UMF's name for the contract-version operation (CONTRACT-015, "Binding to the shared logic") | L0 |

Weft gets no new Truss-specific requests. Its `truss_graph` module and the
Truss compile/check pairs leave Weft in L0.

## Risks

| Risk | Mitigation |
|---|---|
| UMF capacity bounds the whole migration | L0 first, because it moves existing code. Then L1 and L2, so that Python and Rust are verified early. The coupling of L3 and L5 is stated above |
| The Truss Python host and UMF's host-side table engine drift into two host runners | ADR-015 D14 makes them one host runner per language. Its home repository is settled in stage 0 |
| Fixed functions with statements between them cost more round trips than PL/pgSQL loops | Set-based statements per function; measure each family before switching against ADR-014's 0.08 ms-per-document bar, read per document in grouped writes (ADR-015 D18) |
| An error in the shared logic reaches every host | Fixtures written from the contracts by someone other than the logic's author; UMF's fixtures through every interface; the audit |
| The Python host mixes old and new paths on one database | One family switches per release, with a migration where the stored form changes (D8) |
| cgo distribution for Go | ADR-015 D11's table |

## Stage 0 inventory: Python modules and generators

The module-by-module list is `docs/helix/02-design/inventory/modules.json`: 228
modules and 37,551 lines (`wc -l`), plus the 43 `scripts/build-*` generators with
their plan family and consumer. Its counting rule is in the file. Calls were
corrected by hand where a module was read; the rest follow the rule.

| ADR-015 D4 class | Modules | Lines | Family | Disposition |
|---|---|---|---|---|
| I/O host | 42 | 9.6k | keep | Stays, an upper bound (see below) |
| API facade, pins | 21 | 1.5k | keep | Stays |
| UMF semantics | 20 | 2.5k | L3 | Moves |
| Query and read shaping | 16 | 2.3k | L2 | Moves |
| Installation, migration | 18 | 3.6k | L1 | Moves |
| Catalog, preparation | 30 | 5.6k | L4 | Moves |
| Write planning and operations | 32 | 5.6k | L5 | Moves |
| Security, access, audits | 49 | 7.0k | L6 | Moves |

Of 228 modules, 63 stay (11.1k lines) and 165 move (26.5k lines). Of the 165,
84 also issue statements or import an I/O library, so their logic moves and the
host keeps the execution; 81 have neither. Lines are per file and are not split
between the part that moves and the part that stays.

**The I/O host is an upper bound.** Of its 42 modules, 22 (5.6k lines) have an
I/O import or statement calls. The other 20 (4.0k lines) are classed by name and
docstring: custody, arbitration, recovery and ordinal sequencing around the
driver's connection. Two modules, `psycopg_host` and `host_operations`, stay but
carry logic that moves (fixed catalog and identity SQL, and the SQLSTATE to
outcome mapping); their 1.5k lines are not split. Five modules that held logic
were moved out of the class: `_native_admission_request`,
`_native_string_request` (L5) and `_schema_memory` (L4).

**What this does to the plan.**

- The Python that stays is 7.1k lines at least (the 22 evidenced I/O modules plus
  the facade) and 11.1k at most, before any residue moves out of the two modules
  above. ADR-015 D4's "roughly 5k to 10k lines" is not met at its low end, and
  its 22-module, 5.9k-line I/O row is replaced by 42 modules and 9.6k lines at most.
- Other rows moved more than the I/O host: UMF semantics 48 to 20 modules (6.9k to
  2.5k lines), write planning 9.3k to 5.6k lines, install and catalog 29 to 48
  modules (6.0k to 9.1k lines), security 37 to 49 modules (5.2k to 7.0k lines),
  API 39 to 21 modules. D4's rows were assigned by name; these are by module.
- The amendment to ADR-015 D4's Python table, its 5k to 10k sentence and D5's
  host row is not made here, because PR 163 and PR 167 edit that ADR. It lands
  with the S0-CLASS slice, which also rules on the I/O host's 20 name-only modules.

**Generators.** Of 43, 9 map to L1, 8 to L6, 6 to L5, 6 to L4, 4 to L0 (Weft
packaging), 1 to L3, 2 to the Go release path (deleted by G12a), 6 to layout
class B pending D13, and 1 CI archive stays.

**Stage 0 gate: partly met.** The inventory is committed as data with its
counting rule, and gives Python lines per family. Still open: a stage 3 effort
per family (S0-CLASS), the routine inventory (PR 171), and the home of the host
runners.

**Not proven.** Statement calls are a text match on `.execute(` and similar
calls, so helpers named otherwise are found only where a module was read.
