---
ddx:
  id: STP-050
  type: story-test-plan
  activity: test
  status: draft
  authoring:
    home: repo
  links:
    - id: US-050
      kind: informed_by
    - id: TD-050
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: ADR-010
      kind: informed_by
---

# Story Test Plan: STP-050-inspect-installation-from-any-host

## Story Reference

**User Story**: [[US-050-inspect-installation-from-any-host]]
**Technical Design**: [[TD-050-inspect-installation-from-any-host]]
**Related Solution Design**: N/A
**Project Test Plan**: [[test-plan]]

## Scope and Objective

**Goal**: Prove that one Weft operation pair, run by four thin hosts on their
native drivers, yields identical installation observations without touching the
caller's transaction.
**Blocking Gate**: `scripts/check-host-parity.py` passes, and each host's own
test command passes.

**In Scope**
- Weft compile and check for `installation.inspect`.
- Rust CLI, Go, TypeScript and Python hosts calling it.
- Cross-host parity and the thinness check.

**Out of Scope**
- Readiness, ACLs and installed routine verification.
- Hosted CI on platforms other than Linux.

## Acceptance Criteria Test Mapping

| AC ID | Acceptance Criterion (Given/When/Then) | New or Existing Test(s) to Create or Run | Asserted Behavior (what the test verifies) | AC-ID Citation (`@covers`) | Test Level | File or Command | Setup / Data | Notes |
|-------|----------------------------------------|----------------------------------|--------------------------------------------|----------------------------|------------|-----------------|--------------|-------|
| US-050-AC1 | Given no `truss` schema, when each host inspects, then `namespace_present` false and six null kinds | `inspect_empty_database` in each host; Weft `check_absent` | Outcome `ok`, flag false, every kind null; the decoy schema is not reported | `@covers US-050-AC1` | Integration / Unit | `hosts/*` tests; Weft `truss_host` tests | empty, decoy fixtures | Runs per host |
| US-050-AC2 | Given a partial `truss` schema, when each host inspects, then `r`/`v` kinds are reported | `inspect_partial_installation` in each host; Weft `check_partial` | `schema_head`=`r`, `object`=`v`, others null | `@covers US-050-AC2` | Integration / Unit | `hosts/*` tests | partial fixture | |
| US-050-AC3 | Given the same state, when the suite runs all four host CLIs, then canonical JSON and exit codes match | `check-host-parity.py` | Byte-equal canonical outcome and equal exit code across `truss`, `truss-py`, `truss-ts`, `truss-go` for each fixture | `@covers US-050-AC3` | E2E | `python3 scripts/check-host-parity.py` | empty, partial, decoy | Drives only the host CLIs |
| US-050-AC4 | Given malformed rows, when Weft checks, then `execution_obligation` | Weft `check_rejects_*` | Each malformed shape and a tampered digest yield `error`/`execution_obligation` | `@covers US-050-AC4` | Unit | Weft `cargo test -p weft-runtime truss_host` | Inline rows | |
| US-050-AC5 | Given prior uncommitted work, when a host inspects, then work is visible and transaction open | `inspect_preserves_caller_transaction` in Go, TS and Python | Temp row visible after the call; transaction still open; gone after the caller rolls back | `@covers US-050-AC5` | Integration | `hosts/*` tests | Temp table | CLI owns its own transaction, so it is excluded |
| US-050-AC6 | Given any host CLI, when run, then exit codes 0/1/3 and no password | `check-host-parity.py` CLI cases; `cli_exit_codes` (Rust) | Exit 0 with envelope; 1 for an unreachable socket; 3 with no URL; output omits the password, for every CLI | `@covers US-050-AC6` | E2E | `python3 scripts/check-host-parity.py` | URL with a password | |
| US-050-AC7 | Given host sources, when the thinness check runs, then no SQL or decoding | `check-host-thinness.py` | No `pg_catalog`, `relkind` or `SELECT` in host sources | `@covers US-050-AC7` | Static | `python3 scripts/check-host-thinness.py` | Source trees | |

## Executable Proof

### Primary Commands

```bash
cargo test -p weft-runtime truss_host        # in the Weft worktree
cargo test -p weft-ffi                       # in the Weft worktree
python3 scripts/check-host-thinness.py
python3 scripts/with-host-test-cluster.py -- sh -c '
  cargo test --release --manifest-path hosts/rust/Cargo.toml
  (cd hosts/go && go test -count=1 ./...)
  (cd hosts/typescript && bun test)
  (cd packages/python/tests && python -m unittest test_installation_weft test_installation_observation)
  python scripts/check-host-parity.py --cli truss=hosts/rust/target/release/truss \
    --cli truss-py=truss-py --cli "truss-ts=bun hosts/typescript/bin/truss-ts.ts" --cli truss-go=truss-go'
```

The cluster helper uses pgserver when importable, or `initdb`/`pg_ctl` from
`TRUSS_PG_BIN` (Linux CI: `.github/workflows/hosts.yml`). Host integration tests
fail rather than skip when `TRUSS_TEST_DATABASE_URL` is missing.

### Local Evidence, 2026-12-03

Scope: darwin arm64 only, PostgreSQL 18.6 (pgserver-pg18 18.6.1) on a Unix
socket, Go 1.27.3, Bun 1.4.3, Rust 1.90.0, Python 3.13 with psycopg 3.3.6.
Weft: uncommitted worktree on branch `truss-host-ops` over
`a07b563586f09c22fa1d30d776a3c9c03e909970`, Python binding from a local
`umf_weft-0.4.58` development wheel. No hosted CI run yet.

| Check | Result |
|---|---|
| Weft `truss_host` unit tests; `weft-ffi` test | 8 passed; 1 passed |
| `hosts/rust` CLI tests | 4 passed |
| `hosts/go` tests | 4 passed |
| `hosts/typescript` tests | 4 passed |
| Python `test_installation_weft`, `test_installation_observation`, `test_public_inspection_assembly` | 6, 7, 3 passed |
| `check-host-parity.py`, four CLIs | 10 cases, parity holds (with both the pgserver and the `initdb`/`pg_ctl` cluster); a divergent fake CLI is detected |
| `check-host-thinness.py` | 12 files thin; the pre-ADR-010 `installation.py` has 5 findings |

### Planned Test Files

- Weft: `crates/weft-runtime/src/truss_host.rs` (unit tests module)
- `hosts/rust/tests/cli.rs`
- `hosts/go/truss_test.go`
- `hosts/typescript/test/inspect.test.ts`
- `packages/python/tests/test_installation_weft.py`
- `scripts/check-host-parity.py`, `scripts/check-host-thinness.py`

### Coverage Focus

- P0: AC1, AC2, AC4, AC5 on every host.
- P1: AC3 parity, AC6 CLI, AC7 thinness.

## Data and Setup

| Need | Required For | Source / Strategy |
|------|--------------|-------------------|
| Local PostgreSQL cluster | All integration tests | A local cluster on a Unix socket; `TRUSS_TEST_DATABASE_URL` names it |
| Fresh database per case | AC1, AC2, AC5 | Each test creates and drops its own database |
| Weft build with `truss_host` | All hosts | Weft worktree path in `WEFT_DIR` |

## Edge Cases and Failure Modes

- A `truss` schema with no relations.
- A same-named relation in another schema.
- A partitioned table (`p`).
- Unknown obligation in a program: the host refuses before executing.

## Build Handoff

**Implementation Order**
1. Weft operation pair and its unit tests (AC4).
2. Rust CLI (AC1, AC2, AC6).
3. Go and TypeScript hosts (AC1, AC2, AC5).
4. Python delegation (AC1, AC2, AC5).
5. Parity and thinness scripts (AC3, AC7).

**Constraints**
- CONTRACT-007 custody: no host commits or rolls back the caller's transaction.
- Local platform only for native runs; hosted CI on Linux.

**Done When**
- [ ] Every in-scope acceptance criterion has passing evidence
- [ ] Named commands or test files exist and run
- [ ] Out-of-scope coverage remains explicitly deferred rather than silently skipped
- [ ] Tests detect meaningful failures and supply observed proof of required behavior
