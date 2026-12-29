# LP: the narrowed P and M privilege boundary

**Status** Design for family LP (ADR-015 D13; plan, "Stage 3 prerequisites"). LP.2 builds it in the
UMF crate's SQL after L1.a; LP.3 runs the Python host under it. Documents and a measurement script
only. No installed SQL changes here. The mechanism is proposed for acceptance. Its cost is not yet
accepted: D18's bar applies per document in grouped writes, and section 8 could not resolve the
groups. One-document writes add about 1 ms, a known cost of single writes that does not fail the
design. Section 8 also proposes a change that LP.2 must measure first.

Roles are named by function: *owner*, *registrar*, *installer*, *administrator*, *module reader*,
*module writer*, *person* (a login role), *host*. Privilege classes T, R, F, B, H, P, M and I are
the threat model's ([security-definer-threat-model.md](security-definer-threat-model.md), section 3).

## 1. What the boundary must do

ADR-015 D13 narrows the database boundary for classes P and M to two properties, enforced even
against direct SQL:

- **Module isolation.** A module writer cannot insert, change or delete rows of a module whose
  writer role it is not a member of.
- **Read disclosure.** A person cannot read rows of a module it is not enrolled in.

Integrity within a module (correct keys, valid values, a journal row for every change) is not
enforced by this boundary. It belongs to the shared logic and the V6 audit. The D10 enforcement
triggers and constraints stay.

The class counts this design uses are the threat model's: 252 definers in the release baseline,
plus 36 in `_security_bootstrap`. They are T 13, R 12, F 11, B 36, H 57, P 81, M 144. R6's catalog
inventory replaces them; section 11 says what changes when it lands.

## 2. Enrolment

A session is **enrolled** in a module when `session_user` is a member of the module's reader or
writer role in `truss.module_access`, directly or through any chain of `pg_auth_members` rows,
regardless of each membership's `inherit_option` and `set_option`. Membership, not the ability to
act as the role, decides enrolment. This is the rule `runtime_can_read_qualified` and
`runtime_module_writer_qualified` apply today, with the same recursive walk over
`pg_auth_members` that they use. Writer enrolment admits reads.

- Enrolment uses `session_user`, never `current_user`. `SET ROLE` cannot widen it: a session can
  only `SET ROLE` to a role it is already a member of, and membership is transitive.
- Table privileges are still checked by PostgreSQL against `current_user`, with inheritance. A
  member whose membership does not inherit holds enrolment but not the privileges. It reaches the
  tables only after `SET ROLE` to the module role, or through the kept definers. Host-issued
  statements accept `SET ROLE` for that reason. The kept definers still refuse it, as today
  (ADR-008's native checks).
- **Superusers and `BYPASSRLS` roles get no boundary at all.** PostgreSQL does not apply policies
  to them, so they read and write every module. That includes the superuser connection that a
  local `LocalPostgres` store hands its installer, and any host that connects as a superuser. Both
  attributes are trusted-administrator attributes (only a superuser can grant `BYPASSRLS`).
  `configure_module_access` keeps refusing module roles that have either attribute, and the kept
  definers keep refusing such persons, but neither stops direct SQL from such a session.
- A host that connects many end users through one pooled login gets a per-login boundary. Per end
  user authorization stays the host's (ADR-008).

CONTRACT-016 ("Module roles and enrolment") and FEAT-009 state this rule.

## 3. Roles and grants

The installer creates two more fixed roles next to the owner and the registrar, with the same
attributes (`NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS`):

- the **data reader** role, which holds every `SELECT` grant below;
- the **data writer** role, which holds every write grant below and is a member of the data reader
  role.

`configure_module_access` makes each module reader role a member of the data reader role, and each
module writer role a member of the data writer role, alongside the `EXECUTE` grants it makes today.
So table ACLs are fixed at installation and never change per module. The routine closure check
compares one fixed ACL per table, and a module's enrolment changes only memberships.

Module roles and the two data roles get no `UPDATE`, `DELETE` or `TRUNCATE` on catalog, journal,
transition, custody or feed tables, no `REFERENCES` or `TRIGGER` on any table, and no `CREATE` on
the schema. `PUBLIC` keeps `USAGE` on the schema and gets `EXECUTE` on the four read-only class I
predicates (section 5), which disclose only the caller's own enrolment.

### Tables

Every relation in the layout falls in one row. "Policy key" is the column the policy maps through
`type_def.module` or `rel_def.module` to `module_access`.

| Group | Tables | Data reader | Data writer | Policy key |
|---|---|---|---|---|
| Objects | `object` | `SELECT` | `INSERT`, `UPDATE`, `DELETE` (granted by L5, see below) | `type_id` |
| Edges | `edge` | `SELECT` | `INSERT`, `UPDATE`, `DELETE` (granted by L5) | `rel_type_id`; writes also check both endpoint types |
| Key rows | `object_key_bucket` | `SELECT` | `INSERT`, `DELETE` (granted by L5) | `type_id` |
| Journal | `journal` (parent only) | `SELECT` | `INSERT` | `entity_type`, read as a type id for `'o'` and a relationship id for `'e'` |
| Transitions | `runtime_object_transition`, `runtime_edge_transition` | `SELECT` | `INSERT` | `type_id`, `rel_type_id` |
| Attempts | `runtime_object_attempt` | `SELECT` | `INSERT` | `actor_oid` is the session's own role and `writer_xid` the current transaction |
| Definitions | `type_def`, `prop_def`, `key_def`, `rel_def`, `rel_endpoint` | `SELECT` | none | `type_id`, `rel_type_id` |
| Catalog head | `schema_head` | `SELECT` | none | no policy: one revision number, no module data |
| Owner only | every other relation: `setting`, `module_access`, `lp_module_scope`, `schema_rev`, `schema_doc`, `schema_change`, `relationship_lineage`, `object_key_reservation_bucket`, `key_bucket_guard`, `key_tombstone`, `record_source`, `edge_limit`, request receipts and their guards, the feed, custody, configuration and import tables, the load audit tables, the copy tables, the installation, epoch and migration tables, the schema caches, the catalog request and rebind tables, `catalog_acceptance_report` and `graph_bulk_load` | none | none | none |

Notes on the table:

- **Journal partitions.** Grants are on the parent only. A direct statement on a partition needs a
  privilege on that partition, so it is refused, and the parent's policies cannot be bypassed that
  way. `INSERT` through the parent routes rows under the parent's policy. The routine that creates
  partitions (`groups.sql`) grants nothing on them, and the closure check verifies that.
- **Object and edge writes are designed now and granted by L5.** L2 issues reads only. D13 names
  `INSERT` on journal and transition rows as the writer's grant, and that is what LP ships. The
  object and edge write policies are installed and covered by the closure check from LP on. The
  data writer role gets the matching `INSERT`, `UPDATE` and `DELETE` grants in the first L5 slice
  whose host statements write those tables. That is one ACL change under the same check.
- **Who writes key rows.** Today the M routines write `object_key_bucket` (`groups.sql`,
  `operations.sql`, `owned.sql`, `graph-replace.sql`) and catalog key backfill (class R) writes it
  too. In LP nothing changes: L2's host statements only read key rows. The key row policies are
  installed from LP, and the data writer gets `INSERT` and `DELETE` in the same L5 slice as object
  writes.
- **A key row cannot be written alone.** The measurement (section 8) found two things a host
  writer needs beyond the key row's own grant:
  - `object_key_bucket` has a foreign key to `key_bucket_guard`, so every new key row needs its
    guard row first. `key_bucket_guard` has no module column.
  - An expression on `object_key_bucket` calls `truss.runtime_query_single_string_key(bytea)`, and
    PostgreSQL checks `EXECUTE` on it for the inserting role. The data writer needs `EXECUTE` on
    every function that the expressions, defaults and constraints of its writable tables call. The
    routine closure check derives that set from `pg_depend` and compares it.
- **Rows today's write path writes that this design does not grant.** For one created document,
  today's path also writes `key_bucket_guard`, `object_key_reservation_bucket`, `request_receipt`
  and `request_receipt_route_guard`, and `runtime_owned_operation`. Triggers add
  `runtime_feed_reservation` and `runtime_feed_transaction_configuration` (class T, unaffected).
  None of the five written by the routine has a module column, so a policy would need a join per
  row. They stay owner-only in LP, written by the M routines. **Before L5 grants object writes, it
  must decide for each** whether it gains a module column (catalog rows only, under ADR-002),
  stays behind a kept definer that the write program calls, or moves into a class T trigger.
  `key_tombstone`, `edge_limit` and `record_source` need the same decision. Until then a host
  cannot write a key-addressed document under LP.
- **`schema_doc` stays owner-only.** It holds whole UMF documents, including modules a reader is not
  enrolled in. Readers get definitions through the per-module definition rows.
- **Edge reads check only the relationship's module.** CONTRACT-016 lists the relationships a
  caller may read; it does not hide an edge whose endpoint is in another module. Edge writes also
  require both endpoint types to be readable, so a writer cannot attach an edge to an object it
  cannot see.

## 4. Policies

Each listed table gets `ENABLE ROW LEVEL SECURITY` and is **not** forced. The owner owns every
table, so the owner and every kept definer are exempt. Policies are permissive, one per command, and
named `lp_<command>`. There is one set per layout table, never one per type, so ADR-002 holds.

This section gives the measured form, in which every policy uses a per-statement array predicate.
Section 8 proposes per-row predicates for the write commands instead. Each array predicate is
wrapped as an uncorrelated scalar subquery cast to `int[]`, so the planner runs it once per
statement as an InitPlan and still uses the `(type_id, id)` index:

```sql
CREATE POLICY lp_select ON truss.object FOR SELECT
  USING (type_id = ANY ((SELECT truss.lp_readable_types())::int[]));
CREATE POLICY lp_insert ON truss.object FOR INSERT
  WITH CHECK (type_id = ANY ((SELECT truss.lp_writable_types())::int[]));
CREATE POLICY lp_update ON truss.object FOR UPDATE
  USING (type_id = ANY ((SELECT truss.lp_writable_types())::int[]))
  WITH CHECK (type_id = ANY ((SELECT truss.lp_writable_types())::int[]));
CREATE POLICY lp_delete ON truss.object FOR DELETE
  USING (type_id = ANY ((SELECT truss.lp_writable_types())::int[]));

CREATE POLICY lp_select ON truss.edge FOR SELECT
  USING (rel_type_id = ANY ((SELECT truss.lp_readable_relationships())::int[]));
CREATE POLICY lp_insert ON truss.edge FOR INSERT
  WITH CHECK (rel_type_id = ANY ((SELECT truss.lp_writable_relationships())::int[])
    AND source_type = ANY ((SELECT truss.lp_readable_types())::int[])
    AND target_type = ANY ((SELECT truss.lp_readable_types())::int[]));

CREATE POLICY lp_select ON truss.journal FOR SELECT
  USING (CASE entity_kind
    WHEN 'o' THEN entity_type = ANY ((SELECT truss.lp_readable_types())::int[])
    ELSE entity_type = ANY ((SELECT truss.lp_readable_relationships())::int[]) END);
CREATE POLICY lp_insert ON truss.journal FOR INSERT
  WITH CHECK (xid = pg_catalog.pg_current_xact_id() AND CASE entity_kind
    WHEN 'o' THEN entity_type = ANY ((SELECT truss.lp_writable_types())::int[])
    ELSE entity_type = ANY ((SELECT truss.lp_writable_relationships())::int[]) END);

CREATE POLICY lp_insert ON truss.runtime_object_attempt FOR INSERT
  WITH CHECK (actor_oid = (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = session_user)
    AND writer_xid = pg_catalog.pg_current_xact_id());
```

The edge `UPDATE` and `DELETE` policies follow the object ones, keyed by `rel_type_id`, and the edge
`UPDATE` check repeats the endpoint test. The transition policies follow the journal's: `SELECT` by
readable type or relationship, and `INSERT` by writable type or relationship with
`writer_xid = pg_current_xact_id()`. The attempt `SELECT` policy uses the same actor test. Key
rows get `SELECT` by readable type and `INSERT` and `DELETE` by writable type. The definition
policies are `SELECT` only, by readable type or relationship. That is 24 policies in all.

The transaction tests mean a writer can only add history for its own transaction. The D10
triggers keep journal and transition rows append-only (`catalog_immutable`), and there is no
`UPDATE` or `DELETE` grant on them anyway. Journal and transition rows are generated by the shared
logic and written by the host, and no new trigger writes them (D13).

**How a denied row looks.** A `USING` clause filters rows; it does not raise. An `UPDATE` or
`DELETE` of a row the session may not write therefore reports 0 rows, which is also what a
version conflict or a missing row reports. Only a `WITH CHECK` failure raises 42501: an `INSERT`
into a foreign module, or an `UPDATE` that would move a row into one. An `UPDATE` also needs the
`SELECT` policy: PostgreSQL applies it to the rows the `WHERE` clause reads and to `RETURNING`.
So a one-row `UPDATE ... RETURNING` evaluates three policy expressions (`SELECT` `USING`, `UPDATE`
`USING`, `UPDATE` `WITH CHECK`).

The host tells denial from conflict in this order:

1. The program's first statement is `lp_admit` for each module it writes, which raises `P1403`
   unless the session is in that module's writer role. Every later statement targets types of an
   admitted module only.
2. The key read that resolves the target runs under the `SELECT` policy. After admission, "not
   found" means the key is absent, not that it is hidden.
3. An `UPDATE` with the version precondition that then reports 0 rows is a version conflict, or a
   row deleted since the key read. The program reads the row's current version once to say which.

A program that skips `lp_admit` gets 0 rows for a foreign row and cannot tell why, but it cannot
change the row either. Isolation holds; only the diagnosis is lost.

Policy expressions are stored parsed, with their functions and operators bound by OID when they are
created, so the caller's `search_path` cannot redirect them.

## 5. Class I predicates

Class I is a fixed set of owner-owned `SECURITY DEFINER` functions, each with
`SET search_path = pg_catalog, pg_temp` and `SET row_security = off`:

| Function | Volatility | `EXECUTE` | Returns |
|---|---|---|---|
| `lp_readable_types()` | `STABLE` | `PUBLIC` | type ids of every module the session is enrolled in |
| `lp_writable_types()` | `STABLE` | `PUBLIC` | type ids of every module whose writer role the session belongs to |
| `lp_readable_relationships()` | `STABLE` | `PUBLIC` | the same for relationship ids |
| `lp_writable_relationships()` | `STABLE` | `PUBLIC` | the same for relationship ids |
| `lp_scope(writing, relationships)` | `STABLE` | owner only | the shared body the four call |
| `lp_admit(document_id, module, writing)` | `VOLATILE` | data reader | admission, below |
| `lp_refresh_module_scope()` | `VOLATILE` | owner only | rebuilds `lp_module_scope` |
| `lp_may_write_type(type_id)`, `lp_may_write_relationship(rel_type_id)` | `STABLE` | `PUBLIC` | proposed in section 8: whether the session may write that type or relationship |

The policies run with the caller's privileges. If they read `module_access` directly, the caller
would need `SELECT` on it, and that would disclose every module's roles. The predicates read it as
the owner and return only the caller's own sets.

**`lp_module_scope`.** An owner-only table holds one row per `module_access` row: the reader and
writer role names and oids, and the module's type id and relationship id arrays, with an index on
each oid. `lp_scope` walks the roles `session_user` holds, recursively through `pg_auth_members`,
and joins them to the table through those indexes. So its cost grows with the number of modules
the session is enrolled in, not with the number of modules in the store. Section 8 measured an
earlier form that tested every module (`--predicate loop`). It was no cheaper at 25% enrolment and
grows with the whole store, so it is rejected. Catalog acceptance (class R) and
`configure_module_access` call `lp_refresh_module_scope` in the same transaction as their change.
So the table is derived data, never edited by hand, and it adds catalog rows only (ADR-002).

Keeping it consistent:

- **Concurrent refreshes serialise.** `lp_refresh_module_scope` first takes `FOR NO KEY UPDATE` on
  the single row of an owner-only `lp_module_scope_lock` table (ADR-002's lock-the-parent rule),
  then deletes and reinserts every row in one transaction. A second refresh waits instead of
  failing with 23505 or interleaving. Readers under `READ COMMITTED` see the old set or the new
  set, never a mixture, because each statement has one snapshot.
- **Only kept definers change the inputs.** `module_access`, `type_def` and `rel_def` are
  owner-only, written only by catalog acceptance and `configure_module_access`, and both refresh
  in the same transaction. An owner who edits those tables by hand is a trusted administrator, and
  the routine closure check reports the drift.
- **Role oids are stored, and staleness fails closed.** Each row keeps the oid that the role name
  resolved to at refresh time. If a module role is dropped and a new role takes its name, no
  session can hold the stored oid, so the walk never reaches that row, and the module's rows become
  invisible and unwritable. Nobody gains access. Dropping a module role first needs its `EXECUTE`
  grants and data role membership revoked, which is an administrator action, and running
  `configure_module_access` again refreshes the scope. The rows also keep the role names, so
  `lp_admit` can compare each stored oid with `pg_roles` and refuse with `P1403` when they differ.
  That turns a stale row into a clear refusal instead of empty results.
- The routine closure check compares the table with a fresh derivation in CI; `lp_admit`'s
  comparison is the runtime check.

**`lp_admit`.** Every host statement program begins with one `lp_admit` call per module it touches.
The shared logic emits it as the program's first statement. It does what the admission half of
`runtime_person` and `runtime_module_writer_qualified` does today:

- it refuses a release digest that differs from the installed one, a server outside 18.6 to 18.x,
  and an isolation level other than `READ COMMITTED`;
- for a write, it takes `FOR SHARE NOWAIT` on the `module_access` row and refuses with `P1403`
  unless the session is in the writer role. This keeps ADR-002's lock-the-parent rule, so access
  cannot be revoked while a writer holds it;
- for a read in a read-write transaction it takes the same share lock. In a read-only transaction
  it takes no lock, because PostgreSQL rejects `FOR SHARE` there (SQLSTATE 25006), as
  `read_type_reference` does today.

**What `lp_admit` does not bind.** It is a statement that the shared logic emits, and a direct SQL
client can skip it. So for direct SQL:

- module isolation and read disclosure still hold, because they are the policies and grants;
- the release digest, server version and isolation level checks do not bind;
- the share lock against revocation does not bind. A statement that started before a revocation
  committed still runs with the old membership, as with any PostgreSQL `REVOKE`; the next
  statement sees the new one.

Prerequisite 9 is therefore met only in part. When a P wrapper goes, **enrolment** moves into the
policies and binds every session. **Owner identity and the release digest** move into `lp_admit`
and bind only programs that call it, which are the host's generated programs. The original never
becomes callable by `PUBLIC`. A direct SQL session that skips admission gets no more than its
enrolment allows. It can, however, write rows of a release it was not built for, and the V6 audit
is what detects that.

## 6. `row_security`

Decision (prerequisite 7): **keep `SET row_security = off` on every kept definer and every class I
predicate, and never `FORCE ROW LEVEL SECURITY`.**

- The owner owns the tables, so an unforced policy never applies to it. `row_security = off`
  therefore bypasses nothing, and the kept definers behave exactly as today.
- If a later change forces row-level security, `off` makes those routines fail with SQLSTATE 42501
  instead of silently filtering rows. That fails closed.
- The routine closure check asserts `relrowsecurity` true and `relforcerowsecurity` false for each
  policed table, and `row_security=off` in each kept definer's `proconfig`.

The 240 definers that carry the setting today keep it. That includes the H helpers until stage 5
deletes them.

## 7. Refusals that change with the grants (prerequisite 2)

All of these ship in LP.2, in the same release as the grants:

| Check | Today | Under LP |
|---|---|---|
| `runtime_person` | refuses a caller, or a role reachable by `SET` or `INHERIT`, with any table or sequence privilege in `truss` | refuses any privilege outside the data reader and data writer roles' fixed ACL, and refuses direct grants to the caller. Membership of the two data roles through module roles is accepted |
| `require_person_invocation` | same refusal, before any read | same change |
| `configure_module_access`'s `unsafe_role` check | refuses a module role holding any table privilege | accepts exactly membership of the data reader or data writer role; refuses any other table privilege, and a module role that is a member of the wrong data role |
| The installer's final ACL verification | owner-only tables | the table ACLs of section 3, and the policies of section 4 by expression digest |
| The managed grants profile | no table grants to non-owners | the two data roles' grants are declared Truss-managed. Third-party grants are refused as today |
| The migration privilege profile | regrants `EXECUTE` for roles in `module_access` | also regrants the data role memberships, and refreshes `lp_module_scope` |

## 8. Cost

### The bar

ADR-015 D18: "Each of an operation's fixed functions returns set-based statements that cover the
whole batch. Before each family switches, it is measured against today's path, and ADR-014's
0.08 ms-per-document small-change budget is the bar. A family that misses it keeps one generated
set-based statement (reversal condition 2)." ADR-014 G4 states the same budget for the whole
small-change cost per document.

D18 reads the bar per document in grouped writes, against today's path. The figures that test it
are the 10- and 100-document groups. A one-document write is not held to 0.08 ms: what LP adds to
it is a known cost of single writes, recorded here, and it does not fail the design.

LP adds no logic of its own. It adds the policies' share to every host statement that L2 and L5
issue. This section therefore reports two things:

- today's path per document, which is the comparison D18 names;
- the policies' share per document for writes and per statement for reads, set against the
  0.08 ms budget.

The whole-write comparison waits for L5 (section 12).

### Method

`scripts/measure-lp-policy-cost.py` does the following:

- **Store.** It installs Truss from the `umf-truss` 0.3.0 wheel into `LocalPostgres`. The wheel's
  installed SQL differs from main's `_catalog_runtime` only by three comment lines in
  `graph-copy.sql` and the manifest digest. The server is PostgreSQL 18.7, Unix socket only,
  `fsync=on`, `synchronous_commit=on`, `shared_buffers=128MB`, `jit=on`. It accepts one UMF
  document with 100 or 300 modules, each with the quickstart's `Note` record and `references`
  relationship.
- **Enrolment and data.** It enrols one person as writer in a quarter of the modules (25 or 75)
  and loads 100 objects and 98 edges per module through today's path.
- **Today's path.** It times the person API (`apply_in_transaction`) from the client, with the
  commit included.
- **LP.** It then installs LP as the owner: the data roles, the grants of section 3 plus the L5
  write grants a write needs, `lp_module_scope`, the class I predicates and the 24 policies.
  Granting the person table privileges makes today's person API refuse it (`UnauthorizedPerson`),
  which confirms prerequisite 2.
- **Host statements.** It times them from a client (`psycopg`) over the Unix socket, unprepared
  and prepared, with row-level security on and then off for the same tables and grants. The
  order alternates each round, over 10 rounds (`--rounds 10`, recorded as `rounds` in the JSON),
  after a warm-up. The real triggers fire. Writes
  copy the row images today's path wrote (attempt, journal, transition, key), give them new ids,
  and roll back.
- **Resolution.** Each round gives one paired difference, on minus off. The spread is the
  standard deviation of those differences. A figure whose spread is at or above its overhead is
  reported as unresolved.
- **Estimator.** The script now reports the overhead as the median of the paired differences, so
  the estimate and the spread come from the same samples, and it saves the per-round samples in
  the JSON. The figures in this section come from the earlier revision, which reported the
  difference of the on and off medians. That revision did not save the per-round samples, so these
  figures cannot be recomputed with the new estimator. The resolved/unresolved verdicts use the
  same spread under both estimators, but the overheads they compare against may move. The next run
  replaces them.

The machine was shared with other workers' PostgreSQL servers and test suites, at load averages of
48 to 97 during the runs (recorded in the JSON). That raises the spreads, which is why many
figures are unresolved.

### Results: the policies' share

Overhead in ms: per document for writes, per statement for reads. ± is the spread.

| Operation | 100 modules, unprepared | 100 modules, prepared | 300 modules, unprepared | 300 modules, prepared |
|---|---|---|---|---|
| Create one document (attempt, object, guard, key, journal, transition) | unresolved (+0.554 ± 1.052) | unresolved (+1.569 ± 4.434) | unresolved (+0.503 ± 0.671) | unresolved (+1.401 ± 2.090) |
| Update one document by key (key read, attempt, update, journal, transition) | unresolved (+0.755 ± 2.478) | unresolved (+1.724 ± 3.093) | **+1.340** ± 0.610 | unresolved (+1.968 ± 2.430) |
| Create one document, one statement | unresolved (+0.563 ± 0.931) | **+1.024** ± 0.769 | **+0.936** ± 0.678 | unresolved (+0.880 ± 1.429) |
| Update one document by key, one statement | unresolved (+0.410 ± 4.820) | unresolved (+1.286 ± 3.730) | **+1.641** ± 0.660 | **+1.843** ± 0.897 |
| Create a 10-document group, one statement | unresolved (+0.030 ± 0.146) | unresolved (+0.073 ± 0.895) | unresolved (+0.105 ± 0.255) | unresolved (+0.138 ± 0.211) |
| Create a 100-document group, one statement | unresolved (-0.019 ± 0.068) | unresolved (+0.008 ± 0.120) | unresolved (+0.016 ± 0.051) | unresolved (-0.011 ± 0.061) |
| Point read by id | **+0.177** ± 0.087 | **+0.232** ± 0.155 | **+0.201** ± 0.099 | **+0.315** ± 0.296 |
| Key read (key row joined to object) | **+0.226** ± 0.163 | **+0.412** ± 0.188 | **+0.422** ± 0.268 | **+0.625** ± 0.327 |
| 100-row page of one type | unresolved (+0.117 ± 0.126) | **+0.226** ± 0.199 | unresolved (+0.189 ± 0.247) | **+0.474** ± 0.179 |
| Property filter (`props @>`) | **+0.842** ± 0.397 | **+1.172** ± 0.265 | **+0.693** ± 0.226 | **+0.945** ± 0.318 |
| Outgoing edges of a node | **+0.178** ± 0.159 | **+0.215** ± 0.085 | **+0.172** ± 0.133 | unresolved (+0.152 ± 0.317) |
| Journal history of an object | **+0.177** ± 0.119 | **+0.238** ± 0.118 | **+0.207** ± 0.168 | unresolved (+0.222 ± 0.332) |

Absolute times with row-level security off and on (prepared):

| Operation | 100 modules, RLS off / on | 300 modules, RLS off / on |
|---|---|---|
| Create one document (attempt, object, guard, key, journal, transition) | 2.477 / 4.045 | 4.871 / 6.271 |
| Update one document by key (key read, attempt, update, journal, transition) | 2.400 / 4.125 | 4.372 / 6.340 |
| Create one document, one statement | 2.157 / 3.180 | 4.436 / 5.317 |
| Update one document by key, one statement | 2.519 / 3.805 | 4.513 / 6.357 |
| Create a 10-document group, one statement | 0.327 / 0.400 | 0.486 / 0.624 |
| Create a 100-document group, one statement | 0.098 / 0.106 | 0.128 / 0.118 |
| Point read by id | 0.315 / 0.547 | 0.717 / 1.032 |
| Key read (key row joined to object) | 0.526 / 0.938 | 0.832 / 1.457 |
| 100-row page of one type | 0.346 / 0.573 | 0.735 / 1.208 |
| Property filter (`props @>`) | 0.361 / 1.533 | 0.813 / 1.758 |
| Outgoing edges of a node | 0.353 / 0.568 | 0.811 / 0.963 |
| Journal history of an object | 0.384 / 0.622 | 0.808 / 1.030 |

Today's path, client wall time per document (ms, median ± spread):

| Operation | 100 modules | 300 modules |
|---|---|---|
| Create one document | 22.14 ± 8.50 | 20.05 ± 16.76 |
| Update one document | 24.12 ± 1.21 | 23.51 ± 7.76 |
| Create 10 documents in one group | 2.93 ± 0.21 | 2.97 ± 0.50 |
| Create 100 documents in one group | 1.11 ± 0.31 | 0.99 ± 0.19 |

The rejected loop predicate (`--predicate loop`, prepared, 6 rounds, an earlier revision of the script without the one-statement cases) on the same store shape:

| Operation | 100 modules | 300 modules |
|---|---|---|
| Create one document | **+0.754** ± 0.371 | **+1.491** ± 0.831 |
| Update one document by key | **+0.678** ± 0.193 | **+2.034** ± 1.494 |
| Create a 10-document group | **+0.114** ± 0.039 | **+0.143** ± 0.085 |
| Point read by id | **+0.143** ± 0.116 | unresolved (+0.024 ± 0.187) |
| Key read | **+0.177** ± 0.164 | unresolved (+0.081 ± 0.313) |
| Property filter | **+1.239** ± 0.318 | **+0.704** ± 0.378 |
| Journal history | **+0.125** ± 0.109 | **+0.144** ± 0.079 |

Predicate cost alone, server-side, one call per statement (µs):

| Predicate, enrolled modules / modules | 3 / 12 | 25 / 100 | 75 / 300 |
|---|---|---|---|
| Empty definer function (fixed cost) | 3.9 | 4.3 | 3.8 |
| Loop over every module (rejected) | 8.3 | 22.3 | 59.0 |
| Membership walk joined to `lp_module_scope` (measured design) | 15.7 | 29.8 | 58.4 |
| Per-row write check `lp_may_write_type(type_id)` (proposed, per row) | 4.8 | 8.8 | 4.1 |
| One-row `INSERT` under the array `WITH CHECK`, per row | 12.7 | 24.3 | 58.3 |
| One-row `INSERT` under the per-row `WITH CHECK`, per row | 4.0 | 7.4 | 3.3 |
| 100-row `INSERT` under the per-row `WITH CHECK`, per row | 2.3 | 6.2 | 1.9 |

These come from separate server-side loops on a minimal schema (the scope table, the roles and
one test table), not from the committed script. They locate the cost; they are not acceptance
evidence.

### What the numbers mean

- **One-document writes carry a known cost.** Every resolved one-document figure is +0.9 to
  +1.8 ms, on a write that takes 20 to 24 ms today. The unresolved ones have medians in the same
  range. Issuing the write as one statement with data-modifying CTEs does not change this. D18 does
  not hold single writes to 0.08 ms, so this is a known cost, not a miss.
- **Set-based groups show no measurable overhead, but they are not shown to meet the budget.**
  These are the figures D18 judges. The 100-document group is unresolved within ±0.12 ms, and the 10-document group is unresolved with
  medians of +0.03 to +0.14 ms. The spread is wider than the budget, so this run cannot say either
  meets it.
- **Reads add +0.18 to +0.63 ms per statement** where resolved, more at 300 modules than at 100.
- **The property filter loses its index.** Under the policy the planner no longer uses the GIN
  index `object_query_cells_gin` for `props @>`, because `jsonb @>` is not leakproof and so cannot
  run ahead of the security qual. It scans the `(type_id, id)` index and filters, at +0.7 to
  +1.2 ms on 100 to 400 rows per type. The script's JSON records both plans. Index conditions
  built from leakproof built-in operators (integer and text equality and ranges) survive: the
  `object` primary key and `(type_id, id)`, `edge_out`, `edge_in`, `journal_entity` and the key-row
  route. Conditions on non-leakproof expressions do not, such as `props @>` and, by the same rule,
  the `journal_request` expression index on `origin #>> '{request,id}'`; the latter is not
  measured here. Large types therefore pay a scan per property query. L2 must either accept that,
  narrow such queries by key first, or serve them through a kept definer.
- **Where the cost comes from.** Each policy expression is one InitPlan per statement. Its cost is
  a fixed definer call (about 4 µs) plus a walk proportional to the session's enrolled modules
  (about 0.7 µs each). A write statement runs several expressions: an `UPDATE` runs three, and an
  `INSERT ... RETURNING` also applies the `SELECT` policy. The client-side overhead is larger
  than the server-side sum of these parts. Under this machine's load that gap is not explained.
- **Today's path** costs 20 to 24 ms per one-document write from the Python client, and
  0.58 to 0.68 ms per document in a 100-document group (the group run below). Against that, the policies add a few percent.
- **The first statement on a new connection is unresolved**: spreads of 20 to 226 ms against
  medians of +2.3 to +3.1 ms.
- **The loop predicate is rejected.** It costs about the same at 25% enrolment and grows with the
  whole store rather than with the session's enrolment.

**Verdict on cost: the run cannot show that the design meets D18.** The group figures, which D18
judges, are unresolved. The one-document cost of about 1 ms is a known cost of single writes. LP is
not ready to be accepted on cost until a group run resolves under the budget.

### Proposed change, to be measured before acceptance

Writes check each row with a per-type predicate, and only reads use the per-statement array:

- `lp_may_write_type(type_id)` and `lp_may_write_relationship(rel_type_id)` are class I definers.
  Each does one index probe into an owner-only `lp_type_scope` (one row per type or relationship,
  with its module's role oids, derived and refreshed like `lp_module_scope`) and one
  `pg_has_role(session_user, oid, 'MEMBER')`. `pg_has_role` uses the session's cached membership
  list, which PostgreSQL invalidates when memberships change. Server-side this costs 2 to 7 µs per
  row at 12, 100 and 300 modules alike (the table above).
- The `INSERT` and `DELETE` policies and the `UPDATE` `USING` and `WITH CHECK` use them. The
  `SELECT` policies keep the array form, so a page read still pays one evaluation per statement.
- Write statements take their ids from the sequences first and carry no `RETURNING`, so the
  `SELECT` policy does not apply to inserts. An `UPDATE` still pays one `SELECT` evaluation for its
  `WHERE` clause.

Estimated from the server-side parts, a one-document create would add about 20 µs and an update
about 80 µs at 75 enrolled modules. That is an estimate, not a measurement. LP.2 adds this form to
the script (`--predicate per-row`) and repeats the client runs at 100 and 300 modules, on a quiet
machine. LP is accepted on cost only if those runs resolve the 10- and 100-document group writes
under the budget per document. The one-document figures are recorded as the known cost of single writes.

Rules for the shared logic that follow from these runs, whichever predicate is chosen:

1. Issue one statement per table per group, as the set-based apply design already does
   ([graph-apply-batch-set-based.md](graph-apply-batch-set-based.md)), and prefer groups over
   single documents.
2. Take ids from the sequences before inserting, and avoid `RETURNING` on policed tables.
3. Update by key with the version precondition in the `WHERE` clause. Section 4 says how the host
   tells a denial from a conflict.

### Group run (LP.2)

D18's bar is read per document in grouped writes, against today's path (ADR-015 D18). This run
times only those writes: `scripts/measure-lp-policy-cost.py --groups --rounds 10 --scale 3`, at
100 and 300 modules. The method is the one above: one host-shaped
statement per group on the real layout with its triggers, row-level security on and off for the
same grants, the order alternating each round, and rolled back. The overhead is the median of the
ten paired differences and the spread is their standard deviation. The script records the load
average every round, the per-round samples, and a verdict per cell:

- **meets** when overhead plus spread is below 0.08 ms per document;
- **misses** when overhead minus spread is at or above 0.08 ms;
- **undetermined** otherwise.

**Machine state.** The first run was provisional: the load average was 26 to 35 in every timed
round. This one ran on the same laptop with other sessions open, not a machine free of them. The
one-minute load average per round was 2.6 to 3.2 at 100 modules and 5.0 to 6.0 at 300 modules, above
the under-2 bar below. The wheel was built from main at `0156cc1f6`, whose installed SQL is
unchanged on this path. Rounds, scale, method and verdict rules are as above.

Policies' share per document (ms, median of paired differences ± spread) and verdict:

| Group | 100 modules, unprepared | 100 modules, prepared | 300 modules, unprepared | 300 modules, prepared |
|---|---|---|---|---|
| 10 documents | +0.050 ± 0.019, meets | +0.037 ± 0.018, meets | +0.081 ± 0.013, undetermined | +0.081 ± 0.019, undetermined |
| 100 documents | +0.005 ± 0.002, meets | +0.004 ± 0.007, meets | +0.008 ± 0.009, meets | +0.009 ± 0.004, meets |

Today's path, client wall time per document (ms, median ± spread), and the policies' share against
it:

| Group | 100 modules | 300 modules | Policies' share |
|---|---|---|---|
| 10 documents | 1.55 ± 0.15 | 1.98 ± 0.16 | 2.4% to 4.1% |
| 100 documents | 0.58 ± 0.01 | 0.68 ± 0.01 | 0.6% to 1.3%, from unrounded values |

What it shows:

- **100-document groups meet the bar** in all four cells, with every upper bound under 0.02 ms per
  document.
- **10-document groups meet the bar at 100 modules** in both forms.
- **10-document groups at 300 modules do not meet the bar, and are not a resolved miss either.**
  Both medians are +0.081 ms per document, on the 0.08 ms budget, with spreads of 0.013 and 0.019.
  The upper bounds are 0.095 and 0.100 ms, so the run cannot say they meet it. The medians were above the
  budget in the first run too (+0.10 and +0.12 ms). Read plainly: groups of 10 documents at 300
  modules sit at the budget and are not shown to be under it, so they are treated as missing it.
- **Groups under about 15 documents at 300 modules** are therefore not shown to meet the bar. The
  figures fit a fixed policy cost of about 0.8 ms per group statement at 300 modules. That figure
  is inferred from these two cells (0.081 ms times 10 documents), not measured, and it is far above
  the roughly 57 µs the server-side parts add up to ("Where the cost comes from"), whose client-side
  gap is still unexplained. A fixed cost is shared ten ways by a 10-document group and a hundred
  ways by a 100-document group. If it held, groups of about 15 or more would be under the budget.
  That extrapolation is untested: only the 10- and 100-document sizes were run.
- This run does not meet the quiet-machine conditions below (load under 2), so a clean run could
  move the 300-module 10-document cells either way.
- The denial fixtures of section 10 gave the same results in all runs.

A quiet run needs:

- no other agents' test suites or PostgreSQL servers on the machine, with the one-minute load
  average under 2 in every round (the script records it);
- the same command at 100 and 300 modules;
- a spread under about 0.02 ms for the 10-document groups at 300 modules. This run's spreads were
  0.013 and 0.019. The median now sits on the budget, so a run that resolves it needs a spread well
  under that, or `--rounds` and `--scale` raised.

The proposed per-row write predicate is not part of this run. Groups use the measured array form.

**Small groups are batched.** A group statement pays a fixed policy cost, so groups under about 15
documents are not shown to meet the bar at 300 modules (owner ruling on item 109: batch small groups
to 15 or more documents; measure the other fix before changing the budget). The rule in force:

- the batched import's chunk is the group statement. Its chunk size is 15 to 128 records, default
  128. `BatchedImportRuntimeContext.input` and `run_batched_import` refuse a smaller size
  (`MINIMUM_CHUNK_SIZE` in `batched_import.py`). The installed routine takes the size from the
  input and is unchanged.
- a load of fewer than 15 records, or the last chunk of a load, is still one smaller statement. The
  host does not pad it.
- a group the caller assembles with `apply_group` is applied as given. It is one atomic request, so the
  host does not merge or split it; callers should assemble 15 or more documents per group when they can.

### Per-row write predicate run (LP.2)

The other fix from "Proposed change": `scripts/measure-lp-policy-cost.py --groups --rounds 10
--scale 3 --predicate per-row` installs `lp_type_scope` and `lp_relationship_scope` (owner-only, one
row per type or relationship with its module's writer role oid), the class I definers
`lp_may_write_type(type_id)` and `lp_may_write_relationship(rel_type_id)`, and uses them in every
write policy (`INSERT`, `DELETE`, and the `UPDATE` `USING` and `WITH CHECK`, the key rows, the
journal and the transitions). Read policies keep the array form. The denial fixtures gave the same
results as the array form. The budget is unchanged at 0.08 ms per document.

The array form (before) and the per-row form (after), each run once at 100 and 300 modules in this
order (before, then after, at 100 modules, then at 300), on the machine's state below. Policies'
share per document, ms, median ± spread; unprepared and prepared are shown as `u` and `p`:

| Group | Modules | Before (array), u / p | After (per-row), u / p |
|---|---|---|---|
| 10 documents | 100 | +0.036 ± 0.022, meets / +0.036 ± 0.006, meets | +0.031 ± 0.021, meets / +0.033 ± 0.017, meets |
| 10 documents | 300 | +0.075 ± 0.020, undetermined / +0.076 ± 0.023, undetermined | +0.054 ± 0.020, meets / +0.050 ± 0.021, meets |
| 100 documents | 100 | +0.005 ± 0.006, meets / +0.002 ± 0.010, meets | +0.018 ± 0.008, meets / +0.018 ± 0.008, meets |
| 100 documents | 300 | +0.008 ± 0.004, meets / +0.008 ± 0.008, meets | +0.034 ± 0.002, meets / +0.028 ± 0.007, meets |

Today's path per document (ms): 10 documents 1.45 to 1.86, 100 documents 0.55 to 0.66, as in each
run's JSON.

**Machine state.** The one-minute load average per round was 1.9 to 2.2 (array, 100 modules), 2.6 to
2.9 (per-row, 100), 3.4 to 4.3 (array, 300) and 2.0 to 2.3 (per-row, 300). That is above the under-2
bar of the quiet run above in most rounds, with other sessions' work on the same machine, so the
runs differ in load and each cell is one run.

What it shows:

- **The per-row form points to meeting the bar for 10-document groups at 300 modules.** The cell goes
  from undetermined (+0.075) to meets (+0.050 to +0.054, upper bound 0.074), which is the cell the
  array form left open. The two runs had different load and the change is about one spread, so this
  is a direction, not a resolved result.
- **It costs more on large groups.** The check runs once per row, so 100-document groups rise from
  +0.002 to +0.008 up to +0.018 to +0.034 ms per document. They still meet the bar, with upper bounds
  of 0.026 to 0.036 ms.
- The per-row form meets the bar in all eight cells. The array form meets in six and leaves the two
  300-module 10-document cells undetermined.
- The load differs between the two runs at the same module count, so a difference under about
  0.02 ms is not a finding. The 10-document 300-module change (-0.02 to -0.025) is about one
  spread; treat "per-row resolves it" as the direction, to be confirmed on a machine under load 2.

## 9. Routine closure check (prerequisite 5, 8)

ADR-011 D8's check is renamed the **routine closure check**, to keep it apart from the package
closure check (the `quickstart` job's check that the installed wheel's closure has no JavaScript or
WebAssembly engine). From LP.2 its scope is:

- **Routines:** every surviving definer of classes T, R, F, B and I, not only the graph interface's
  call closure. For each, the body digest against the release baseline, the owner, the definer
  flag, `proconfig` (the pinned `search_path` and `row_security=off`) and the `EXECUTE` ACL. The
  closure follows `truss.<name>(` references, and the functions called by triggers, indexes,
  constraints, defaults and policies.
- **Policies:** for each policed table, `relrowsecurity` true and `relforcerowsecurity` false, and
  the set of policies with each `pg_get_expr` text digest equal to the baseline. No other table has
  a policy.
- **Privileges:** the table and sequence ACLs equal section 3's, and module roles hold no privilege
  except through the two data roles. No `CREATE` on the schema for anyone but the owner. The
  journal's partitions carry no grant.
- **`graph_bulk_load`:** named in the closure and owner-only, because `runtime_bulk_restore_surface`
  runs the DDL text stored there as the owner.
- **`lp_module_scope`:** equal to a fresh derivation from `module_access`, `type_def` and `rel_def`.
- **Expression functions:** the functions that the expressions, defaults and constraints of the
  writable tables call (found through `pg_depend`), with `EXECUTE` for the data writer and nothing
  else. Today that set is `runtime_query_single_string_key(bytea)` (section 3).

Size: about 72 routines today (T 13, R 12, F 11, and B up to 36), plus the 7 in class I, 24 policies
(section 4: object 4, edge 4, key rows 3, journal 2, transitions 4, attempts 2, definitions 5) and
one ACL per table. That is small enough to run on every CI build. Until LP.2 ships,
`inspect_graph_closure` keeps gating the graph write path as ADR-011 D8 states.

## 10. Denial fixtures (prerequisite 4) and path safety (prerequisite 6)

The script's `denials` block runs the core denials on the real store under LP. Each is refused with
42501: a foreign-module insert, retyping an object, journal update and delete, direct reads of
`module_access`, a journal partition and `graph_bulk_load`, and a feed reservation insert. A
foreign module's rows are invisible. LP.2 turns each into a database fixture in
`fixtures/truss-db/`, run old against new (V8):

| Fixture | Expected under LP |
|---|---|
| Write to another module | `INSERT`, `UPDATE` or retyping an object into a foreign module is refused by `WITH CHECK` (42501) |
| Read of an unenrolled module | zero rows, no error |
| Reader tries to write | 42501: the data reader role has no write grant |
| Unenrolled `PUBLIC` caller | 42501 on every table: no grant |
| `SET ROLE` to a module role | allowed for host statements, with the same rows as without it. Refused by the kept definers as today |
| Superuser person | the kept definers refuse it, as today; policies do not bind it (trusted) |
| Person holding a table privilege outside the allowed set | the kept definers and `lp_admit` refuse it with `P1403` |
| Direct `INSERT` of another module's journal or transition row | 42501 |
| Journal row for another transaction | 42501 (`xid` test) |
| Direct `UPDATE` or `DELETE` on journal rows | 42501 (no grant), and `catalog_immutable` behind it |
| Any direct write to feed and custody tables | 42501 |
| Direct `SELECT` on `module_access` or a journal partition | 42501 |

**Path safety.** Policy expressions and class I bodies do not depend on the caller's path (section
4, and the pinned `proconfig`). Host statements must not either. CONTRACT-015's `transaction_setup`
obligation runs `SET LOCAL search_path = pg_catalog, pg_temp` before the program's first statement,
and every generated statement names Truss relations with `truss.`. A fixture runs with a hostile
`search_path` (a schema ahead of `pg_catalog` that defines `=` for `integer`) and temporary tables
that shadow layout names, and must see the same outcome.

## 11. What R6 changes

When the catalog inventory lands (`docs/helix/02-design/inventory/routines.json`):

- the T, R, F and B counts in section 9 are replaced with catalog counts, and each B routine gets
  its class, which fixes the closure's routine list;
- the owner-only group in section 3 is checked against every table the inventory lists, and any
  table it misses is owner-only by default;
- the 240 `row_security=off` definers are confirmed from `proconfig`.

None of these changes the mechanism.

## 12. Not proved here

- **The proposed per-row write predicate** (section 8) has only server-side figures. It has no
  client-side run at 100 and 300 modules, so it is not shown to meet the budget.
- **The whole write under LP.** D18 compares a family's new path with today's path. LP has no new
  write path to time yet, because a key-addressed write also needs the rows that section 3 keeps
  owner-only. Section 8 reports today's path and the policies' share separately. L5's switch
  measurement is the D18 comparison.
- **Commit-time checks.** Host-shaped writes roll back, so the deferred class T checks
  (`runtime_object_commit_check`, `runtime_create_commit_check`) never run in the timed window.
  They run as the owner, so policies do not apply to them, but their cost under host-written rows
  is not measured.
- **The estimator.** Section 8's figures are differences of medians from a revision that did not
  save per-round samples. They are not recomputed as medians of paired differences.
- **Noise.** The runs shared the machine with other workers at load averages of 48 to 97. Many
  figures are unresolved for that reason, including the 10- and 100-document groups and the first
  statement on a new connection. The gap between client-side overhead and the server-side parts is
  not explained.
- **Not measured:** the `journal_request` expression index under the policy, the cost of
  `lp_admit` (once per program per module), more than 300 modules, and enrolment other than 25%.
- The refusal changes of section 7 are specified, not built; LP.2 builds them in UMF. The script
  confirms only that today's person API refuses a person once it holds the LP grants.
