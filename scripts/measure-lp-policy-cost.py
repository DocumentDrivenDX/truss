#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Measure the LP row-level security boundary on a real Truss store (lp-privilege-boundary.md).

Starts `LocalPostgres` (private PostgreSQL 18, Unix socket only), installs Truss, accepts one UMF
document with `--modules` modules, and enrols a person as writer in a quarter of them. It then:

1. times today's path, the person API through the installed routines, from the client;
2. installs the LP design as the owner: data roles, grants, `lp_module_scope`, the class I
   predicates and every policy of section 4;
3. times host-shaped statements on the real layout and its triggers, from a client over the
   Unix socket, unprepared and prepared, with row-level security on and off for the same role,
   alternating the order each round, plus the first statement of a new connection.

With `--groups` it times only grouped writes of 10 and 100 documents, today's path and the
host-shaped group statement, and judges the policies' share per document against ADR-015 D18's
0.08 ms budget.

    python scripts/measure-lp-policy-cost.py --modules 100 --json out.json
    python scripts/measure-lp-policy-cost.py --modules 100 --groups --json groups.json

Needs `umf-truss[local,native]` (it brings `pgserver-pg18` and `psycopg`). Prints one JSON object.
"""
import argparse
import json
import os
import re
import statistics
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg import sql
from truss import (CatalogDocument, CatalogRuntimeConfiguration, LocalPostgres, ModuleAccessGrant, Ok,
                   adopt_psycopg_host, create_reference_assembly)
from truss.contracts import MapValue, TextValue
from truss.groups import (AliasObjectReference, AuthoredValue, CreateEdge, CreateObject, NullOrderKey,
                          RootlessOwnership, StoredObjectReference, UpdateObject)

EXAMPLE = Path(__file__).resolve().parents[1] / 'packages/python/examples/notes.umf.json'
OPTIONS = '-c statement_timeout=60000'

POLICED = ('object', 'edge', 'object_key_bucket', 'journal', 'runtime_object_transition',
           'runtime_edge_transition', 'runtime_object_attempt', 'type_def', 'prop_def', 'key_def',
           'rel_def', 'rel_endpoint')

READ_TYPES = '((SELECT truss.lp_readable_types())::int[])'
WRITE_TYPES = '((SELECT truss.lp_writable_types())::int[])'
READ_RELS = '((SELECT truss.lp_readable_relationships())::int[])'
WRITE_RELS = '((SELECT truss.lp_writable_relationships())::int[])'
ACTOR = '(SELECT oid FROM pg_catalog.pg_roles WHERE rolname = session_user)'
XACT = 'pg_catalog.pg_current_xact_id()'


def lp_sql(owner, reader, writer, predicate):
    t, w, r, wr = READ_TYPES, WRITE_TYPES, READ_RELS, WRITE_RELS
    policies = [
        ('object', 'SELECT', f'type_id = ANY {t}', None),
        ('object', 'INSERT', None, f'type_id = ANY {w}'),
        ('object', 'UPDATE', f'type_id = ANY {w}', f'type_id = ANY {w}'),
        ('object', 'DELETE', f'type_id = ANY {w}', None),
        ('edge', 'SELECT', f'rel_type_id = ANY {r}', None),
        ('edge', 'INSERT', None, f'rel_type_id = ANY {wr} AND source_type = ANY {t} AND target_type = ANY {t}'),
        ('edge', 'UPDATE', f'rel_type_id = ANY {wr}',
         f'rel_type_id = ANY {wr} AND source_type = ANY {t} AND target_type = ANY {t}'),
        ('edge', 'DELETE', f'rel_type_id = ANY {wr}', None),
        ('object_key_bucket', 'SELECT', f'type_id = ANY {t}', None),
        ('object_key_bucket', 'INSERT', None, f'type_id = ANY {w}'),
        ('object_key_bucket', 'DELETE', f'type_id = ANY {w}', None),
        ('journal', 'SELECT', f"CASE entity_kind WHEN 'o' THEN entity_type = ANY {t} ELSE entity_type = ANY {r} END",
         None),
        ('journal', 'INSERT', None,
         f"xid = {XACT} AND CASE entity_kind WHEN 'o' THEN entity_type = ANY {w} ELSE entity_type = ANY {wr} END"),
        ('runtime_object_transition', 'SELECT', f'type_id = ANY {t}', None),
        ('runtime_object_transition', 'INSERT', None, f'writer_xid = {XACT} AND type_id = ANY {w}'),
        ('runtime_edge_transition', 'SELECT', f'rel_type_id = ANY {r}', None),
        ('runtime_edge_transition', 'INSERT', None, f'writer_xid = {XACT} AND rel_type_id = ANY {wr}'),
        ('runtime_object_attempt', 'SELECT', f'actor_oid = {ACTOR}', None),
        ('runtime_object_attempt', 'INSERT', None, f'actor_oid = {ACTOR} AND writer_xid = {XACT}'),
        ('type_def', 'SELECT', f'type_id = ANY {t}', None),
        ('prop_def', 'SELECT', f'type_id = ANY {t}', None),
        ('key_def', 'SELECT', f'type_id = ANY {t}', None),
        ('rel_def', 'SELECT', f'rel_type_id = ANY {r}', None),
        ('rel_endpoint', 'SELECT', f'rel_type_id = ANY {r}', None),
    ]
    if predicate == 'per-row':
        policies = [(table, command, per_row(using), per_row(check)) for table, command, using, check in policies]
    scope = SCOPE_LOOP if predicate == 'loop' else SCOPE_MEMBERSHIP
    statements = [f'SET ROLE {owner}', PREDICATES.replace('@@SCOPE@@', scope)]
    if predicate == 'per-row':
        statements.append(PER_ROW_PREDICATES)
    for table in POLICED:
        statements.append(f'ALTER TABLE truss.{table} ENABLE ROW LEVEL SECURITY')
    for table, command, using, check in policies:
        text = f'CREATE POLICY lp_{command.lower()} ON truss.{table} FOR {command}'
        if using:
            text += f' USING ({using})'
        if check:
            text += f' WITH CHECK ({check})'
        statements.append(text)
    reads = ', '.join(f'truss.{t}' for t in POLICED + ('schema_head',))
    statements += [
        f'GRANT SELECT ON {reads} TO {reader}',
        f'GRANT INSERT ON truss.journal, truss.runtime_object_transition, truss.runtime_edge_transition, '
        f'truss.runtime_object_attempt TO {writer}',
        f'GRANT INSERT, UPDATE, DELETE ON truss.object, truss.edge TO {writer}',
        f'GRANT INSERT, DELETE ON truss.object_key_bucket TO {writer}',
        f'GRANT INSERT ON truss.key_bucket_guard TO {writer}',
        f'GRANT USAGE ON SEQUENCE truss.id_seq, truss.journal_seq, truss.key_storage_row_seq, '
        f'truss.runtime_object_transition_seq, truss.runtime_edge_transition_seq TO {writer}',
        'SELECT truss.lp_refresh_module_scope()',
    ]
    if predicate == 'per-row':
        statements.append('SELECT truss.lp_refresh_type_scope()')
    statements += [
        'RESET ROLE',
    ]
    return statements, len(policies)


def per_row(text):
    if text is None:
        return None
    for call, function in ((WRITE_TYPES, 'lp_may_write_type'), (WRITE_RELS, 'lp_may_write_relationship')):
        text = re.sub(rf'\b(\w+) = ANY {re.escape(call)}', rf'truss.{function}(\1)', text)
    return text


PER_ROW_PREDICATES = """
CREATE TABLE truss.lp_type_scope (type_id int PRIMARY KEY, writer_oid oid NOT NULL);
CREATE TABLE truss.lp_relationship_scope (rel_type_id int PRIMARY KEY, writer_oid oid NOT NULL);
CREATE FUNCTION truss.lp_refresh_type_scope() RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
  SELECT 1 FROM truss.lp_module_scope_lock WHERE singleton_id = 1 FOR NO KEY UPDATE;
  DELETE FROM truss.lp_type_scope;
  DELETE FROM truss.lp_relationship_scope;
  INSERT INTO truss.lp_type_scope SELECT t.type_id, s.writer_oid FROM truss.lp_module_scope s,
    LATERAL unnest(s.type_ids) AS t(type_id);
  INSERT INTO truss.lp_relationship_scope SELECT t.rel_type_id, s.writer_oid FROM truss.lp_module_scope s,
    LATERAL unnest(s.rel_type_ids) AS t(rel_type_id);
$$;
CREATE FUNCTION truss.lp_may_write_type(tid int) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
  SELECT coalesce((SELECT pg_has_role(session_user, s.writer_oid, 'MEMBER')
                   FROM truss.lp_type_scope s WHERE s.type_id = tid), false)
$$;
CREATE FUNCTION truss.lp_may_write_relationship(rid int) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
  SELECT coalesce((SELECT pg_has_role(session_user, s.writer_oid, 'MEMBER')
                   FROM truss.lp_relationship_scope s WHERE s.rel_type_id = rid), false)
$$;
REVOKE ALL ON FUNCTION truss.lp_refresh_type_scope(), truss.lp_may_write_type(int),
  truss.lp_may_write_relationship(int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION truss.lp_may_write_type(int), truss.lp_may_write_relationship(int) TO PUBLIC;
"""

SCOPE_LOOP = """
CREATE FUNCTION truss.lp_scope(writing boolean, relationships boolean) RETURNS int[]
LANGUAGE plpgsql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
DECLARE
  granted int[] := '{}';
  m record;
BEGIN
  FOR m IN SELECT s.reader_oid, s.writer_oid, s.type_ids, s.rel_type_ids FROM truss.lp_module_scope s LOOP
    IF pg_has_role(session_user, m.writer_oid, 'MEMBER')
       OR (NOT writing AND pg_has_role(session_user, m.reader_oid, 'MEMBER')) THEN
      granted := granted || CASE WHEN relationships THEN m.rel_type_ids ELSE m.type_ids END;
    END IF;
  END LOOP;
  RETURN granted;
END;
$$;
"""

SCOPE_MEMBERSHIP = """
CREATE INDEX lp_module_scope_reader ON truss.lp_module_scope (reader_oid);
CREATE INDEX lp_module_scope_writer ON truss.lp_module_scope (writer_oid);
CREATE FUNCTION truss.lp_scope(writing boolean, relationships boolean) RETURNS int[]
LANGUAGE plpgsql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
DECLARE
  granted int[];
BEGIN
  WITH RECURSIVE held(role_oid) AS (
    SELECT session_user::regrole::oid
    UNION
    SELECT m.roleid FROM pg_catalog.pg_auth_members m JOIN held h ON m.member = h.role_oid)
  SELECT coalesce(array_agg(ids.id), '{}') INTO granted
  FROM (SELECT CASE WHEN relationships THEN s.rel_type_ids ELSE s.type_ids END AS ids
        FROM held h JOIN truss.lp_module_scope s ON s.writer_oid = h.role_oid
        UNION ALL
        SELECT CASE WHEN relationships THEN s.rel_type_ids ELSE s.type_ids END
        FROM held h JOIN truss.lp_module_scope s ON s.reader_oid = h.role_oid
        WHERE NOT writing) x
  CROSS JOIN LATERAL unnest(x.ids) AS ids(id);
  RETURN granted;
END;
$$;
"""

PREDICATES = """
CREATE TABLE truss.lp_module_scope (document_id text NOT NULL COLLATE "C", module text NOT NULL COLLATE "C",
  reader_role text NOT NULL COLLATE "C", writer_role text NOT NULL COLLATE "C",
  reader_oid oid NOT NULL, writer_oid oid NOT NULL, type_ids int[] NOT NULL, rel_type_ids int[] NOT NULL,
  PRIMARY KEY (document_id, module));
CREATE TABLE truss.lp_module_scope_lock (singleton_id smallint PRIMARY KEY CHECK (singleton_id = 1));
INSERT INTO truss.lp_module_scope_lock VALUES (1);
CREATE FUNCTION truss.lp_refresh_module_scope() RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
  SELECT 1 FROM truss.lp_module_scope_lock WHERE singleton_id = 1 FOR NO KEY UPDATE;
  DELETE FROM truss.lp_module_scope;
  INSERT INTO truss.lp_module_scope
  SELECT a.document_id, a.module, a.reader_role, a.writer_role, r.oid, w.oid,
    coalesce((SELECT array_agg(t.type_id ORDER BY t.type_id) FROM truss.type_def t
              WHERE t.document_id = a.document_id AND t.module = a.module), '{}'),
    coalesce((SELECT array_agg(d.rel_type_id ORDER BY d.rel_type_id) FROM truss.rel_def d
              WHERE d.document_id = a.document_id AND d.module = a.module), '{}')
  FROM truss.module_access a JOIN pg_catalog.pg_roles r ON r.rolname = a.reader_role
  JOIN pg_catalog.pg_roles w ON w.rolname = a.writer_role;
$$;
@@SCOPE@@
CREATE FUNCTION truss.lp_readable_types() RETURNS int[]
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$ SELECT truss.lp_scope(false, false) $$;
CREATE FUNCTION truss.lp_writable_types() RETURNS int[]
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$ SELECT truss.lp_scope(true, false) $$;
CREATE FUNCTION truss.lp_readable_relationships() RETURNS int[]
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$ SELECT truss.lp_scope(false, true) $$;
CREATE FUNCTION truss.lp_writable_relationships() RETURNS int[]
LANGUAGE sql STABLE SECURITY DEFINER PARALLEL SAFE
SET search_path = pg_catalog, pg_temp SET row_security = off AS $$ SELECT truss.lp_scope(true, true) $$;
REVOKE ALL ON FUNCTION truss.lp_refresh_module_scope(), truss.lp_scope(boolean, boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION truss.lp_readable_types(), truss.lp_writable_types(),
  truss.lp_readable_relationships(), truss.lp_writable_relationships() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION truss.lp_readable_types(), truss.lp_writable_types(),
  truss.lp_readable_relationships(), truss.lp_writable_relationships() TO PUBLIC;
"""


def document(modules):
    template = json.loads(EXAMPLE.read_text())
    base = template['modules'][0]
    template['id'] = 'lp'
    template['modules'] = [json.loads(json.dumps(base).replace('"notes"', f'"m{m}"')) for m in range(modules)]
    return json.dumps(template).encode()


def success(result):
    if not isinstance(result, Ok):
        raise RuntimeError(f'Truss operation failed: {result!r}')
    return result.value


@contextmanager
def transaction(connection, *, read_only=False):
    connection.execute('BEGIN READ ONLY' if read_only else 'BEGIN')
    host = adopt_psycopg_host(connection, statement_timeout_ms=60000, operation_timeout_ms=60000)
    try:
        tx = success(host.adopt_transaction(access_mode='read_only' if read_only else 'read_write'))
        yield success(create_reference_assembly(CatalogRuntimeConfiguration(), host)), tx
    except BaseException:
        host.detach()
        connection.rollback()
        raise
    else:
        host.detach()
        connection.commit()


class Store:
    def __init__(self, runtime, modules, documents):
        self.params = psycopg.conninfo.conninfo_to_dict(runtime.info.connection_uri)
        self.modules = modules
        self.documents = documents
        self.enrolled = max(1, modules // 4)

    def connect(self, user=None, **extra):
        params = dict(self.params, **({'user': user} if user else {}))
        return psycopg.connect(**params, autocommit=True, options=OPTIONS, **extra)


def setup(store, admin):
    with transaction(admin) as (assembly, tx):
        installed = success(assembly.install_in_transaction(tx))
    store.owner, store.registrar = installed.owner_role, installed.registrar_role
    for login in ('lp_person', 'lp_loader'):
        admin.execute(f'CREATE ROLE {login} LOGIN')
    admin.execute(sql.SQL('GRANT {} TO lp_loader WITH SET FALSE').format(sql.Identifier(store.registrar)))
    started = time.perf_counter()
    with store.connect('lp_loader') as loader:
        with transaction(loader) as (assembly, tx):
            prepared = assembly.prepare_catalog(store.documents)
            success(assembly.accept_in_transaction(tx, prepared, request_key='lp', origin_bytes=b'{}'))
            view = success(assembly.catalog_view_in_transaction(tx, assembly.catalog_view_request())).view
    accept_seconds = time.perf_counter() - started
    grants = []
    for m in range(store.modules):
        admin.execute(f'CREATE ROLE lp_r{m} NOLOGIN')
        admin.execute(f'CREATE ROLE lp_w{m} NOLOGIN')
        grants.append(ModuleAccessGrant('lp', f'm{m}', f'lp_r{m}', f'lp_w{m}'))
    with transaction(admin) as (assembly, tx):
        success(assembly.configure_module_access_in_transaction(tx, tuple(grants)))
    admin.execute(sql.SQL('REVOKE {} FROM lp_loader').format(sql.Identifier(store.registrar)))
    admin.execute('GRANT ' + ', '.join(f'lp_w{m}' for m in range(store.modules)) + ' TO lp_loader WITH SET FALSE')
    admin.execute('GRANT ' + ', '.join(f'lp_w{m}' for m in range(store.enrolled)) + ' TO lp_person WITH SET FALSE')
    store.pins, store.relations = {}, {}
    for definition in view.definitions:
        reference = definition.reference
        if reference.kind == 'type' and reference.authored_identity == 'Note':
            store.pins[reference.owner.module_id] = reference.definition_pin
    with store.connect('lp_loader') as loader:
        with transaction(loader) as (assembly, tx):
            for m in range(store.modules):
                store.relations[f'm{m}'] = success(assembly.get_relationship_reference_in_transaction(
                    tx, document_id='lp', module_id=f'm{m}', relationship_id='references')).definition_pin
    return accept_seconds


def create(pin, title):
    return CreateObject(type_definition_pin=pin, values=(AuthoredValue(name='title', value=TextValue(
        kind='string', text=title)),), ownership=RootlessOwnership(), alias=title)


RETRIES = {'count': 0}


def apply(connection, store, operations, request):
    for attempt in range(6):
        with transaction(connection) as (assembly, tx):
            context = success(assembly.group_context_in_transaction(tx))
            result = success(assembly.apply_in_transaction(
                tx, context.input(tuple(operations), MapValue(entries=())), context.request(f'{request}-{attempt}'),
                documents=store.documents))
        if type(result).__name__ == 'GroupSuccess':
            return result
        if getattr(result, 'reason', None) != 'observation':
            break
        RETRIES['count'] += 1
        time.sleep(0.05 * (attempt + 1))
    raise RuntimeError(f'Group failed: {result!r}')


def populate(store, per_module, chunk=50):
    started = time.perf_counter()
    serial = 0
    with store.connect('lp_loader') as loader:
        for m in range(store.modules):
            module = f'm{m}'
            for start in range(0, per_module, chunk):
                size = min(chunk, per_module - start)
                titles = [f'{module}-{start + i}' for i in range(size)]
                operations = [create(store.pins[module], t) for t in titles]
                for i in range(1, size):
                    operations.append(CreateEdge(
                        relationship_definition_pin=store.relations[module],
                        source=AliasObjectReference(alias=titles[0]), target=AliasObjectReference(alias=titles[i]),
                        values=(), order_key=NullOrderKey(), alias=f'e{i}'))
                serial += 1
                apply(loader, store, operations, f'load-{serial}')
    return time.perf_counter() - started


def todays_path(store, rounds, groups_only=False):
    out = {}
    pin = store.pins['m0']
    sizes = (('create_10', 10), ('create_100', 100)) if groups_only else (
        ('create_1', 1), ('create_10', 10), ('create_100', 100))
    with store.connect('lp_person') as person:
        for label, size in sizes:
            iterations = {1: 60, 10: 20, 100: 6}[size]
            samples = []
            for r in range(rounds):
                started = time.perf_counter()
                for i in range(iterations):
                    apply(person, store, [create(pin, f'today-{label}-{r}-{i}-{j}') for j in range(size)],
                          f'today-{label}-{r}-{i}')
                samples.append((time.perf_counter() - started) * 1000 / iterations / size)
            out[label] = summary(samples)
        if groups_only:
            return out
        targets = []
        result = apply(person, store, [create(pin, f'today-update-{i}') for i in range(rounds * 60)], 'today-upd')
        for item in result.response.semantic.results:
            targets.append([item.identity, int(item.version)])
        samples = []
        for r in range(rounds):
            started = time.perf_counter()
            for i in range(60):
                target = targets[r * 60 + i]
                operation = UpdateObject(target=StoredObjectReference(identity=target[0]),
                                         set=(AuthoredValue(name='title', value=TextValue(
                                             kind='string', text=f'u-{r}-{i}')),),
                                         unset=(), expected_version=str(target[1]))
                apply(person, store, [operation], f'today-u-{r}-{i}')
            samples.append((time.perf_counter() - started) * 1000 / 60)
        out['update_1'] = summary(samples)
    return out


def summary(samples):
    return {'median_ms': round(statistics.median(samples), 4),
            'spread_ms': round(statistics.pstdev(samples), 4) if len(samples) > 1 else None}


def capture_templates(admin):
    def one(query):
        return admin.execute(query).fetchone()[0]
    return {
        'journal': one("SELECT to_jsonb(j) FROM truss.journal j WHERE entity_kind = 'o' AND op = 'create' "
                       "ORDER BY seq DESC LIMIT 1"),
        'attempt': one('SELECT to_jsonb(a) FROM truss.runtime_object_attempt a ORDER BY a.writer_xid DESC LIMIT 1'),
        'transition': one('SELECT to_jsonb(t) FROM truss.runtime_object_transition t '
                          'ORDER BY transition_id DESC LIMIT 1'),
        'key': one('SELECT to_jsonb(k) FROM truss.object_key_bucket k ORDER BY storage_row_id DESC LIMIT 1'),
    }


def insert_columns(admin, table, omit):
    rows = admin.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'truss' AND table_name = %s "
        "AND is_generated = 'NEVER' ORDER BY ordinal_position", (table,)).fetchall()
    return [r[0] for r in rows if r[0] not in omit]


def host_statements(admin, templates, mine):
    def populate_insert(table, omit, overrides):
        columns = insert_columns(admin, table, omit)
        listed = ', '.join(columns)
        chosen = ', '.join(overrides.get(c, f'r.{c}') for c in columns)
        return f'INSERT INTO truss.{table} ({listed}) SELECT {chosen} FROM jsonb_populate_record(NULL::truss.{table}, '
    attempt = populate_insert('runtime_object_attempt', {'id'}, {
        'writer_xid': XACT, 'actor_oid': ACTOR, 'receipt_id': 'NULL'}) + "%(attempt)s::jsonb) r RETURNING id"
    obj = ("INSERT INTO truss.object (type_id, props, rev) VALUES (%(type_id)s, %(props)s::jsonb, 1) "
           "RETURNING id, ver")
    key = populate_insert('object_key_bucket', {'storage_row_id'}, {
        'type_id': '%(type_id)s', 'object_id': '%(object_id)s',
        'key_bytes': 'r.key_bytes || int8send(%(object_id)s)'}) + "%(key)s::jsonb) r"
    guard = ('INSERT INTO truss.key_bucket_guard (namespace_sha256, key_sha256) '
             'SELECT sha256(r.namespace_bytes), sha256(r.key_bytes || int8send(%(object_id)s)) '
             'FROM jsonb_populate_record(NULL::truss.object_key_bucket, %(key)s::jsonb) r')
    journal = populate_insert('journal', {'seq', 'at', 'xid'}, {
        'entity_id': '%(object_id)s', 'entity_type': '%(type_id)s', 'ver': '%(ver)s'}) + "%(journal)s::jsonb) r"
    transition = populate_insert('runtime_object_transition', {'transition_id'}, {
        'attempt_id': '%(attempt_id)s', 'writer_xid': XACT, 'object_id': '%(object_id)s',
        'type_id': '%(type_id)s'}) + "%(transition)s::jsonb) r"
    lookup = ('SELECT o.id, o.ver FROM truss.object_key_bucket k JOIN truss.object o '
              'ON o.id = k.object_id AND o.type_id = k.type_id '
              'WHERE k.namespace_sha256 = %(namespace)s AND k.key_sha256 = %(key_sha)s AND k.type_id = %(type_id)s')
    update = ("UPDATE truss.object SET props = %(props)s::jsonb, ver = ver + 1, updated_at = clock_timestamp() "
              "WHERE id = %(object_id)s AND type_id = %(type_id)s AND ver = %(ver)s RETURNING ver")
    group = (
        "WITH a AS (" + attempt.replace(' RETURNING id', ' RETURNING id') + "), "
        "o AS (INSERT INTO truss.object (type_id, props, rev) SELECT %(type_id)s, %(props)s::jsonb, 1 "
        "FROM generate_series(1, %(n)s) RETURNING id, ver, type_id), "
        "g AS (" + guard.replace('%(object_id)s', 'o.id').replace(
            "FROM jsonb_populate_record", "FROM o, jsonb_populate_record") + "), "
        "k AS (" + key.replace('%(object_id)s', 'o.id').replace('%(type_id)s', 'o.type_id').replace(
            "FROM jsonb_populate_record(NULL::truss.object_key_bucket, %(key)s::jsonb) r",
            "FROM o, jsonb_populate_record(NULL::truss.object_key_bucket, %(key)s::jsonb) r") + "), "
        "j AS (" + journal.replace('%(object_id)s', 'o.id').replace('%(type_id)s', 'o.type_id').replace(
            '%(ver)s', 'o.ver').replace("FROM jsonb_populate_record(NULL::truss.journal, %(journal)s::jsonb) r",
                                        "FROM o, jsonb_populate_record(NULL::truss.journal, %(journal)s::jsonb) r")
        + ") " + transition.replace('%(object_id)s', 'o.id').replace('%(type_id)s', 'o.type_id').replace(
            '%(attempt_id)s', '(SELECT id FROM a)').replace(
            "FROM jsonb_populate_record(NULL::truss.runtime_object_transition, %(transition)s::jsonb) r",
            "FROM o, jsonb_populate_record(NULL::truss.runtime_object_transition, %(transition)s::jsonb) r"))
    update_one = (
        "WITH k AS (" + lookup + "), a AS (" + attempt + "), "
        "u AS (UPDATE truss.object o SET props = %(props)s::jsonb, ver = o.ver + 1, updated_at = clock_timestamp() "
        "FROM k WHERE o.id = k.id AND o.type_id = %(type_id)s AND o.ver = k.ver RETURNING o.id, o.ver, o.type_id), "
        "j AS (" + journal.replace('%(object_id)s', 'u.id').replace('%(type_id)s', 'u.type_id').replace(
            '%(ver)s', 'u.ver').replace("FROM jsonb_populate_record(NULL::truss.journal, %(journal)s::jsonb) r",
                                        "FROM u, jsonb_populate_record(NULL::truss.journal, %(journal)s::jsonb) r")
        + ") " + transition.replace('%(object_id)s', 'u.id').replace('%(type_id)s', 'u.type_id').replace(
            '%(attempt_id)s', '(SELECT id FROM a)').replace(
            "FROM jsonb_populate_record(NULL::truss.runtime_object_transition, %(transition)s::jsonb) r",
            "FROM u, jsonb_populate_record(NULL::truss.runtime_object_transition, %(transition)s::jsonb) r"))
    return {'update_one': update_one, 'attempt': attempt, 'object': obj, 'guard': guard, 'key': key, 'journal': journal, 'transition': transition,
            'lookup': lookup, 'update': update, 'group': group}


def sample_targets(admin, store, count=400):
    rows = admin.execute(
        'SELECT k.type_id, k.namespace_sha256, k.key_sha256, o.id, o.ver, o.props FROM truss.object_key_bucket k '
        'JOIN truss.object o ON o.id = k.object_id AND o.type_id = k.type_id JOIN truss.type_def t '
        'ON t.type_id = k.type_id WHERE t.module = ANY(%s) ORDER BY o.id LIMIT %s',
        ([f'm{m}' for m in range(store.enrolled)], count)).fetchall()
    hubs = admin.execute(
        'SELECT source_id FROM truss.edge e JOIN truss.rel_def r ON r.rel_type_id = e.rel_type_id '
        'WHERE r.module = ANY(%s) GROUP BY source_id LIMIT %s',
        ([f'm{m}' for m in range(store.enrolled)], count)).fetchall()
    return rows, [h[0] for h in hubs]


READS = {
    'read_point': ('SELECT props FROM truss.object WHERE id = %(object_id)s AND type_id = %(type_id)s', None),
    'read_key': (None, 'lookup'),
    'read_type_page': ('SELECT id FROM truss.object WHERE type_id = %(type_id)s AND id > %(object_id)s '
                       'ORDER BY id LIMIT 100', None),
    'read_property_filter': ('SELECT id FROM truss.object WHERE type_id = %(type_id)s AND props @> %(props)s::jsonb',
                             None),
    'read_neighbourhood': ('SELECT id, target_id FROM truss.edge WHERE source_id = %(hub)s LIMIT 1000', None),
    'read_history': ("SELECT seq FROM truss.journal WHERE entity_kind = 'o' AND entity_id = %(object_id)s", None),
}


def run_operation(person, name, statements, templates, targets, hubs, iterations, prepare):
    def params(i):
        t = targets[i % len(targets)]
        return {'type_id': t[0], 'namespace': t[1], 'key_sha': t[2], 'object_id': t[3], 'ver': t[4],
                'props': json.dumps(t[5]), 'hub': hubs[i % len(hubs)],
                'attempt': json.dumps(templates['attempt']), 'key': json.dumps(templates['key']),
                'journal': json.dumps(templates['journal']), 'transition': json.dumps(templates['transition'])}
    documents = 1
    started = time.perf_counter()
    for i in range(iterations):
        p = params(i)
        if name in READS:
            text, named = READS[name]
            person.execute(statements[named] if named else text, p, prepare=prepare).fetchall()
            continue
        person.execute('BEGIN')
        if name == 'create_1':
            p['attempt_id'] = person.execute(statements['attempt'], p, prepare=prepare).fetchone()[0]
            p['object_id'], p['ver'] = person.execute(statements['object'], p, prepare=prepare).fetchone()
            person.execute(statements['guard'], p, prepare=prepare)
            person.execute(statements['key'], p, prepare=prepare)
            person.execute(statements['journal'], p, prepare=prepare)
            person.execute(statements['transition'], p, prepare=prepare)
        elif name == 'update_1':
            row = person.execute(statements['lookup'], p, prepare=prepare).fetchone()
            p['object_id'], p['ver'] = row
            p['attempt_id'] = person.execute(statements['attempt'], p, prepare=prepare).fetchone()[0]
            p['ver'] = person.execute(statements['update'], p, prepare=prepare).fetchone()[0]
            person.execute(statements['journal'], p, prepare=prepare)
            person.execute(statements['transition'], p, prepare=prepare)
        elif name == 'update_1_statement':
            if person.execute(statements['update_one'], p, prepare=prepare).rowcount != 1:
                raise RuntimeError('one-statement update wrote no transition')
        elif name == 'create_1_statement':
            p['n'] = 1
            person.execute(statements['group'], p, prepare=prepare)
        else:
            documents = int(name.split('_')[1])
            p['n'] = documents
            person.execute(statements['group'], p, prepare=prepare)
        person.execute('ROLLBACK')
    return (time.perf_counter() - started) * 1000 / iterations / documents


ITERATIONS = {'read_point': 400, 'read_key': 400, 'read_type_page': 200, 'read_property_filter': 200,
              'read_neighbourhood': 400, 'read_history': 400, 'create_1': 150, 'update_1': 150,
              'create_1_statement': 150, 'update_1_statement': 150,
              'create_10': 60, 'create_100': 12}
GROUPS = ('create_10', 'create_100')
BUDGET_MS = 0.08


EXPRESSION_FUNCTIONS = """
SELECT DISTINCT p.oid::regprocedure::text
FROM pg_catalog.pg_depend d
JOIN pg_catalog.pg_proc p ON d.refclassid = 'pg_catalog.pg_proc'::regclass AND p.oid = d.refobjid
LEFT JOIN pg_catalog.pg_index i ON d.classid = 'pg_catalog.pg_class'::regclass AND i.indexrelid = d.objid
LEFT JOIN pg_catalog.pg_attrdef a ON d.classid = 'pg_catalog.pg_attrdef'::regclass AND a.oid = d.objid
LEFT JOIN pg_catalog.pg_constraint c ON d.classid = 'pg_catalog.pg_constraint'::regclass AND c.oid = d.objid
LEFT JOIN pg_catalog.pg_class t ON t.oid = coalesce(i.indrelid, a.adrelid, c.conrelid)
LEFT JOIN pg_catalog.pg_class g ON d.classid = 'pg_catalog.pg_class'::regclass AND g.oid = d.objid
  AND g.relkind = 'r'
WHERE p.pronamespace = 'truss'::regnamespace
  AND coalesce(t.relname, g.relname) IN ('object', 'edge', 'object_key_bucket', 'journal',
    'runtime_object_transition', 'runtime_edge_transition', 'runtime_object_attempt')
ORDER BY 1
"""


def expression_functions(admin, owner):
    names = [r[0] for r in admin.execute(EXPRESSION_FUNCTIONS)]
    if names:
        admin.execute(f'SET ROLE {owner}')
        admin.execute('GRANT EXECUTE ON FUNCTION ' + ', '.join(names) + ' TO lp_data_writer')
        admin.execute('RESET ROLE')
    return names


def set_rls(admin, enabled):
    verb = 'ENABLE' if enabled else 'DISABLE'
    for table in POLICED:
        admin.execute(f'ALTER TABLE truss.{table} {verb} ROW LEVEL SECURITY')


def measure(store, admin, statements, templates, targets, hubs, rounds):
    results = {}
    for prepare in (False, True):
        mode = 'prepared' if prepare else 'unprepared'
        samples = {name: {'on': [], 'off': []} for name in ITERATIONS}
        loads = []
        with store.connect('lp_person', prepare_threshold=None) as person:
            for r in range(rounds):
                loads.append(round(os.getloadavg()[0], 1))
                order = (True, False) if r % 2 == 0 else (False, True)
                for enabled in order:
                    set_rls(admin, enabled)
                    for name, iterations in ITERATIONS.items():
                        run_operation(person, name, statements, templates, targets, hubs, 3, prepare)
                        samples[name]['on' if enabled else 'off'].append(run_operation(
                            person, name, statements, templates, targets, hubs, iterations, prepare))
        results[mode] = {name: compare(pair) for name, pair in samples.items()}
        results[mode]['load_average_1m_per_round'] = loads
    set_rls(admin, True)
    return results


def judge(overhead):
    if overhead['overhead_ms'] + overhead['spread_ms'] < BUDGET_MS:
        return 'meets'
    if overhead['overhead_ms'] - overhead['spread_ms'] >= BUDGET_MS:
        return 'misses'
    return 'undetermined'


def group_verdicts(host, today):
    out = {}
    for mode in ('unprepared', 'prepared'):
        for name in GROUPS:
            o = host[mode][name]
            out[f'{name}_{mode}'] = {
                'overhead_ms_per_document': o['overhead_ms'], 'spread_ms': o['spread_ms'],
                'todays_path_ms_per_document': today[name]['median_ms'],
                'overhead_share_of_todays_path': round(o['overhead_ms'] / today[name]['median_ms'], 4),
                'budget_ms_per_document': BUDGET_MS, 'verdict': judge(o)}
    return out


def compare(pair):
    differences = [a - b for a, b in zip(pair['on'], pair['off'])]
    overhead = statistics.median(differences)
    spread = statistics.pstdev(differences)
    return {'rls_on_ms': round(statistics.median(pair['on']), 4),
            'rls_off_ms': round(statistics.median(pair['off']), 4),
            'overhead_ms': round(overhead, 4), 'spread_ms': round(spread, 4),
            'resolved': spread < abs(overhead),
            'samples_on_ms': [round(v, 4) for v in pair['on']],
            'samples_off_ms': [round(v, 4) for v in pair['off']]}


def first_statement(store, admin, statements, templates, targets, connections):
    out = {}
    t = targets[0]
    p = {'type_id': t[0], 'object_id': t[3]}
    samples = {'on': [], 'off': []}
    for i in range(connections):
        order = (True, False) if i % 2 == 0 else (False, True)
        for enabled in order:
            set_rls(admin, enabled)
            with store.connect('lp_person', prepare_threshold=None) as person:
                started = time.perf_counter()
                person.execute(READS['read_point'][0], p).fetchall()
                samples['on' if enabled else 'off'].append((time.perf_counter() - started) * 1000)
    set_rls(admin, True)
    out['read_point'] = compare(samples)
    return out


def denials(store, admin):
    out = {}
    other = admin.execute("SELECT min(type_id) FROM truss.type_def WHERE module = %s",
                          (f'm{store.modules - 1}',)).fetchone()[0]
    mine = admin.execute("SELECT min(type_id) FROM truss.type_def WHERE module = 'm0'").fetchone()[0]
    with store.connect('lp_person') as person:
        out['visible_foreign_objects'] = person.execute(
            'SELECT count(*) FROM truss.object WHERE type_id = %s', (other,)).fetchone()[0]
        out['visible_own_objects'] = person.execute(
            'SELECT count(*) FROM truss.object WHERE type_id = %s', (mine,)).fetchone()[0]
        for name, text, params in (
            ('insert_foreign_object', 'INSERT INTO truss.object (type_id, rev) VALUES (%s, 1)', (other,)),
            ('retype_object', 'UPDATE truss.object SET type_id = %s WHERE type_id = %s', (other, mine)),
            ('update_journal', "UPDATE truss.journal SET op = 'x'", None),
            ('delete_journal', 'DELETE FROM truss.journal', None),
            ('select_module_access', 'SELECT * FROM truss.module_access', None),
            ('select_journal_partition', 'SELECT count(*) FROM truss.journal_runtime_horizon', None),
            ('insert_feed_reservation', 'INSERT INTO truss.runtime_feed_reservation DEFAULT VALUES', None),
            ('select_graph_bulk_load', 'SELECT * FROM truss.graph_bulk_load', None),
        ):
            try:
                person.execute('BEGIN')
                cursor = person.execute(text, params)
                out[name] = f'allowed ({cursor.rowcount} rows)'
            except psycopg.Error as error:
                out[name] = error.sqlstate
            finally:
                person.execute('ROLLBACK')
        try:
            with transaction(person) as (assembly, tx):
                result = assembly.group_context_in_transaction(tx)
            out['todays_person_api_after_lp_grants'] = type(result.value).__name__ if isinstance(
                result, Ok) else repr(result)[:120]
        except Exception as error:
            out['todays_person_api_after_lp_grants'] = f'{type(error).__name__}: {str(error)[:120]}'
    return out


def plans(store, admin, targets):
    t = targets[0]
    p = {'type_id': t[0], 'object_id': t[3], 'props': json.dumps(t[5])}
    out = {}
    for enabled in (True, False):
        set_rls(admin, enabled)
        with store.connect('lp_person') as person:
            for name in ('read_point', 'read_property_filter'):
                out[f"{name}_rls_{'on' if enabled else 'off'}"] = [
                    r[0] for r in person.execute('EXPLAIN ' + READS[name][0], p)]
    set_rls(admin, True)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--modules', type=int, default=100)
    parser.add_argument('--objects-per-module', type=int, default=200)
    parser.add_argument('--rounds', type=int, default=10)
    parser.add_argument('--connections', type=int, default=20)
    parser.add_argument('--predicate', choices=('membership', 'loop', 'per-row'), default='membership',
                        help='membership walks the session\'s roles; loop tests every module (rejected); '
                             'per-row checks each written row against an owner-only type table')
    parser.add_argument('--scale', type=float, default=1.0, help='multiply the iteration counts')
    parser.add_argument('--groups', action='store_true',
                        help='time only grouped writes of 10 and 100 documents and judge them against D18')
    parser.add_argument('--json', type=Path)
    args = parser.parse_args()
    if args.groups:
        for name in list(ITERATIONS):
            if name not in GROUPS:
                del ITERATIONS[name]
    for name in ITERATIONS:
        ITERATIONS[name] = max(2, int(ITERATIONS[name] * args.scale))
    result = {'predicate': args.predicate, 'modules': args.modules, 'objects_per_module': args.objects_per_module, 'rounds': args.rounds,
              'scale': args.scale, 'groups': args.groups,
              'unit': 'ms per document for writes, ms per statement for reads'}
    result['load_average_start'] = [round(x, 1) for x in os.getloadavg()]
    with tempfile.TemporaryDirectory(prefix='truss-lp-') as directory:
        with LocalPostgres(Path(directory) / 'postgres') as runtime:
            store = Store(runtime, args.modules, (CatalogDocument('lp', 'r1', document(args.modules)),))
            with store.connect() as admin:
                result['server'] = {name: admin.execute(f'SHOW {name}').fetchone()[0] for name in (
                    'server_version', 'fsync', 'synchronous_commit', 'shared_buffers', 'jit')}
                result['enrolled_modules'] = store.enrolled
                result['catalog_accept_seconds'] = round(setup(store, admin), 1)
                result['populate_seconds'] = round(populate(store, args.objects_per_module), 1)
                result['populate_retries_on_55P03'] = RETRIES['count']
                RETRIES['count'] = 0
                result['todays_path'] = todays_path(store, args.rounds, args.groups)
                result['todays_path']['retries_on_55P03'] = RETRIES['count']
                templates = capture_templates(admin)
                statements = host_statements(admin, templates, None)
                lp, policy_count = lp_sql(store.owner, 'lp_data_reader', 'lp_data_writer', args.predicate)
                admin.execute('CREATE ROLE lp_data_reader NOLOGIN')
                admin.execute('CREATE ROLE lp_data_writer NOLOGIN IN ROLE lp_data_reader')
                for m in range(store.modules):
                    admin.execute(f'GRANT lp_data_reader TO lp_r{m}')
                    admin.execute(f'GRANT lp_data_writer TO lp_w{m}')
                for statement in lp:
                    admin.execute(statement)
                result['expression_functions'] = expression_functions(admin, store.owner)
                result['policies'] = policy_count
                admin.execute('SET statement_timeout = 0')
                admin.execute('ANALYZE')
                admin.execute('RESET statement_timeout')
                targets, hubs = sample_targets(admin, store)
                result['rows'] = {t: admin.execute(f'SELECT count(*) FROM truss.{t}').fetchone()[0]
                                  for t in ('object', 'edge', 'journal', 'object_key_bucket')}
                result['load_average_measure'] = [round(x, 1) for x in os.getloadavg()]
                result['host_statements'] = measure(store, admin, statements, templates, targets, hubs, args.rounds)
                if args.groups:
                    result['d18'] = group_verdicts(result['host_statements'], result['todays_path'])
                else:
                    result['first_statement_per_connection'] = first_statement(
                        store, admin, statements, templates, targets, args.connections)
                    result['plans'] = plans(store, admin, targets)
                result['denials'] = denials(store, admin)
    result['load_average_end'] = [round(x, 1) for x in os.getloadavg()]
    text = json.dumps(result, indent=2, sort_keys=True, default=str)
    if args.json:
        args.json.write_text(text + '\n')
    print(text)


if __name__ == '__main__':
    main()
