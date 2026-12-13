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

- The qualified floor is PostgreSQL 18.6 (`server_version_num >= 180006` and `< 190000`, anchored in
  `_profiles/local-postgres-runtime.json`, `_catalog_runtime/manifest.json`, and the query ABI
  manifests). It is separate from newer PostgreSQL 18.x security releases carried by the Go embedded
  runtime (`hosts/go`) or installed via `pgserver-pg18>=18.6.1,<19`, and is not bumped on minor
  point releases (see [PostgreSQL security release runbook](../../../postgresql-security-release.md)).
- Every PostgreSQL server-version check across Python modules, embedded SQL, and tests — including
  the host profile, the catalog runtime installer, the installed runtime's install routine,
  `truss-migrate`, and the security, preparation, action-store, source-census, and
  source-compilation surfaces (`_security_*`, `_preparation_*`, `_action_*`, `_source_census`,
  `_catalog_installation`, `_installed_admission_inventory`, `_native_source_observation`,
  `_current_query_*`) — admits any server whose major equals the floor's and whose minor is at least
  the floor's (`truss._server_profile.server_version_admitted`; SQL:
  `server_version_num::int NOT BETWEEN 180006 AND 189999` / `>= 180006` and `< 190000`). Another
  major, or a minor older than the floor, is refused.
- The local embedded runtime (`packages/python/pyproject.toml` `[local]` extra and
  `truss.local_runtime.LocalPostgres`) accepts `pgserver-pg18>=18.6.1,<19`
  (`truss._server_profile.runtime_version_admitted`) and reads the server version from the installed
  runtime (`SHOW server_version` / `SHOW server_version_num`) rather than comparing against a fixed
  version string.
- Every other member of the psycopg tuple stays exact: psycopg version, implementation and libpq.
- Admission is not a test claim. A minor is *tested* only when CI ran it. Tested: pgserver 18.7
  (previously 18.6). Admitted, not run natively: later 18.x minors. Managed services stay unclaimed
  until probed there.

### Amendment — extend floor admission across all surfaces (2026-12-12)

The initial revision of ADR-012 left the security, preparation, action-store, source-compilation,
and local `pgserver-pg18` surfaces pinned to exact 18.6. Per the owner's decision ("We need to stop
ourselves from blocking on such trivial minor point releases as postgres 18.6 vs 18.7."), exact
PostgreSQL minor equality checks are replaced with the 18.6 floor (`>= 180006` and `< 190000`)
everywhere in Python, embedded SQL, and tests, and the local runtime accepts
`pgserver-pg18>=18.6.1,<19` while reading the server version from the installed runtime. The 18.6
floor and `_catalog_runtime` manifest / query ABI metadata remain unchanged so `release_sha256` does
not churn on point releases.

## Consequences

- A minor upgrade of a managed service or a new `pgserver-pg18` point release no longer breaks host
  adoption, local runtime startup, or internal security/preparation/action-store checks.
- The initial revision changed `runtime.sql`, which updated the catalog runtime manifest hash and
  the migration baseline; databases installed by earlier 0.0.x versions are not migrated (existing
  fresh-baseline policy). The 2026-12-12 extension leaves `_catalog_runtime/` and `release_sha256`
  unchanged.
- If a later minor is found to differ in behaviour, the profile becomes an allow-list with that reason.
