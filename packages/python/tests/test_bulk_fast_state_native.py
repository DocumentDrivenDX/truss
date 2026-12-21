# SPDX-License-Identifier: MIT OR Apache-2.0
"""ADR-014 Part A2 / graph-bulk-load.md fast mode, F1: the fixed truss.graph_bulk_load
state home is installed private to the installing owner and stays inert (no row) until
a fast load begins. No fast writer is reachable from this branch; older stores lack
the relation, and there is no upgrade path between Truss releases before 1.0, so the
latest tool refuses such stores unchanged.

F1m qualification: the packaged migration cohort pins this layout as its single
qualified target. There is no upgrade path between Truss releases before 1.0 (PRD
owner decision 2026-12-12, ADR-008, FEAT-007 CNF-08), so the cohort ships no additive
migration edge for the state home: `sources` and `edges` stay empty and
`historicalMigrationsSupported` stays false. Stores installed from an earlier release
keep neither the relation nor a forward route; the latest tool refuses them unchanged,
and their data moves only through the documented re-provisioning path (fresh
database, fresh installation of the current release, reload from source). Fast mode
is never enabled by these tests."""
import json
import shutil
from hashlib import sha256
from importlib.resources import files
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from truss import CatalogRuntimeConfiguration, LocalPostgres, Ok, adopt_psycopg_host, create_reference_assembly
from truss._installation_spec import installation_spec
from truss._migration_recipe import load_recipe, plan_route
from truss._migration_verify import structure
from truss.migrations import RuntimeMigrations
from truss.recovery_registry import HostRecoveryRegistry

# Known-answer pins computed outside the code under test (git history and packaged
# files at F1m/F2 regeneration time, never recomputed through truss):
#   * the pre-F1 packaged target pinned by _migrations/manifest.json before regeneration;
#   * the regenerated qualified target pinned by _migrations/manifest.json (re-pinned
#     when the F3 fast-load reader gate regrew the runtime cohort) and the layout.sql
#     digest it pins;
#   * a stand-in endpoint body used where the retired pre-F1 endpoint artifact was.
PRIOR_TARGET = '61ef89a2372aa44f690b9db1bab20ced3548adff81a9d6786400f19317bbd353'
PRIOR_RELEASE = 'truss-catalog-runtime/0.76-candidate'
QUALIFIED_TARGET = '7f7568c50c617ded7f9f6d8d7ed9061a18306cbdfce7ffc3dfbaa5b0c2743e9e'
QUALIFIED_LAYOUT_SHA256 = '0534ee7135f4175050b46da09eabfd49910110cbedba759113e3e5255705c128'
STAND_IN_BODY = b'{"standIn":"pre-F1 endpoint evidence replaced by F1m qualification test"}'
STAND_IN_SHA256 = '3eb40e866f7a37195a4cca227b6184102356c31a2de527d7397e3c442820c55d'
PRIOR_BASELINE = {'historicalMigrationsSupported': False, 'historicalReceiptRecoverySupported': False,
                  'identity': 'truss-fresh-install-baseline/2026-11-02',
                  'ownerDecision': 'Drop all the old junk. We need a baseline as of now.',
                  'packageVersion': '0.0.53', 'retiredLineageThrough': '0.0.52'}


def inventory_snapshot(connection):
    with connection.cursor() as cursor:
        cursor.execute('SET search_path=pg_catalog,pg_temp')
        return structure(cursor)


def receipt_count(connection):
    return connection.execute('SELECT count(*) FROM truss.runtime_migration_receipt').fetchone()[0]


def fast_routines(connection):
    return connection.execute("""SELECT p.proname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='truss' AND p.proname LIKE 'runtime_graph_bulk%%'""").fetchall()


# F2 adds exactly these three owner-only controls under the family; nothing else
# may become reachable there without a spec change.
FAST_CONTROLS = ['runtime_graph_bulk_abort', 'runtime_graph_bulk_begin', 'runtime_graph_bulk_end']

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
    # Each CHECK admits only its documented values, proven by inserting and seeing
    # rejection rather than by matching constraint-definition text.
    insert = ('INSERT INTO truss.graph_bulk_load(singleton_id,state,generation,owner_pid,'
              'owner_backend_start,trigger_surface,constraint_surface,index_surface) '
              'VALUES (%s,%s,%s,%s,now(),%s,%s,%s)')

    def row(singleton_id=1, state='loading', generation=7, owner_pid=4242,
            surfaces=('[]', '[]', '[]')):
        return (singleton_id, state, generation, owner_pid, *surfaces)

    rejected = [
        (row(state='pending'), 'graph_bulk_load_state_allowed'),
        (row(generation=-1), 'graph_bulk_load_generation_fence'),
        (row(owner_pid=0), 'graph_bulk_load_owner_pid_positive'),
        (row(surfaces=('{"not": "an array"}', '[]', '[]')), 'graph_bulk_load_trigger_surface_array'),
        (row(surfaces=('[]', '"not an array"', '[]')), 'graph_bulk_load_constraint_surface_array'),
        (row(surfaces=('[]', '[]', '3')), 'graph_bulk_load_index_surface_array'),
        # The inline singleton column CHECK carries no name of its own; rejection alone proves it.
        (row(singleton_id=2), None),
    ]
    for params, constraint in rejected:
        with pytest.raises(psycopg.errors.CheckViolation) as err:
            database.execute(insert, params)
        if constraint is not None:
            assert err.value.diag.constraint_name == constraint, params
    # A valid row succeeds: state loaded is an admitted value.
    database.execute(insert, row(state='loaded'))
    assert database.execute(
        'SELECT state FROM truss.graph_bulk_load WHERE singleton_id=1').fetchone() == ('loaded',)
    database.execute('DELETE FROM truss.graph_bulk_load')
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
    # Fast mode arrives as exactly the three owner-only F2 controls; nothing else is
    # reachable under the family, and an ordinary session holds no rights to enable one.
    routines = database.execute("""SELECT p.proname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='truss' AND p.proname LIKE 'runtime_graph_bulk%%'""").fetchall()
    assert sorted(name for (name,) in routines) == FAST_CONTROLS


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


def test_fast_state_upgrade_preserves_data(postgres, tmp_path):
    """The sanctioned move to the state home is a fresh qualified installation (no upgrade
    path exists before 1.0), and qualifying the current release over a populated, granted
    store rewrites nothing: every seeded object, edge, journal event and role grant
    survives, the state home stays inert and private, and no migration receipt is manufactured."""
    from runtime_migration_fixture import seed
    from test_catalog_relational_support import relational_document

    name = 'fast_upgrade_' + uuid4().hex[:16]
    with psycopg.connect(postgres, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            params = psycopg.conninfo.conninfo_to_dict(postgres)
            params['dbname'] = name
            uri = psycopg.conninfo.make_conninfo(**params)
            model = relational_document()
            model['id'] = 'adoc'
            model_path = tmp_path / 'model.json'
            model_path.write_text(json.dumps(model))
            seeded = tmp_path / 'seed.json'
            seed(uri, str(model_path), str(seeded))
            expectation = json.loads(seeded.read_text())
            with psycopg.connect(uri, autocommit=True, options='-c statement_timeout=10000') as connection:
                # The fresh installation records the regenerated qualified target.
                recorded = connection.execute(
                    'SELECT release_sha256 FROM truss.catalog_runtime_installation WHERE singleton').fetchone()[0]
                assert recorded == QUALIFIED_TARGET
                assert sha256(files('truss').joinpath('_catalog_runtime/layout.sql').read_bytes()).hexdigest() \
                    == QUALIFIED_LAYOUT_SHA256
                # The state home exists, is owned by the installing owner, and is inert.
                relation = connection.execute("""SELECT c.relkind, c.relpersistence FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone()
                assert relation == ('r', 'p')
                assert connection.execute('SELECT count(*) FROM ONLY truss.graph_bulk_load').fetchone() == (0,)
                owner_oid = connection.execute('SELECT oid FROM pg_catalog.pg_roles WHERE rolname=%s',
                                               (expectation['owner'],)).fetchone()[0]
                relation_owner = connection.execute("""SELECT c.relowner FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone()[0]
                assert relation_owner == owner_oid
                # Every seeded role kind keeps its membership; the state home stays private
                # to the owner even against those application roles and PUBLIC.
                members = sorted(row[0] for row in connection.execute("""SELECT r.rolname FROM pg_catalog.pg_auth_members m
                    JOIN pg_catalog.pg_roles r ON r.oid=m.roleid
                    WHERE m.member=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='migration_person')""").fetchall())
                assert members == ['migration_audit', 'migration_feed', 'migration_writer']
                for principal in ('migration_person', 'migration_writer', 'public'):
                    for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'):
                        assert connection.execute(
                            'SELECT pg_catalog.has_table_privilege(%s, %s, %s)',
                            (principal, 'truss.graph_bulk_load', privilege)).fetchone()[0] is False
                # All seeded data survives: two objects, one typed edge, one import source
                # and committed journal events.
                assert connection.execute('SELECT count(*) FROM ONLY truss.object').fetchone() == (2,)
                assert connection.execute('SELECT count(*) FROM ONLY truss.edge').fetchone() == (1,)
                assert connection.execute(
                    "SELECT count(*) FROM ONLY truss.record_source WHERE load_id='migration-load'").fetchone() == (1,)
                assert connection.execute('SELECT count(*) > 0 FROM truss.journal').fetchone() == (True,)
                # The acknowledged feed consumer position really survives: the registered
                # consumer keeps its advanced cursor from the committed acknowledge.
                assert connection.execute("""SELECT consumer_id FROM truss.runtime_feed_consumer
                    WHERE consumer_id='migration-feed' AND last_target IS NOT NULL
                    AND last_payload_sha256 IS NOT NULL""").fetchall() == [('migration-feed',)]
                # Qualifying the release is observation only: state is current, no migration
                # is prepared, no receipt is manufactured, and the observed inventory is unchanged.
                tool = RuntimeMigrations(lambda: psycopg.connect(uri, autocommit=True),
                                         HostRecoveryRegistry(tmp_path / 'upgrade.sqlite'))
                before = inventory_snapshot(connection)
                state = tool.status()
                assert state['state'] == 'current' and state['manifestSha256'] == QUALIFIED_TARGET
                with pytest.raises(ValueError, match='Already at latest'):
                    tool.prepare()
                assert receipt_count(connection) == 0
                assert inventory_snapshot(connection) == before
                assert sorted(row[0] for row in fast_routines(connection)) == FAST_CONTROLS
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def test_fast_state_old_release_refused(database, tmp_path):
    """A store qualified before F1 can neither ride the prior manifest nor an additive
    migration into the state home: the prior packaged pin is refused by load_recipe before
    any connection, the cohort declares no forward route from the prior generation, and
    the latest tool refuses a store lacking the relation unchanged instead of repairing it.
    Fast mode stays disabled throughout."""
    install(database)
    # The packaged cohort carries exactly the regenerated target endpoint JSON.
    names = {entry.name for entry in files('truss').joinpath('_migrations').iterdir()}
    assert names == {'manifest.json', QUALIFIED_TARGET + '.json'}
    recorded = database.execute(
        'SELECT release_sha256 FROM truss.catalog_runtime_installation WHERE singleton').fetchone()[0]
    assert recorded == QUALIFIED_TARGET

    # The prior manifest cannot qualify a fast load: rebuilt in its historical shape with
    # a stand-in endpoint whose digest is a known-answer literal, it pins the pre-F1 target
    # and load_recipe refuses the changed cohort before opening any connection.
    root = tmp_path / 'prior-package'
    shutil.copytree(files('truss').joinpath('_catalog_runtime'), root / '_catalog_runtime')
    migrations = root / '_migrations'
    migrations.mkdir()
    (migrations / (PRIOR_TARGET + '.json')).write_bytes(STAND_IN_BODY)
    prior_manifest = {'baseline': PRIOR_BASELINE, 'edges': [],
                      'files': {PRIOR_TARGET + '.json': STAND_IN_SHA256},
                      'interfaceVersion': 'truss-runtime-migration/0.1', 'sourceWheels': {},
                      'sources': [], 'target': PRIOR_TARGET, 'targetRelease': PRIOR_RELEASE}
    (migrations / 'manifest.json').write_bytes(
        json.dumps(prior_manifest, sort_keys=True, separators=(',', ':')).encode())
    with patch('truss._migration_recipe.files', return_value=root):
        with pytest.raises(ValueError, match='Migration target cohort changed'):
            load_recipe()

    # No declared forward route exists from the prior generation, so no additive migration
    # can ride this cohort; the empty sources/edges are the owner decision, not an omission.
    manifest, _artifacts, _digest = load_recipe()
    assert manifest['sources'] == [] and manifest['edges'] == []
    with pytest.raises(ValueError, match='No declared forward path'):
        plan_route(manifest, PRIOR_TARGET)

    # A store from before the state home lacks the relation. The latest tool refuses it
    # unchanged: verification drifts before any routine runs, no receipt is manufactured,
    # and nothing is repaired back into place.
    database.execute('DROP TABLE truss.graph_bulk_load')
    assert database.execute("""SELECT count(*) FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='truss' AND c.relname='graph_bulk_load'""").fetchone() == (0,)
    # The migration tool owns and closes its own connections; hand it a factory over the
    # same database rather than the fixture connection itself.
    params = psycopg.conninfo.conninfo_to_dict(database.info.dsn)
    tool = RuntimeMigrations(lambda: psycopg.connect(**params, autocommit=True),
                             HostRecoveryRegistry(tmp_path / 'refused.sqlite'))
    before = inventory_snapshot(database)
    with pytest.raises(ValueError, match='drifted or source unsupported'):
        tool.status()
    assert receipt_count(database) == 0
    assert inventory_snapshot(database) == before
    # The F2 controls exist but fail closed here: they are owned by the installing role,
    # PUBLIC holds no EXECUTE right, so no ordinary session can enable fast mode on a
    # refused store.
    assert sorted(row[0] for row in fast_routines(database)) == FAST_CONTROLS
    for name in FAST_CONTROLS:
        assert database.execute('SELECT pg_catalog.has_function_privilege(%s, %s, %s)',
                                ('public', 'truss.' + name + '(bigint)', 'EXECUTE')).fetchone()[0] is False
