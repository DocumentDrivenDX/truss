# Threat model: Truss's `SECURITY DEFINER` routines

**Status** Ruled. The owner ruled on 2026-12-23 (ADR-015 D13): keep the boundary and re-scope it per class, as section 8 recommends (see "Owner decision"). Docs only; no code changes.
It covers ADR-011 D8, the AGENTS.md closure rule (the graph write path is exposed only after a
closure check scoped to its installed routines passes in CI) and ADR-008. Roles are named by
function: *installer*, *installation owner*, *registrar*, *module reader*, *module writer*,
*feed consumer*, *auditor*, *person* (a login role), *host* (the embedding application).

**Source read** `main` at `1628bd51c` (release `truss-catalog-runtime/0.76-candidate`). The
facts come from the installed SQL (`packages/python/src/truss/_catalog_runtime/*.sql`), the packaged
release baseline (`_migrations/<target>.json`, which holds `pg_get_functiondef` text and the
expected ACL per role class), the installer (`catalog_runtime.py`, `_installation_privileges.py`,
`_migration_execute.py`) and the closure check (`graph_closure.py`,
`tests/test_graph_closure_native.py`). The counts come from scripts over those files, not from a
live catalog query. Stage 0 must still publish the catalog-query version.

## 1. Counts

| Measure | Value | Note |
|---|---|---|
| `SECURITY DEFINER` text matches in `_catalog_runtime/*.sql` | 256 | ADR-015 D4's figure |
| Routines in the release baseline | 530 | 532 is a text count over the SQL files |
| Baseline routines with `SECURITY DEFINER` in the function header | **252** | The other text matches are in comments, for example `runtime_person`'s comment about "a nested SECURITY DEFINER wrapper" |
| Baseline routines with `SET search_path TO 'pg_catalog', 'pg_temp'` | 530 of 530 | Every routine, definer or not |
| Definer routines with `SET row_security TO 'off'` | 240 | The layout has 0 row-level security policies, so this pins behaviour without bypassing anything today |
| Definer routines with `EXECUTE` granted to a non-owner class | 180 by name | PUBLIC 81, writer 80, reader 64, registrar 12, feed 11, administrator 2 (the classes overlap) |
| Definer routines callable only by the owner | 70 by name | 13 trigger functions, 57 internal helpers |
| Definer routines with dynamic SQL | 3 | `catalog_accept_with_keys`, `runtime_graph_bulk_begin`, `runtime_bulk_restore_surface` |
| Invoker routines granted to module roles | 4 | Pure value helpers (`query_numeric_value` and similar) |
| `_security_bootstrap/*.sql` definer routines | **36** of 38 | **Not in the 252.** Installed by the security and preparation installers, granted to an executor role |

Neither the 256 text count nor the 252 includes the 36 bootstrap definers, so stage 0's inventory is missing a file
set, not only a counting rule.

## 2. Installation: who creates what, as whom

1. The **installer** is a direct login session: `session_user = current_user`, `role` is `none`,
   a superuser or a `CREATEROLE` role with `CREATE WITH GRANT OPTION` on the database
   (`installation_administrator_with_cursor`, `protect_installation_with_cursor`). Under
   `search_path = pg_catalog, pg_temp` it runs the packaged statements, checked against the
   manifest digests (`statements.json`, `manifest.json`).
2. It creates two fresh roles, **owner** and **registrar** (the installer calls the registrar
   `client`). Both are `NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION
   NOBYPASSRLS`. It refuses if either role already exists.
3. Ownership of the `truss` schema and of every relation, routine and type in it moves to the
   owner. `ALL` is revoked from `PUBLIC`, and default privileges for the owner revoke functions
   and types from `PUBLIC`. A non-superuser installer is given `INHERIT` and `SET` on the owner,
   so the installer remains an administrator of the owner.
4. Final grants: `USAGE` on the schema and `EXECUTE` on the person wrappers go to `PUBLIC`. The
   registrar entry points go to the registrar, and two administrator routines go to the
   installer. Third-party grants that predate the installation are refused unless declared as
   tolerated, and the tolerated set must not change during installation (`managed_grants`).
5. Later, a trusted **administrator** (the installer or another holder of owner authority)
   writes `module_access` rows (document, module, reader role, writer role) with
   `configure_module_access_in_transaction`. A module role is refused if it, or any role it
   belongs to, can log in, is a superuser, has `CREATEROLE`, `CREATEDB`, replication or
   `BYPASSRLS`, is the owner or registrar, is in a server-file role, can create objects in the
   schema, or holds **any table or sequence privilege** in it. Then `EXECUTE` on the reader and
   writer routine sets is granted to those roles. Migrations grant the same sets again for every
   role named in `module_access` (`_migration_execute.py`).

Truss never grants table privileges to anyone except the owner. Every non-owner path to the data
goes through an owner-owned `SECURITY DEFINER` routine.

## 3. The routine classes

Classes are by privilege role, not by ADR-015 D4's file classes. One file class (for example
write planning and orchestration) spreads over several of these classes. The letters below are
this document's privilege classes and the same letters ADR-015 D13 uses; they are not D4's
file classes.

| # | Class | Count (by name) | Runs as | Callable by | Gate inside |
|---|---|---|---|---|---|
| P | Person wrappers (`person_*`) | 81 | owner | `PUBLIC` | `require_person_invocation` |
| M | Module originals (reads, group writes, imports, graph interface) | 144 distinct names (writer 80, reader 64, mostly shared) | owner | module reader or writer roles | `runtime_person`, then `runtime_module_writer_qualified` or `runtime_can_read_qualified` per (document, module) |
| R | Registrar and administrator entry points (catalog accept and preview, report, view basis, reset positions, install recovery, audit grant) | 12 | owner | registrar, installer | `runtime_person(true)`, or an inline administrator check (`admin_install_recovery`, `grant_import_audit_access`) |
| F | Feed consumer entry points (read, reread, acknowledge, source custody) | 11 | owner | enrolled feed consumer roles | `runtime_person` plus custody token checks |
| T | Trigger functions | 13 definer of 19 | owner | fired by any write to the table | none needed: they fire on writes, which only the owner can make today |
| H | Internal helpers (`*_at_profile`, `runtime_*`, high-water, bulk surface) | 57 | owner | owner only (no grant) | none needed: callers are already the owner |
| B | Security bootstrap (preparation permits, catalog and graph cuts, action store) | 36 | owner | a configured executor role | per-routine checks |
| I | Isolation predicates (new with the re-scoped P and M boundary; none exist today) | a small fixed set | owner | called by the row-level security policies | the predicate itself: `session_user` membership in the module's reader or writer role |

### Why each class is a definer

- **P.** A person is a login role that holds no privilege on Truss objects. The wrapper is the
  only thing `PUBLIC` can call. It checks that `session_user` belongs (through any membership
  chain) to a reader, writer, registrar or auditor role suited to the operation, that the
  original is owned by the installation owner, that `current_user` is the owner, and that the
  person can `EXECUTE` the original. Then it calls `runtime_person` and the original.
- **M.** This is where per-module authorization lives. A module writer may change only the
  modules whose `module_access.writer_role` it belongs to; a reader sees only modules it reads or
  writes. The routines then do the whole operation as the owner: key derivation, validation,
  journal rows, feed reservations and receipts, all in one transaction.
- **R and F.** Catalog acceptance writes catalog tables and assigns ids. Feed custody writes
  consumer state. Both need owner rights, kept behind a role-specific gate.
- **T.** These triggers write private tables (feed reservations, copy guards, commit checks). As
  definers they keep working, and those tables stay private, whoever does the triggering write.
  Today only the owner writes, so the flag matters only if table privileges are ever granted.
- **H.** The flag has no effect: the only callers already run as the owner, and nobody else has
  `EXECUTE`. The `SET` clauses (`row_security`, `TimeZone`, `bytea_output`, planner settings) do
  matter, and they are separate from the definer flag.
- **I.** PostgreSQL evaluates a policy expression with the privileges of the user running the
  query. A policy that reaches `type_def.module`, then `module_access`, then role membership would
  otherwise need `SELECT` on `module_access`, which discloses every module's roles. A definer
  predicate answers "may this session read or write this module" without that disclosure.

### What `runtime_person` refuses

Every M, R and F routine reaches `runtime_person`, and so does every P wrapper (a static
reachability check over the baseline, using the closure check's own `truss.<name>(` reference
rule). It refuses:

- a transaction that is not `READ COMMITTED`, or a release digest (`truss.runtime_digest`) that
  differs from the installed one;
- a server outside PostgreSQL 18.6 to 18.x;
- `SET ROLE` in effect (`role` is not `none`);
- a session role that cannot log in, or has superuser, `CREATEROLE`, `CREATEDB`, replication or
  `BYPASSRLS`;
- membership in the owner or in a server-file role;
- a role reachable by `SET` or `INHERIT` that has an unsafe attribute, or holds table or sequence
  privileges in `truss`;
- **the caller's own table or sequence privileges, or `CREATE` on the schema**;
- an owner that has drifted (the owner must not be able to log in, must be `NOINHERIT`, and so
  on).

This matters for the privilege ruling (ADR-015 D13): **today the runtime refuses to serve any person who holds a direct table
privilege.** Granting table privileges to the writer role (the repeal option that D13 rejects) breaks every P,
M, R and F call with `P1403` until `runtime_person`, `require_person_invocation`, the module
access refusal and the installation verifier all change.

## 4. What a caller can reach

| Caller | Reaches | Cannot do |
|---|---|---|
| Any login role (`PUBLIC`) | The 81 wrappers. The schema's `USAGE` and the types' `USAGE`. `require_person_invocation` refuses before any data is read, and returns no installation identity or role name | Read or write anything without enrolment |
| A person in a module reader role | Reads, queries, history, traversal and feed positions for its modules, through P or M | Write. Read other modules: `runtime_can_read_qualified` returns false |
| A person in a module writer role | Everything a reader can, plus group writes, imports and graph writes for its modules | Write other modules. Write rows the routines would not write: wrong keys, invalid values, a journal that skips a change, forged receipts |
| The registrar | Catalog accept, preview and report, view basis, graph reset | Data writes. Only when it is not also unsafe in the `runtime_person` sense |
| A feed consumer | Its own feed reads, acknowledgements and custody | Other consumers' custody |
| The installer or an administrator with owner authority | Everything, as the owner (through `INHERIT`, or `SET ROLE` to the owner) | Nothing is withheld: this role is trusted |
| A superuser | Everything. `runtime_person` refuses superusers as *persons*, which keeps them from using the person API without bounding them | Nothing |

**Identity is the session, not the host's actor field.** All gates use `session_user` and the
memberships in `pg_auth_members` at the current snapshot. Where they read those memberships,
`require_person_invocation`, `runtime_module_writer_qualified` and `runtime_can_read_qualified`
walk every membership, ignoring `inherit_option` and `set_option`. Any holder of `ADMIN` on a
module role (outside Truss's control) can enrol a person. If a host connects through one pooled
login for many end users (the host owns the pool), the database boundary is per *login*, not per
end user. Per-end-user authorization is then the host's job (ADR-008).

## 5. `search_path` and closure risks

**What holds:**

- All 530 routines pin `search_path` to `pg_catalog, pg_temp`, with `pg_temp` named last as the
  PostgreSQL documentation advises for definer functions
  (https://www.postgresql.org/docs/18/sql-createfunction.html#SQL-CREATEFUNCTION-SECURITY). A
  caller cannot shadow `pg_catalog` operators or functions, and PostgreSQL never looks up
  functions or operators in `pg_temp`.
- No definer body names a Truss relation without the `truss.` prefix, so a caller's temporary
  table cannot capture one. This was a heuristic scan for `FROM`, `JOIN`, `INTO`, `UPDATE` and
  `TABLE` followed by any of the layout's relation names.
- The owner role cannot log in, has no attributes and is `NOINHERIT`. `runtime_person` checks
  this on every call.
- The installer refuses objects in the schema that it did not create, unsupported object kinds and
  extension members. Migrations check that retained data and sequences are unchanged.
- The ADR-011 D8 check (`inspect_graph_closure`, run in CI by `test_graph_closure_native.py` and
  `test_bulk_fast_reads_native.py`) compares, for the graph interface's entry routines and their
  static call closure: each body with the baseline digest, the owner, the definer flag, the pinned
  path, the `EXECUTE` ACL per class, and the absence of table and `CREATE` privileges for the
  module roles.

**Residual risks:**

1. **The closure is static and textual.** It follows `truss.<name>(` references and the names
   that triggers, indexes, constraints, defaults, policies and rules call. It does not follow
   dynamic SQL. `runtime_graph_bulk_begin` saves trigger, constraint and index definitions into
   `truss.graph_bulk_load`, and `runtime_bulk_restore_surface` later runs that stored text as
   owner DDL (`EXECUTE r.def`). Only the owner can write that table, so this is safe today. If any
   role ever gets `INSERT` or `UPDATE` on `graph_bulk_load`, it gets arbitrary owner DDL. The
   check must name this table as part of the closure.
2. **The check covers only the graph interface.** Group writes, imports, catalog acceptance and
   feed custody are other mutation entry points that ADR-011 D8 explicitly leaves out. The
   installer's ACL verification and the migration profile check cover their ACLs, but no CI test
   compares their bodies and dependencies the way D8 does.
3. **`row_security = off` on 240 definers.** It is inert while the layout has no policies. If a
   later change brings row-level security in as the boundary (the re-scoped P and M boundary,
   section 8), every one of these routines will skip it while it still runs.
4. **Membership walks ignore `inherit_option`.** That is deliberate (a `NOINHERIT` member is
   still a member), but it means the module boundary is "is a member", not "can act as". This
   should be written down in CONTRACT-016 rather than left implicit.
5. **The 36 bootstrap definers are outside both the 252 and the D8 check.** They are granted to
   executor roles by per-feature installers.
6. **Two meanings of "closure check".** ADR-015 uses "closure check" both for ADR-011 D8 (routine
   and privilege closure) and for the `quickstart` job's *installed package closure* (no
   JavaScript or WebAssembly engine among the wheel's dependencies). V1 and D7 mean the second;
   D13 means the first. Stage 3 gates must name which one they mean.

## 6. Threats and what stops them today

| Threat | Today | If D8 and the closure rule were repealed (the option D13 rejects) |
|---|---|---|
| A module writer, using a direct SQL client, writes another module's rows | Stopped (M gate per document and module) | **Open**: table privileges are not scoped to a module, and ADR-002 forbids per-type tables |
| A module writer writes a wrong key, an invalid value, or an object row without its journal row | Stopped: only the routines write | Only what the D10 enforcement triggers and constraints check. Under ADR-015 D15 the key is no longer derived in the database, so a wrong key is caught only by the later audit (V6) |
| A reader reads modules it is not enrolled in, or reads `retained` data, history or journal for them | Stopped | **Open**: `SELECT` on the tables shows every module. Disclosure is enforced only in the host |
| A reader writes | Stopped: it has no `EXECUTE` on writer routines | Depends on which grants are made. A separate read-only role still works |
| A caller shadows a function or table through `search_path` | Stopped (pinned path, qualified names) | Moves to the host: every host statement must qualify its names or pin the path. Today four hosts would each have to get this right |
| A compromised or buggy host writes through its own credentials | Bounded by the routines' checks and module scope | Bounded only by the triggers and constraints (ADR-008 accepts this for the host's *own* modules) |
| A login that holds table privileges uses the person API | Refused by `runtime_person` | No longer meaningful: the checks must be removed |
| A routine body or ACL is changed in place after installation | Caught by the D8 check, the migration profile and `runtime_person`'s release digest | No body check is needed for logic that is no longer in the database. The remaining triggers still need one |
| The feed custody or initialization custody tables are written directly | Stopped: owner only | Must stay owner only. The trigger definers (class T) are what keep them private |

## 7. Repeal versus keep

**Repeal (rejected by D13): module roles get table privileges.**

- *Breaks:* `runtime_person` (it refuses table-privileged callers), `require_person_invocation`,
  `configure_module_access` (`unsafe_role`), the installer's final ACL check, the managed grants
  profile, `inspect_graph_closure` and its CI tests, and the native tests that check the denials
  (`test_person_invocation_native`, `test_installation_privileges_native`,
  `test_managed_platform_grants_native`, `test_graph_closure_native`, and others). These have to be
  rewritten, not deleted, because the denials they check would have to be enforced elsewhere.
- *Loses:* module isolation in the database, both for writes and for reads.
- *Amends more than ADR-011.* ADR-008 says "Native procedures still verify actual
  transaction/session identity, effective privileges, current authorization". The repeal option
  cited ADR-008 as the trusted host, but ADR-008 also requires these native checks, so repeal
  would have amended ADR-008 too. CONTRACT-016 and FEAT-009 also describe module reader and writer roles.
- *Gains:* stage 3 logic becomes plain host statements, about 180 granted definers and 57 helpers
  go, and the D8 body baseline stops being maintained for logic. Round trips get simpler.

**Keep everything (rejected by D13): logic stays in generated definers.**

- Logic stays in PL/pgSQL definers that the shared logic generates. That works against
  ADR-015 D1 (logic outside the database) and keeps a second implementation language for every
  family.
- The D8 check grows to every family's routines, with a baseline per release.
- Every host gets the same protection without having to get it right itself.

Neither is required. The boundary that matters (module isolation and per-module read disclosure
against direct SQL) is narrower than "all logic runs as the owner".

## Owner decision, 2026-12-23

ADR-015 D13 records the ruling: **keep and re-scope per class**, as section 8 recommends. Neither
repeal nor keeping everything (section 7) is taken.

- **Kept:** the trigger definers (T), the registrar and administrator entry points (R) and feed
  custody (F).
- **Kept until stage 0 classifies them:** the security bootstrap routines (B). Each is then ruled
  as T, R, F or H.
- **Re-scoped:** the person wrappers (P) and module routines (M) keep a database boundary for
  module isolation and per-module read disclosure only. Within-module semantic integrity moves
  to the shared logic and the V6 audit. The mechanism (for example generic row-level security
  policies) needs its design and cost analysis before L2 (plan family LP).
- **New, kept:** the isolation predicates (I) that the policies call.
- **No change:** the owner-only helpers (H). They are deleted with their family (stage 5).
- **The closure rule (AGENTS.md, ADR-011 D8) stays**, re-scoped to every surviving definer (T, R,
  F, B, I), not only the graph interface's, and to the surviving privilege profile. It is renamed
  so that it is distinct from the package closure check.
- ADR-011 D8 is therefore re-scoped, not repealed. **ADR-008 is not amended**: its native checks
  of session identity, effective privileges and current authorization stay, in the kept routines
  and the policies. The document edits are listed in ADR-015 D12 and the plan's stage 3
  prerequisites; they land with ADR-015, not in this document.

## 8. Ruling, per class


| Class | Ruling (adopted 2026-12-23) | What it means |
|---|---|---|
| T (13 trigger definers) | **Keep** | Unconditional. They become more important under any narrowing, because they keep private tables private while other roles write. Keep their pinned path and D8's body check |
| H (57 owner-only helpers) | **No change** | The flag is inert: only the owner calls them. They are deleted with their family (stage 5). Removing the flag first would churn the baseline and the closure check for no security gain |
| P (81 wrappers) and M (144 originals) | **Re-scope** | Keep a database boundary for **module isolation and read disclosure**, and drop it for **within-module semantic integrity**. A module writer may write wrong keys or values *in its own module* (caught by the shared logic and the V6 audit). It may not touch another module or read one it is not enrolled in. One way to do it: generic row-level security policies, one per layout table and not one per type (so compatible with ADR-002), keyed from `type_id` and `edge` endpoints through `type_def.module` to `module_access` and `session_user` membership. Module roles get no `UPDATE`, `DELETE` or `TRUNCATE` on catalog, journal, custody or feed tables. A writer may `INSERT` journal and transition rows under the module policy (`WITH CHECK`); the D10 triggers keep them append-only. Today the writer routines write the journal (`groups.sql`, `operations.sql`, `owned.sql`, `catalog-rebind.sql`), not the T triggers; afterwards the shared logic generates the journal rows and the host writes them, with no new triggers. A reader may `SELECT` catalog, journal and transition rows under the module policy, because host-issued history, change and lineage reads need them. Custody and feed tables stay owner-only, behind F and T. The policies call the I predicates. This needs a measured design and a cost analysis (ADR-008's owner clarification) before L2 (plan family LP) |
| R (12 registrar and administrator) | **Keep, as a small fixed set** | Low frequency, writes the catalog, and already checks the actor directly. The shared logic computes the revision; a definer entry point applies it and checks the registrar. Not a hot path, so the round trip cost is acceptable |
| F (11 feed custody) | **Keep** | Custody is a cross-consumer boundary, and those tables are written only by the owner |
| B (36 bootstrap) | **Keep until stage 0 classifies them** | Not in the 252. Each one is then ruled as T, R, F or H |
| I (isolation predicates, new) | **Keep** | A small fixed set of owner-owned definer functions that the P and M policies call, so that the policies do not disclose `module_access`. Pinned path, and covered by the routine closure check |
| The closure rule (AGENTS.md, ADR-011 D8) | **Keep, re-scoped** | It covers every surviving definer (T, R, F, B, I), not only the graph interface's, and the policies and grants of the re-scoped P and M boundary. That is about 72 routines plus the I predicates (T 13, R 12, F 11, B up to 36), so it stays cheap. Rename it so it cannot be confused with the package closure check |

## 9. Stage 3 obligations

The stage 3 obligations from this analysis are maintained in the plan
([shared-rust-logic-plan.md](shared-rust-logic-plan.md), "Stage 3 prerequisites"). Sections 3 to
6 are their reasoning: the refusals in section 3 explain why the grants and the refusals change in
one release, section 5 why the closure check names `truss.graph_bulk_load` and widens beyond the
graph interface, and section 6 which denials the old-versus-new fixtures must exercise.
