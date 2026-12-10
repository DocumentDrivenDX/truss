---
ddx:
  id: ADR-012
  type: adr
  activity: design
  status: accepted
  authoring:
    home: repo
  links:
    - id: truss.prd
      kind: informed_by
    - id: ADR-002
      kind: informed_by
    - id: ADR-008
      kind: informed_by
    - id: CONTRACT-001
      kind: informed_by
---

# ADR-012: Admit PostgreSQL servers of the qualified major at or above the qualified minor

## Context

Truss pinned `server_version_num == 180006` in the psycopg host profile, in the installed
runtime's install routine and in the catalog runtime installer. A managed PostgreSQL 18 service
that upgrades its minor on its own schedule (Databricks Lakebase reported 18.7) was refused by
`PsycopgHost` with "Selected psycopg/libpq/PostgreSQL tuple required", before any statement ran.

The pin was an evidence discipline, not a technical dependency. Truss was qualified on 17.11 and
16.x earlier and moved to 18.6 as the tested embedded server (`pgserver-pg18`); each move re-stated
the literal. Nothing in the host, the installed routines or the catalog layout reads a minor-specific
behaviour: they use `pg_catalog` objects, locks, `xid8`, `INCLUDE` indexes and `MAINTAIN` privilege,
all present in every 18.x. PostgreSQL's versioning policy makes minor releases of one major binary and
catalog compatible.

## Decision

- The qualified baseline is the embedded runtime's server (18.6, `_profiles/local-postgres-runtime.json`).
- The host profile, the catalog runtime installer and the installed runtime's install routine admit a
  server whose major equals the baseline's and whose minor is at least the baseline's
  (`truss._server_profile.server_version_admitted`; SQL: `server_version_num::int BETWEEN 180006 AND 189999`).
  Another major, or a minor older than the baseline, is refused.
- Every other member of the psycopg tuple stays exact: psycopg version, implementation and libpq.
- Admission is not a test claim. A minor is *tested* only when CI ran it. Tested: pgserver 18.6.
  Admitted, not run natively: later 18.x minors, including 18.7. Managed services stay unclaimed
  until probed there.
- Out of scope, still exact 18.6: the security, preparation, action-store and source-compilation
  surfaces (`_security_*`, `_preparation_*`, `_action_*`, source census, definition baseline). They
  carry their own hash-bound evidence and are outside the graph and catalog runtime path.

## Consequences

- A minor upgrade of a managed service no longer breaks adoption of the host.
- `runtime.sql` changed, so the catalog runtime manifest hash and the migration baseline changed.
  Databases installed by earlier 0.0.x versions are not migrated (existing fresh-baseline policy).
- If a later minor is found to differ in behaviour, the profile becomes an allow-list with that reason.
