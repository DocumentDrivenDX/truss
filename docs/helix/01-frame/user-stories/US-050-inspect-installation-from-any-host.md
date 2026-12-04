---
ddx:
  id: US-050
  type: user-stories
  activity: frame
  status: draft
  authoring:
    home: repo
  links:
    - id: FEAT-008
      kind: informed_by
    - id: FEAT-007
      kind: informed_by
    - id: truss.prd
      kind: informed_by
---

# US-050: Inspect a Truss installation from any host

**Feature**: FEAT-008 — Host Integration (with FEAT-007 — Conformance and Portability)
**Feature Requirements**: HST-11, HST-12, HST-13, HST-14, CNF-07
**PRD Requirements**: FR-57, FR-43
**Priority**: P1

## Story

**As a** developer embedding Truss in a Rust, Python, TypeScript or Go application (PRD secondary persona: implementer or embedder)
**I want** to ask whether a database holds a Truss installation footprint through my platform's own PostgreSQL driver
**So that** I get the same answer whichever host I use, with no JavaScript engine or second process

## Context

This is the first operation realized under ADR-010 and CONTRACT-015
(`installation.inspect`). It is read-only, touches only `pg_catalog`, and needs
no catalog or installed routines. That makes it the smallest end-to-end proof of
the full path: Weft compile, execution on the host's driver, then Weft check, on
four hosts. Before this story, only Python can make the observation, and its SQL
and decoding live in the Python package.

## Walkthrough

1. The embedder opens or adopts a connection and a transaction, or runs the CLI
   with a database URL.
2. The embedder calls the inspect-installation operation through the host's
   public API (CONTRACT-015 operation set).
3. The host obtains the program from Weft, runs it in an operation savepoint with
   text results, and passes the rows to Weft's check.
4. The embedder receives the CONTRACT-015 outcome. The caller's transaction is
   untouched.

## Acceptance Criteria

- [ ] **US-050-AC1** — Given a database with no `truss` schema, when each of the four hosts inspects the installation, then each returns `ok` with `namespace_present` false and all six relation kinds null.
- [ ] **US-050-AC2** — Given a database with a `truss` schema containing table `schema_head` and view `object`, when each host inspects the installation, then each returns `namespace_present` true with `schema_head` kind `r`, `object` kind `v` and the other kinds null.
- [ ] **US-050-AC3** — Given the same database state, when the end-to-end suite runs `inspect-installation` through all four host CLIs (`truss`, `truss-py`, `truss-ts`, `truss-go`), then their outcome JSON is identical after key-order canonicalization and their exit codes match.
- [ ] **US-050-AC4** — Given a result with a wrong column count, a namespace flag other than `true`/`false`, a kind longer than one character, or relations without the namespace, when Weft's check receives it, then the outcome is `error` / `execution_obligation`, never an absent-installation value.
- [ ] **US-050-AC5** — Given an open caller transaction with prior uncommitted work, when a host inspects the installation, then the prior work is still visible and the transaction is still open and uncommitted afterwards.
- [ ] **US-050-AC6** — Given any host CLI, when it runs against a reachable database, then it prints the outcome envelope and exits 0. It exits 1 when the database is unreachable and 3 when no database is configured, and never prints the password (CONTRACT-015 host CLI).
- [ ] **US-050-AC7** — Given the host sources, when the thinness check runs, then no host contains SQL text or result decoding for this operation.

## Edge Cases

- **`truss` schema with none of the relations**: `namespace_present` true, all kinds null.
- **Same-named relation in another schema only**: not reported; `namespace_present` false.
- **View or partitioned table**: reports its own `relkind` (`v`, `p`).

## Test Scenarios

| Scenario | AC ID | Input / State | Action | Expected Result |
|----------|-------|---------------|--------|-----------------|
| Empty database | US-050-AC1 | No `truss` schema | Inspect from each host | `namespace_present` false, six null kinds |
| Partial install | US-050-AC2 | `truss.schema_head` table, `truss.object` view | Inspect from each host | `schema_head`=`r`, `object`=`v`, rest null |
| Decoy schema | US-050-AC1 | `other.schema_head` only | Inspect | `namespace_present` false |
| Parity | US-050-AC3 | Each state above | Run all four host CLIs | Identical canonical JSON and exit codes |
| Malformed rows | US-050-AC4 | Rows with 6 columns; flag `"yes"`; kind `"rr"`; false flag with kind | Weft check | `error` / `execution_obligation` |
| Custody | US-050-AC5 | Temp row inserted in open transaction | Inspect, then read temp row | Row visible; transaction open |
| CLI | US-050-AC6 | Valid URL with password; unreachable socket; no URL | Run each host CLI | Exit 0, 1, 3; password absent from output |
| Thinness | US-050-AC7 | Host source trees | Run thinness check | No SQL or catalog names in hosts |

## Dependencies

- **Stories**: none.
- **Feature requirements**: HST-11 to HST-14, CNF-07.
- **Contracts**: CONTRACT-015, CONTRACT-007.
- **External**: Weft operations `compile_truss_installation_inspect_json` and
  `check_truss_installation_inspect_json`, with Python, WASM, C ABI and crate
  exposure; an owned local PostgreSQL cluster for tests.

## Out of Scope

- Readiness, definition verification and ACL observation.
- Any mutation or application-data read.
