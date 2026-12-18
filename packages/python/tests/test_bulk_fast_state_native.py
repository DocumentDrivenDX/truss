# SPDX-License-Identifier: MIT OR Apache-2.0
"""ADR-014 Part A2 / graph-bulk-load.md fast mode, F1: the fixed truss.graph_bulk_load
state home is installed private to the installing owner and stays inert (no row) until
a fast load begins. No fast writer is reachable from this branch; older stores lack
the relation, so future fast entrypoints fail closed until they are upgraded."""
import json
from hashlib import sha256
from importlib.resources import files

import psycopg
import pytest
from psycopg import sql

from truss import CatalogRuntimeConfiguration, LocalPostgres, Ok, adopt_psycopg_host, create_reference_assembly
from truss._installation_spec import installation_spec

EXPECTED_COLUMNS = {
    'singleton_id': 'smallint',
    'state': 'text',
    'generation': 'bigint',
    'owner_pid': 'integer',
    'owner_backend_start': 'timestamp with time zone',
    'publishing_xid': 'xid8',
    'started_at': 'timestamp with time zone',
    'finished_at': 'timestamp with time zone',
    'trigger_surface': 'jsonb',
    'constraint_surface': 'jsonb',
    'index_surface': 'jsonb',
}
EXPECTED_CHECK_NAMES = {
    'graph_bulk_load_state_allowed',
    'graph_bulk_load_generation_fence',
    'graph_bulk_load_owner_pid_positive',
    'graph_bulk_load_trigger_surface_array',
    'graph_bulk_load_constraint_surface_array',
    'graph_bulk_load_index_surface_array',
}


@pytest.fixture(scope='module')
def postgres(tmp_path_factory):
    with LocalPostgres(tmp_path_factory.mktemp('fast-state-pg') / 'data') as server:
        yield server.info.connection_uri


@pytest.fixture
def database(postgres):
    from uuid import uuid4

    name = 'fast_state_' + uuid4().hex[:16]
    with psycopg.connect(postgres, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(postgres, dbname=name, autocommit=True, options='-c statement_timeout=10000') as connection:
                yield connection
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def install(connection):
    with connection.transaction():
        host = adopt_psycopg_host(connection, statement_timeout_ms=10000, operation_timeout_ms=30000)
        try:
            tx = host.adopt_transaction()
            assert isinstance(tx, Ok), tx
            assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
            result = assembly.install_in_transaction(tx.value)
            assert isinstance(result, Ok), (result, assembly._host._custody.last_attempt.error)
            return result.value
        finally:
            host.detach()


def manifest_digest():
    raw = files('truss').joinpath('_catalog_runtime/manifest.json').read_bytes()
    return sha256(raw).hexdigest(), json.loads(raw)


def test_fast_state_inventory(database):
    """The state home is part of the fixed layout and the installation inventory of the active release."""
    installed = install(database)
    relation = database.execute("""SELECT c.relkind, c.relpersistence FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone()
    assert relation == ('r', 'p')
    owner_oid = database.execute('SELECT oid FROM pg_catalog.pg_roles WHERE rolname=%s', (installed.owner_role,)).fetchone()[0]
    relation_owner = database.execute("""SELECT c.relowner FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone()[0]
    assert relation_owner == owner_oid
    columns = dict(database.execute("""SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load' AND a.attnum>0 AND NOT a.attisdropped""").fetchall())
    assert columns == EXPECTED_COLUMNS
    checks = {name: definition for name, definition in database.execute("""SELECT con.conname, pg_catalog.pg_get_constraintdef(con.oid)
        FROM pg_catalog.pg_constraint con JOIN pg_catalog.pg_class c ON c.oid=con.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load' AND con.contype='c'""").fetchall()}
    assert set(checks) >= EXPECTED_CHECK_NAMES
    assert "'loading'" in checks['graph_bulk_load_state_allowed'] and "'failed'" in checks['graph_bulk_load_state_allowed']
    assert any('singleton_id = 1' in definition for definition in checks.values())
    # The release digest mechanism carries the new layout into the installation inventory.
    digest, manifest = manifest_digest()
    raw_layout = files('truss').joinpath('_catalog_runtime/layout.sql').read_bytes()
    assert sha256(raw_layout).hexdigest() == manifest['files']['layout.sql']
    recorded = database.execute('SELECT release_sha256 FROM truss.catalog_runtime_installation WHERE singleton').fetchone()[0]
    assert recorded == digest
    # The installation inventory query observes the relation like every other truss relation.
    relations = database.execute(installation_spec(manifest)['relations']).fetchall()
    observed = [row for row in relations if row[0] == 'graph_bulk_load']
    assert len(observed) == 1 and observed[0][1] == 'r' and observed[0][2] == 'p'
    # No fast writer is reachable from this branch: the begin/end/abort routines do not exist yet.
    routines = database.execute("""SELECT p.proname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='truss' AND p.proname LIKE 'runtime_graph_bulk%%'""").fetchall()
    assert routines == []


def test_fast_state_private(database):
    """The state home is private to the installing owner: PUBLIC and ordinary roles have no rights."""
    installed = install(database)
    probe = 'bulk_f1_probe'
    database.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(probe)))
    try:
        for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'):
            denied = database.execute(
                "SELECT pg_catalog.has_table_privilege(%s, 'truss.graph_bulk_load', %s)", (probe, privilege)).fetchone()[0]
            assert denied is False, privilege
        public_select = database.execute(
            "SELECT pg_catalog.has_table_privilege('public', 'truss.graph_bulk_load', 'SELECT')").fetchone()[0]
        assert public_select is False
        with database.transaction():
            database.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(probe)))
            for statement in (
                'SELECT count(*) FROM ONLY truss.graph_bulk_load',
                "INSERT INTO truss.graph_bulk_load(singleton_id,state,generation,owner_pid,owner_backend_start,trigger_surface,constraint_surface,index_surface) VALUES (1,'loading',1,1,now(),'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)",
                "UPDATE truss.graph_bulk_load SET state='loaded'",
                'DELETE FROM truss.graph_bulk_load',
                'TRUNCATE truss.graph_bulk_load',
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), database.transaction():
                    database.execute(statement)
        with database.transaction():
            database.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(installed.owner_role)))
            assert database.execute('SELECT count(*) FROM ONLY truss.graph_bulk_load').fetchone() == (0,)
    finally:
        database.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(probe)))


def test_fast_state_inert(database):
    """Documented inert initial state: no row exists until a fast load begins, and ordinary
    catalog activity never creates one. Reader gating belongs to the later fast-mode slices."""
    install(database)
    assert database.execute('SELECT count(*) FROM ONLY truss.graph_bulk_load').fetchone() == (0,)
    triggers = database.execute("""SELECT count(*) FROM pg_catalog.pg_trigger
        WHERE tgrelid='truss.graph_bulk_load'::pg_catalog.regclass AND NOT tgisinternal""").fetchone()[0]
    assert triggers == 0
    with database.transaction():
        database.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(installed_owner(database))))
        database.execute("UPDATE truss.setting SET value=to_jsonb('engine'::text) WHERE key='journal_mode'")
    assert database.execute("SELECT value::text FROM truss.setting WHERE key='journal_mode'").fetchone() == ('"engine"',)
    assert database.execute('SELECT count(*) FROM ONLY truss.graph_bulk_load').fetchone() == (0,)


def installed_owner(database):
    row = database.execute("""SELECT r.rolname FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_catalog.pg_roles r ON r.oid=c.relowner
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone()
    assert row is not None
    return row[0]
