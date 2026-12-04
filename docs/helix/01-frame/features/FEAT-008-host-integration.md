---
ddx:
  id: FEAT-008
  type: feature-specification
  activity: frame
  status: draft
  authoring:
    home: repo
  links:
    - id: truss.prd
      kind: informed_by
    - id: truss.concerns
      kind: informed_by
---

# Feature Specification: FEAT-008 — Host Integration

## Four thin hosts over Weft — owner decision 2026-12-03

HST-11 (FR-57). Truss ships four hosts: a Rust CLI and embeddable Python,
TypeScript (Bun, Node 22+) and Go modules. They use `tokio-postgres`, psycopg 3,
`Bun.sql`/`pg` and `pgx` v5 respectively, and implement the CONTRACT-015
protocol and driver adapter.

HST-12 (FR-57). Every host exposes the same CONTRACT-015 operation set, named in
its platform's idiom. A host advertises an operation only after it passes that
operation's corpus slice.

HST-13 (FR-57). A host contains no UMF interpretation, SQL composition, planning
or value decoding. It loads the Weft binding (crate, wheel, WASM or C ABI), runs
the statements Weft emits in an operation savepoint, and passes text results to
Weft's check. Logic needed by more than one host is added to Weft (ADR-010 D2).

HST-14. Every host ships a command-line program with the identical CONTRACT-015
host CLI interface (`truss`, `truss-py`, `truss-ts`, `truss-go`). Each runs one
operation per invocation in its own transaction through the host's public API,
prints the outcome envelope as JSON, uses fixed exit codes and never prints
credentials. One end-to-end suite runs the same cases against all four CLIs.

## Baseline host requirements — owner decision 2026-10-11

Owner clarification, 2026-10-18: HST-10 (RES-05/06). The trusted host/engine retains efficient immutable application-memory schema indexes once per revision, reusing them across records and operations. Database persistence or native caching is not a substitute. Publish measured cache size, cold/warm cost and invalidation behavior. Additional database validation requires a concrete value/cost justification; preserve the actual enforcement-layer distinction in support reports.

HST-07. The Python implementation uses maintained stock psycopg 3 through supported APIs. It accepts host-owned authenticated connections and preserves HST-03 transaction/pooling behavior; qualified exact version/mode/deployment claims remain required.

HST-08 (RES-01/02). Operations enforce published input/value/page/batch and concurrency limits, deadlines and bounded toolkit processing. Measure peak memory under maximum admitted loads and failure schedules. Row limits alone do not bound a single value. No baseline guarantee of exact driver allocation accounting or a hard process memory ceiling is made.

HST-09 (RES-03/04). Strict transport accounting is optional and cannot block baseline acceptance. Custom PostgreSQL protocol handling, private driver hooks, forks or a driver replacement require the PRD's reproduced-deficiency evidence and owner-approved ADR. Preserve exact-value, authority, atomicity and transaction safety acceptance; implementation mechanisms cannot add stronger requirements without explicit product adoption.

**Feature ID**: FEAT-008
**Status**: Draft
**Priority**: P1
**Covered PRD Subsystem(s)**: Host integration
**Covered PRD Requirements**: FR-41 to FR-44, FR-48, FR-49, FR-57
**Cross-Subsystem Rationale**: None; single subsystem.

## Overview

This feature is how an application that owns a database adds its own structure and policy around truss's tables without changing them.

## Ideal Future State

A host adds its own schema, triggers, row-level security and role grants. It assumes a role per transaction through a connection pool in transaction mode, with or without prepared statements, and the journal records the role. The same layout runs on an embedded PostgreSQL in its test suite.

## Problem Statement

- **Current situation**: A host that wants a stronger audit trail or per-role writes must fork the layout or wrap it blindly.
- **Pain points**: Unclear what a host may change; session state that breaks pooling; tests that need a real server.
- **Desired outcome**: A short list of permitted extensions and a layout that tolerates pools and embedded engines.

## Functional Areas

| Area | User question or job | Feature responsibility |
|------|----------------------|------------------------|
| Extension | What may a host add? | Its own objects, triggers, policies and roles |
| Roles | Can writes be governed by grants? | Role per transaction, recorded in the journal |
| Pooling | Does it work behind a pooler? | No session state; prepared statements optional |
| Embedded | Can tests run without a server? | Same DDL on an embedded PostgreSQL |
| Module access | Can teams own modules? | Optional module isolation by role |

## Requirements

### Functional Requirements by Area

#### Extension

HST-01. A host may add its own tables, functions, roles, triggers and row-level security in its own schema, and may not change a truss column, key or constraint (FR-41).

#### Roles

HST-02. Writes can be governed by role grants: a host assumes a role per transaction and truss records it in the journal (FR-42).

#### Pooling

HST-03. truss uses a host-supplied PostgreSQL connection, preserves caller transaction ownership, keeps no mutable session dependency across completed transactions and supports parameterized unprepared execution. Pool operation is host-owned (FR-43).

#### Embedded

HST-04. The layout and protocols work on an embedded PostgreSQL with the same DDL as a server (FR-44).

#### Module access

HST-05. A deployment can give database roles read or write access per UMF module, enforced by the database, optionally and without changing the layout's tables or constraints (FR-48).
HST-06. A relationship may name a type in another module; the edge is visible only to a role that can read the relationship's module and both endpoints' modules (FR-49).

### Non-Functional Requirements

- **Pooling**: unprepared reads cost 0.01 to 0.05 ms more on the adopted layout (SPIKE-003).
- **Security**: foreign-key and unique checks run regardless of row-level security and can reveal that a hidden row exists; the host decides how to report it.
- **Portability**: tested on embedded PostgreSQL 16.2 and 17.9.

## User Stories

- [US-037 — Give roles access to modules and nothing else](../user-stories/US-037-give-roles-access-to-modules-only.md)
- [US-038 — Link modules and see the link only with access to both](../user-stories/US-038-link-modules-and-see-the-link-only-with-both.md)
- [US-030 — Extend the layout from a host](../user-stories/US-030-extend-the-layout-from-a-host.md)
- [US-031 — Govern writes by role grants](../user-stories/US-031-govern-writes-by-role-grants.md)
- [US-032 — Work behind a transaction-mode pooler](../user-stories/US-032-work-behind-a-transaction-mode-pooler.md)
- [US-033 — Run the layout on an embedded PostgreSQL](../user-stories/US-033-run-the-layout-on-an-embedded-postgres.md)

## Edge Cases and Error Handling

- **A host trigger that writes the journal**: allowed; the engine then must not write journal rows or version columns itself.
- **A host assumes a role the caller named**: the host validates it; truss only records it.
- **A pooler that does not support session state**: nothing in truss needs it.

## Success Metrics

- 0 host extensions in the test host that require changing a truss table definition.
- The corpus passes on an embedded PostgreSQL.
- Each of the four hosts passes the corpus slice for every operation it advertises, with a receipt naming host, driver, Weft version, PostgreSQL version and platform.
- An import audit of each host finds no UMF, SQL-composition or decoding logic outside Weft (ADR-010 V2).

## Constraints and Assumptions

- `SET LOCAL ROLE` with `INHERIT FALSE, SET TRUE` grants needs PostgreSQL 16 or later (proposed minimum).
- Managed PostgreSQL services are unverified.

## Dependencies

- **Other features**: FEAT-004 (journal modes), FEAT-007 (conformance on embedded engines).
- **External services**: PostgreSQL roles; interface in CONTRACT-001 (extension rules).

## Out of Scope

- Choosing a host's roles or policies.
- A hosted service.
