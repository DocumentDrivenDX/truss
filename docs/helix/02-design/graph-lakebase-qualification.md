# Qualifying the graph interface on Lakebase

**Status** Plan for owner review. The qualification run and its CI test exist
(CONTRACT-016 "Qualifying a server", AC21). This plan covers what is left before
Lakebase can be claimed. ROADMAP lists Lakebase as not qualified, and that stays
true until step 3 is done.

## What "qualified" means here

A support claim needs a CI test that exercises it (AGENTS.md). For a server, that
test is the qualification run (`packages/python/tests/graph_qualification.py`),
and it has to pass on the server itself. It installs Truss as a non-superuser with
the platform's tolerated grantees (CONTRACT-008), registers a catalog, grants module
access, passes the scoped closure check (ADR-011 D8), and runs every graph
operation, including the string property limit. One manual pass is evidence. It is
not a claim.

## Done

- The run is target-agnostic. It needs an installer login to a fresh database and
  an ordinary person login, and it produces a JSON receipt (server version,
  installer attributes, event triggers, client versions, each step's outcome).
- Every pull request runs it on a local PostgreSQL 18.7 shaped like Lakebase. The
  installer has `CREATEROLE` and no superuser, and superuser-owned
  `ddl_command_end` triggers grant the four platform roles recorded in CONTRACT-008
  on every new object. A second case shows that leaving out those roles stops the
  install with `third_party_grant`.
- `HostSuppliedServerQualification` runs the same harness against
  `TRUSS_QUALIFY_ADMIN_URI` / `TRUSS_QUALIFY_PERSON_URI` when both are set. It
  skips otherwise.

## Steps left

1. **Run it once on Lakebase (operator).** Use a disposable Lakebase Autoscaling
   project or branch on PostgreSQL 18.x at or above 18.6, with native PostgreSQL
   password logins enabled. The installer is the operator's role (a member of
   `databricks_superuser`, with `CREATEROLE`). Create an ordinary login role for the
   person. Derive `<dboid>` from
   `SELECT oid FROM pg_database WHERE datname = current_database()`, then run:

   ```sh
   TRUSS_QUALIFY_ADMIN_URI=... TRUSS_QUALIFY_PERSON_URI=... \
     python packages/python/tests/graph_qualification.py \
       --tolerated-grantee databricks_gateway --tolerated-grantee databricks_superuser \
       --tolerated-grantee databricks_reader_<dboid> --tolerated-grantee databricks_writer_<dboid> \
       --receipt /tmp/lakebase-receipt.json
   ```

   Record the outcome in CONTRACT-016 as an "Observed on Lakebase" note, the way
   CONTRACT-008 records its probe: the server version, the step outcomes and any
   step that failed. Do not commit the receipt file, because run outputs stay out
   of the repository.
2. **Fix what the run finds.** These are the expected risks, each one checked by
   a step:
   - `install`: event triggers that grant to a role not in the list, or a grant
     on a routine or type. Fix by extending the tolerated list (CONTRACT-008
     policy), never by trusting by name pattern.
   - `closure`: a platform grant that reaches the module roles or `PUBLIC` on a
     graph routine. This would need a CONTRACT-008 or ADR-011 decision, not a
     silent exemption.
   - `catalog`: catalog preparation uses embedded JavaScript (`mini-racer`,
     ADR-011). It runs on the machine that runs the harness, not on Lakebase,
     so it is not a server risk. It is a risk for a Databricks App host, which is
     out of scope here.
   - Connection lifetime: OAuth tokens last about an hour, and Autoscaling
     compute can suspend when idle. The harness takes minutes, so neither shows
     up in it. A long-lived application must reconnect. The host owns the pool
     (AGENTS.md), so Truss needs no change, but a feed reader must resume from
     its last position after a reconnect. CONTRACT-006 already requires this.
3. **Repeat it in CI (needs owner decisions, below).** Add a workflow that
   creates a Lakebase branch, runs `test_graph_qualification_native.py` with the
   three `TRUSS_QUALIFY_*` variables, and deletes the branch. Run it on a schedule
   and before each release. Then change ROADMAP and README to claim Lakebase for
   the graph interface on the versions the receipt names.
4. **Widen beyond the graph interface (later, separate).** The run covers
   CONTRACT-016 only. Claiming Lakebase for the rest of the engine (bulk load,
   copy stores, temporal values, queries) needs those suites pointed at the same
   database. Bulk COPY and copy stores also depend on `fsync` being reported as
   on, which a managed service may hide.

## Open questions for the owner

1. **CI access to Lakebase.** Step 3 needs a Databricks workspace that CI can
   reach, a service principal that can create and delete Lakebase branches, and
   repository secrets for it. *Recommendation:* a dedicated low-cost project that
   is used only for qualification, with one branch per run. Run it nightly and
   before releases, not on every pull request.
2. **Who runs step 1.** It needs an operator with a Lakebase project.
   *Recommendation:* the workspace operator who did the 2026-12-10 CONTRACT-008
   probe, using a short-lived project.
3. **Far-over-limit error shape (from the string limit work).** A graph write
   whose Weft request is over about 8 MiB returns an `execution_obligation`
   error rather than `GraphRefused(invalid, resource)` (CONTRACT-016 "String
   property size"). *Recommendation:* ask Weft to report its request bound as a
   refusal with detail `resource`, so callers handle every size case one way.
   Until then the behaviour is documented and pinned by AC22.
