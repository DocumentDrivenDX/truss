---
ddx:
  id: truss.multi-host-plan
  type: implementation-plan
  activity: build
  status: draft
  authoring:
    home: repo
  links:
    - id: ADR-010
      kind: informed_by
    - id: CONTRACT-015
      kind: informed_by
    - id: US-050
      kind: informed_by
    - id: TD-050
      kind: informed_by
    - id: STP-050
      kind: informed_by
---

# Build Plan: Multi-host Truss over Weft (ADR-010)

## Scope

This plan sequences ADR-010: shared computation moves into Weft, and four thin
hosts are built (Rust CLI, Python, TypeScript, Go). It sits alongside the main
[implementation plan](implementation-plan.md) and does not change that plan's
Python release gates. It covers FR-57, HST-11 to HST-14 and CNF-07.

## Shared Constraints

- Every slice lands its shared computation in Weft first. Each host gets only
  the code needed to load the binding, run statements on its driver and present
  the result (ADR-010 D3).
- A host advertises an operation only when its STP passes.
- Python keeps shipping. Its internals move to Weft behind unchanged public
  names.
- CONTRACT-007 custody is unchanged on every host.
- Native checks run locally on the development platform only; hosted CI runs on
  Linux (AGENTS.md).
- Weft changes are made in a separate Weft worktree and branch, so unrelated
  uncommitted work in the shared Weft checkout is never touched.

## Implementation Slices

### Slice 1: `installation.inspect` (US-050, TD-050, STP-050)

| Step | Repo | Deliverable | Status, 2026-12-03 |
|---|---|---|---|
| 1.1 | Weft | `truss_host` module in `weft-runtime`: the compile and check pair, the envelope types, the program digest and the `call_json` dispatcher, with unit tests | Built, unit-tested; uncommitted on Weft `truss-host-ops` |
| 1.2 | Weft | `weft-ffi` crate (cdylib and staticlib, C header); `weft-python` and `weft-wasm` exports | Built; `weft-ffi` test passes; uncommitted |
| 1.3 | Truss | Rust CLI host `hosts/rust` | Built with `truss` CLI; tests pass locally |
| 1.4 | Truss | Go host `hosts/go` | Built with `truss-go` CLI; tests pass locally |
| 1.5 | Truss | TypeScript host `hosts/typescript` | Built with `truss-ts` CLI; tests pass on Bun |
| 1.6 | Truss | Python delegation in `installation.py` | Built with `host_operations` and `truss-py`; against a development Weft wheel |
| 1.7 | Truss | `scripts/check-host-parity.py`, `scripts/check-host-thinness.py`, Linux CI workflow | Scripts pass locally; CI workflow written, not yet run |

### Later slices

Each follows the same order: the Weft operation, then the four hosts.

| Slice | Operation | Weft starting point |
|---|---|---|
| 2 | `object.read` | Existing engine read and check pair; add the Truss envelope |
| 3 | `catalog.view` | Port `catalog_view.py` and `_catalog_view_build.py` |
| 4 | `catalog.accept` | UMF admission through Weft from UMF's Rust core; port acceptance planning and report decoding |
| 5 | `group.apply`, `import.apply` | Port group, import and row-image planning; exposed only after installed-closure qualification |
| 6 | `feed.*`, `history.*` | Port feed and history decoding |

After slice 4, Python's embedded V8 owners and the `mini-racer` dependency are
removed.

## Execution Contract

- Work one slice at a time, step by step. A step is complete when its tests from
  the STP pass locally.
- Weft work is committed on its own Weft branch. Truss work is committed on a
  Truss branch. Neither is merged without the owner's review.
- A step that finds missing Weft capability stops and adds it to Weft, never to
  a host.

## Continuation Evidence

Each completed step records the commands it ran and their result in the STP's
Executable Proof section or the pull request. The Weft revision a host was built
against is recorded in that host's manifest (`Cargo.toml`, `go.mod` comment,
`package.json`).

## Validation Plan

| Check | Command | Proves |
|---|---|---|
| Weft unit | `cargo test -p weft-runtime truss_host` | US-050-AC4, compile and check shapes |
| Host integration | Each host's test command | US-050-AC1, AC2, AC5, AC6 |
| Parity | `python3 scripts/check-host-parity.py` | US-050-AC3 |
| Thinness | `python3 scripts/check-host-thinness.py` | US-050-AC7, ADR-010 V2 |

## Risks and Rollbacks

| Risk | Mitigation / Rollback |
|---|---|
| The shared Weft checkout has unrelated uncommitted work | Use a separate Weft worktree and branch |
| cgo builds differ per platform | Static library in Linux CI; local builds use the development platform only |
| WASM size for the TypeScript host | Build `weft-wasm` with only the Truss host operations for that package |
| A Python wheel with the new Weft functions is not yet published | Without it, `inspect_installation` returns an explicit `Error`. Do not release the Python package until the `query` extra pins a Weft release carrying `truss_host` |
| Rollback of any host | Hosts are additive; remove the host directory. Python rollback restores the previous `installation.py` |

## Exit Criteria

- Slice 1: every STP-050 acceptance criterion has passing local evidence, and
  the Linux CI workflow runs all four hosts.
- Plan: every CONTRACT-015 operation is advertised by all four hosts, and the
  thinness check passes for every host.
