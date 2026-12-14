# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native tests for the copy-store installation and its database boundaries."""
import json
from contextlib import contextmanager

import psycopg
import pytest
from psycopg import sql

from truss import (
    CatalogRuntimeConfiguration, LocalPostgres, Ok, adopt_psycopg_host,
    create_reference_assembly,
)


@contextmanager
def adopted(connection):
    with connection.transaction():
        host = adopt_psycopg_host(connection, statement_timeout_ms=10000, operation_timeout_ms=30000)
        try:
            tx = host.adopt_transaction()
            assert isinstance(tx, Ok), tx
            yield create_reference_assembly(CatalogRuntimeConfiguration(), host).value, tx.value
        finally:
            host.detach()


@pytest.fixture(scope='module')
def postgres(tmp_path_factory):
    with LocalPostgres(tmp_path_factory.mktemp('copy-pg') / 'data') as server:
        yield server.info.connection_uri


@pytest.fixture
def database(postgres):
    from uuid import uuid4

    name = 'copy_' + uuid4().hex[:16]
    with psycopg.connect(postgres, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(postgres, dbname=name, autocommit=True, options='-c statement_timeout=10000') as connection:
                yield connection
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def install(connection, **options):
    with adopted(connection) as (assembly, tx):
        result = assembly.install_in_transaction(tx, **options)
        assert isinstance(result, Ok), (result, assembly._host._custody.last_attempt.error)
        assert hasattr(result.value, 'owner_role'), result
        return result.value


@pytest.mark.parametrize('options, expected', [({'key_reuse': 'allow'}, 'allow'), ({}, 'forbid')])
def test_copy_store_option_is_fixed(database, options, expected):
    installed = install(database, **options)
    assert database.execute("SELECT value FROM truss.setting WHERE key='key_reuse'").fetchone() == (expected,)
    assert database.execute("SELECT original_settings->>'key_reuse' FROM truss.runtime_feed_configuration").fetchone() == (expected,)

    with database.transaction():
        database.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(installed.owner_role)))
        for statement in (
            "UPDATE truss.setting SET value=to_jsonb('forbid'::text) WHERE key='key_reuse'",
            "DELETE FROM truss.setting WHERE key='key_reuse'",
            "TRUNCATE truss.setting",
        ):
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState), database.transaction():
                database.execute(statement)
        if expected == 'forbid':
            database.execute("UPDATE truss.setting SET value=to_jsonb('host'::text) WHERE key='journal_mode'")
    if expected == 'forbid':
        assert database.execute("SELECT value FROM truss.setting WHERE key='journal_mode'").fetchone() == ('host',)


def copy_model():
    from pathlib import Path

    fixture = Path(__file__).resolve().parents[3] / 'hosts/go/testdata/docs.umf.json'
    model = json.loads(fixture.read_bytes())
    model['vocabularies']['truss.graph'] = {'version': '0.1.0'}
    model['modules'][0]['elements'][0]['extensions']['truss.graph'] = {
        'scope': {'module': 'docs', 'element': 'Document-project'},
    }
    return model


@contextmanager
def login(database, *memberships):
    from uuid import uuid4
    from truss.catalog_runtime import _release

    role = 'person_' + uuid4().hex[:16]
    database.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(role)))
    for membership in memberships:
        database.execute(sql.SQL('GRANT {} TO {} WITH SET FALSE').format(
            sql.Identifier(membership), sql.Identifier(role)))
    _, digest, _ = _release()
    try:
        with psycopg.connect(database.info.dsn, user=role, autocommit=True,
                             options=f'-c statement_timeout=10000 -c truss.runtime_digest={digest}') as connection:
            yield connection
    finally:
        # Tests that register feed consumers and audit roles retain those rows
        # until the entire per-test database is removed.
        database.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))


def prepare(assembly, model, revision='r1'):
    from os import environ
    from truss import CatalogDocument

    source = CatalogDocument(model['id'], revision, json.dumps(model).encode())
    return assembly.prepare_catalog((source,), bun_executable=environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))


def accept(registrar, model, *, revision='r1', request_key='copy-model'):
    with adopted(registrar) as (assembly, tx):
        prepared = prepare(assembly, model, revision)
        result = assembly.accept_in_transaction(tx, prepared, request_key=request_key)
        return result, assembly._host._custody.last_attempt.error


def install_copy_store(database, model=None):
    installed = install(database, key_reuse='allow')
    with login(database, installed.registrar_role) as registrar:
        result, native_error = accept(registrar, copy_model() if model is None else model)
        assert isinstance(result, Ok) and hasattr(result.value, 'report_bytes'), (result, str(native_error))
    return installed


OPEN_WHILE_WRITING = ('object', 'edge', 'object_key_bucket', 'key_bucket_guard', 'graph_copy_item')
ALWAYS_REFUSED = (
    'object_key_reservation_bucket', 'runtime_object_attempt', 'runtime_create_group',
    'record_source', 'runtime_import_source', 'journal', 'journal_runtime_horizon',
)
GUARDED = (*OPEN_WHILE_WRITING, *ALWAYS_REFUSED, 'graph_copy_state')

START_REPLACE = ('UPDATE truss.graph_copy_state SET writing=true,write_xid=pg_current_xact_id(),'
                 'last_replace_xid=greatest(last_replace_xid,pg_current_xact_id())')
END_REPLACE = 'UPDATE truss.graph_copy_state SET writing=false'


def refused(connection, statement, params=None, *, error=psycopg.errors.FeatureNotSupported, match=None):
    with pytest.raises(error, match=match), connection.transaction():
        connection.execute(statement, params, prepare=False)


def test_guard(database):
    install_copy_store(database)
    for table in GUARDED:
        for template in ('INSERT INTO truss.{} DEFAULT VALUES', 'DELETE FROM truss.{}', 'TRUNCATE truss.{}'):
            refused(database, sql.SQL(template).format(sql.Identifier(table)))
        column = database.execute("""SELECT attname FROM pg_attribute WHERE attrelid=%s::regclass
            AND attnum>0 AND NOT attisdropped AND attgenerated='' ORDER BY attnum LIMIT 1""", ('truss.' + table,)).fetchone()[0]
        refused(database, sql.SQL('UPDATE truss.{} SET {}={}').format(
            sql.Identifier(table), sql.Identifier(column), sql.Identifier(column)))

    guards = database.execute("""SELECT DISTINCT tgfoid::regproc::text FROM pg_trigger
        WHERE tgname IN ('runtime_copy_guard','runtime_copy_guard_truncate')
          AND tgenabled='A'""").fetchall()
    assert guards == [('truss.runtime_copy_guard',)]

    with database.transaction():
        for change in (
            "writing=true", "last_replace_xid=pg_current_xact_id()",
            "writing=true,last_replace_xid='1'", "singleton=false",
            "epoch=gen_random_uuid(),scopes='{}'",
            "writing=true,last_replace_xid=pg_current_xact_id(),epoch=gen_random_uuid()",
        ):
            refused(database, 'UPDATE truss.graph_copy_state SET ' + change)
        database.execute(START_REPLACE)
        for table in OPEN_WHILE_WRITING:
            database.execute(sql.SQL('DELETE FROM truss.{} WHERE false').format(sql.Identifier(table)))
            refused(database, sql.SQL('TRUNCATE truss.{}').format(sql.Identifier(table)))
        database.execute("INSERT INTO truss.key_bucket_guard VALUES (sha256('a'::bytea),sha256('b'::bytea),0)")
        for table in ALWAYS_REFUSED:
            refused(database, sql.SQL('INSERT INTO truss.{} DEFAULT VALUES').format(sql.Identifier(table)))
        for change in ("epoch=gen_random_uuid()", "modules='[]'", "writing=false,epoch=gen_random_uuid()"):
            refused(database, 'UPDATE truss.graph_copy_state SET ' + change)
        database.execute(END_REPLACE)
        refused(database, START_REPLACE)
        refused(database, 'DELETE FROM truss.key_bucket_guard')

    database.execute(START_REPLACE)
    with database.transaction():
        refused(database, 'DELETE FROM truss.key_bucket_guard')
        refused(database, END_REPLACE)
    assert database.execute('SELECT generation FROM truss.key_bucket_guard').fetchall() == [(0,)]


def nested_model():
    model = copy_model()
    docs = model['modules'][0]
    title = docs['elements'][3]
    title.pop('scalarType')
    title.update(cardinality='map', itemType={'module': 'docs', 'element': 'Title-list'})
    docs['elements'].append({'id': 'Title-list', 'name': 'Title-list', 'kind': 'field',
                            'nullability': 'required', 'cardinality': 'array',
                            'itemType': {'module': 'items', 'element': 'Title-item'}, 'extensions': {}})
    model['modules'].append({'id': 'items', 'namespace': 'items', 'extensions': {}, 'relationships': [],
                             'elements': [{'id': 'Title-item', 'name': 'Title-item', 'kind': 'field',
                                           'scalarType': 'string', 'nullability': 'required',
                                           'cardinality': 'one', 'extensions': {}}]})
    return model


def test_declared_catalog(database):
    install_copy_store(database, nested_model())
    type_id, prop_id = database.execute("""SELECT t.type_id,p.prop_id FROM truss.type_def t
        JOIN truss.prop_def p USING(type_id) WHERE t.element='Document' AND p.element='Document-project'""").fetchone()
    assert database.execute('SELECT scopes,modules FROM truss.graph_copy_state').fetchone() == (
        {str(type_id): str(prop_id)},
        [{'documentId': 'docs', 'moduleId': 'docs', 'write': True},
         {'documentId': 'docs', 'moduleId': 'items', 'write': False}],
    )


@pytest.mark.parametrize('broken, rule, item', [
    ('missing declaration', 'scope declaration', 'Document'),
    ('wrong vocabulary version', 'scope declaration', 'Document'),
    ('extra scope member', 'scope declaration', 'Document'),
    ('scope not first', 'scope declaration', 'Document'),
    ('scope scalar type', 'scope field must be one required string', 'Document'),
    ('second key', 'exactly one primary key required', 'Document'),
    ('association declared as node', 'association record cannot declare a scope', 'Link'),
    ('missing association', 'relationship requires an association record', 'links'),
])
def test_declared_catalog_refuses_broken_rule(database, broken, rule, item):
    from truss import Error

    model = copy_model()
    module = model['modules'][0]
    node, scope, _, _, association, link_id, _ = module['elements']
    link = module['relationships'][0]
    node_key = node['keys'][0]
    if broken == 'missing declaration':
        node['extensions'].clear()
    elif broken == 'wrong vocabulary version':
        model['vocabularies']['truss.graph']['version'] = '0.2.0'
    elif broken == 'extra scope member':
        node['extensions']['truss.graph']['scope']['extra'] = True
    elif broken == 'scope not first':
        node_key['fields'].reverse()
    elif broken == 'scope scalar type':
        scope['scalarType'] = 'integer'
    elif broken == 'second key':
        node['keys'].append({'id': 'second', 'name': 'second', 'primary': False,
                             'fields': [node_key['fields'][1]]})
    elif broken == 'association declared as node':
        association['extensions'] = {'truss.graph': {'scope': {'module': 'docs', 'element': link_id['id']}}}
    elif broken == 'missing association':
        link.pop('associationRecord')
        module['elements'].remove(association)

    installed = install(database, key_reuse='allow')
    with login(database, installed.registrar_role) as registrar:
        result, native_error = accept(registrar, model)
        assert isinstance(result, Error), (broken, result)
        assert result.error.sql_state == '22023', (broken, result, native_error)
        assert native_error.diag.message_detail.startswith(f"'docs'/'docs'/'{item}': {rule}")
    assert database.execute('SELECT rev FROM truss.schema_head').fetchone() == (0,)
    assert database.execute('SELECT scopes,modules FROM truss.graph_copy_state').fetchone() == ({}, [])


def catalog_payload(registrar, model, revision):
    from truss._catalog_report_semantics import compose_original_catalog_report_semantics, evaluate_catalog_support

    with adopted(registrar) as (assembly, _):
        prepared = prepare(assembly, model, revision)
    report = compose_original_catalog_report_semantics(prepared, evaluate_catalog_support(prepared))
    summary = {k: report[k] for k in ('sourceFormat', 'umf', 'documentValidations')}
    return prepared.input_bytes, prepared.archive_documents_bytes, b'', json.dumps(summary).encode(), b'{}'


def test_catalog_is_fixed_after_first_replace(database):
    model = copy_model()
    installed = install_copy_store(database, model)
    with database.transaction():
        database.execute(START_REPLACE)
        database.execute(END_REPLACE)
    original = database.execute('SELECT * FROM truss.graph_copy_state').fetchall()

    with login(database, installed.registrar_role) as registrar:
        changed = copy_model()
        changed['id'] = 'other-docs'
        candidate = catalog_payload(registrar, changed, 'r1')
        refused(registrar, 'SELECT * FROM truss.catalog_accept(%s,%s,%s,%s,%s,%s)',
                (*candidate, 'accept-new'), match='catalog is fixed')
        refused(registrar, 'SELECT * FROM truss.catalog_accept_with_keys(%s,%s,%s,%s,%s,%s,NULL,false)',
                (*candidate, 'accept-new-keys'), match='catalog is fixed')
        preview = registrar.execute('SELECT * FROM truss.catalog_accept_preview(%s,%s,%s,%s,%s,%s)',
                                    (*candidate, 'preview-new')).fetchone()
        assert preview[0] == '1'
        assert json.loads(preview[2])['interfaceVersion'] == 'truss-catalog-key-candidates/0.1'
        original_catalog = catalog_payload(registrar, model, 'r1')
        unchanged = registrar.execute('SELECT * FROM truss.catalog_accept(%s,%s,%s,%s,%s,%s)',
                                      (*original_catalog, 'accept-unchanged')).fetchone()
        assert unchanged[0] == '1' and unchanged[4] is True
    assert database.execute('SELECT * FROM truss.graph_copy_state').fetchall() == original
    assert database.execute('SELECT rev FROM truss.schema_head').fetchone() == (1,)


def module_roles(database, module='docs'):
    from truss import ModuleAccessGrant

    reader = database.info.dbname + module + '_reader'
    writer = database.info.dbname + module + '_writer'
    for name in (reader, writer):
        database.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(name)))
    with adopted(database) as (assembly, tx):
        result = assembly.configure_module_access_in_transaction(tx, (ModuleAccessGrant('docs', module, reader, writer),))
        assert isinstance(result, Ok) and not hasattr(result.value, 'errors'), result
    return reader, writer


def release_args():
    from truss.catalog_runtime import _release

    manifest, digest, _ = _release()
    return manifest['releaseId'], digest


def test_reset_positions(database):
    installed = install_copy_store(database)
    reader, writer = module_roles(database)
    original = database.execute('SELECT epoch,source_epoch FROM truss.graph_copy_state CROSS JOIN truss.catalog_runtime_installation').fetchone()
    reset = 'SELECT truss.person_graph_reset_positions(%s,%s)'
    for membership in (reader, writer):
        with login(database, membership) as connection:
            refused(connection, reset, release_args(), error=psycopg.Error, match='current person invocation admission')

    with login(database, installed.registrar_role) as connection:
        with database.transaction():
            database.execute('SELECT pg_advisory_xact_lock(1953658227,1735549296)')
            refused(connection, reset, release_args(), error=psycopg.errors.LockNotAvailable)
        with connection.transaction():
            connection.execute("SET LOCAL synchronous_commit TO off")
            assert json.loads(connection.execute(reset, release_args()).fetchone()[0]) == {'outcome': 'reset'}
            assert connection.execute('SHOW synchronous_commit').fetchone() == ('on',)

    updated = database.execute('SELECT epoch,source_epoch FROM truss.graph_copy_state CROSS JOIN truss.catalog_runtime_installation').fetchone()
    assert updated[0] != original[0] and updated[1] == original[1]


def native_call(connection, name, args):
    placeholders = sql.SQL(',').join(sql.Placeholder() for _ in args)
    return connection.execute(sql.SQL('SELECT truss.{}({})').format(sql.Identifier(name), placeholders), args,
                              prepare=False).fetchone()[0]


def writer_grants(database, writer):
    """Find granted functions whose installed call graph reaches a Truss write."""
    import re

    routines = database.execute("""SELECT p.proname,p.prosrc,
        ARRAY(SELECT format_type(t,NULL) FROM unnest(p.proargtypes::oid[]) t),
        EXISTS(SELECT FROM aclexplode(p.proacl) acl WHERE acl.grantee=%s::regrole AND acl.privilege_type='EXECUTE')
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='truss'""", (writer,)).fetchall()
    calls = {}
    mutators = set()
    for name, body, _, _ in routines:
        code = re.sub(r'--[^\n]*', '', body)
        calls.setdefault(name, set()).update(re.findall(r'\btruss\.(\w+)\s*\(', code))
        if re.search(r'\b(?:insert\s+into|update|delete\s+from|truncate)\s+truss\.', code, re.IGNORECASE):
            mutators.add(name)
    while True:
        callers = {name for name, targets in calls.items() if targets & mutators} - mutators
        if not callers:
            break
        mutators.update(callers)
    return sorted((name, types) for name, _, types, granted in routines if granted and name in mutators)


def guarded_rows(database):
    return {
        table: database.execute(sql.SQL(
            'SELECT to_jsonb(row) FROM truss.{} row ORDER BY to_jsonb(row)'
        ).format(sql.Identifier(table))).fetchall()
        for table in (*GUARDED, 'runtime_import_budget', 'runtime_import_load_chunk')
    }


def group_probes(writer, model):
    from truss._group_runtime import _bytes, _runtime_context, _wire
    from truss._record_preparation import prepare_records
    from truss.contracts import MapValue, TextValue
    from truss.groups import AuthoredValue, CreateObject, RequestNone, RootlessOwnership
    from psycopg.types.json import Jsonb

    release = release_args()
    reference = json.loads(native_call(writer, 'group_type_reference', ('docs', 'docs', 'Document', *release)))
    operations = (CreateObject(type_definition_pin=reference['definitionPin'], ownership=RootlessOwnership(),
                               values=tuple(AuthoredValue(name=name, value=TextValue(kind='string', text=value))
                                            for name, value in (('project', 'scope'), ('id', 'object')))),)
    documents = _bytes([{'documentId': 'docs', 'sourceText': json.dumps(model)}])
    request = _bytes(_wire(RequestNone()))
    context = _runtime_context(json.loads(native_call(writer, 'group_context', release)))
    semantic = context.input(operations, MapValue(entries=()))
    original = _bytes(_wire(semantic))
    with writer.cursor() as cursor:
        packet = prepare_records(cursor, {}, semantic, original, documents, *release)
    assert packet is not None
    regular = (original, documents, request, *release)

    from truss.temporal import GroupSemanticInput as TemporalGroupInput
    temporal_context = _runtime_context(json.loads(native_call(writer, 'temporal_group_context', release)))
    temporal = TemporalGroupInput(layout_profile=temporal_context.layout_profile,
                                  mutation_profile=temporal_context.mutation_profile,
                                  value_profile=temporal_context.value_profile, catalog=semantic.catalog,
                                  operations=operations, asserted_origin=semantic.asserted_origin)
    original = _bytes(_wire(temporal))
    with writer.cursor() as cursor:
        temporal_packet = prepare_records(cursor, {}, temporal, original, documents, *release, temporal=True)
    assert temporal_packet is not None
    temporal_args = (original, documents, request, *release)
    recovery = _wire(context.request('absent'))
    temporal_recovery = _wire(temporal_context.request('absent'))
    temporal_recovery['identity']['inputProfile'] = 'truss-group-temporal-input/0.1.0'
    return {
        'apply_group': regular, 'apply_group_prepared': (*regular, Jsonb(packet)),
        'apply_temporal_group': temporal_args, 'apply_temporal_group_prepared': (*temporal_args, Jsonb(temporal_packet)),
        'recover_group_request': (*regular[:2], _bytes(recovery), *release),
        'recover_temporal_group_request': (*temporal_args[:2], _bytes(temporal_recovery), *release),
    }, documents


def assert_other_write_paths_refuse(database, writer, writer_role, model, before):
    from uuid import uuid4
    from psycopg.types.json import Jsonb

    granted_writers = writer_grants(database, writer_role)
    assert granted_writers
    probes, documents = group_probes(writer, model)
    release = release_args()
    group_context = json.loads(native_call(writer, 'group_context', release))
    # Even an empty chunk writes work/receipt ledgers on an ordinary store.
    empty_chunk = {key: group_context[key] for key in ('layoutProfile', 'valueProfile')}
    empty_chunk.update(interfaceVersion='truss-batched-import-input/0.1.0', loadId='probe',
                       importProfile=native_call(database, 'runtime_batched_import_profile', ()),
                       catalog={'state': 'current'},
                       assertedOrigin={'kind': 'map', 'entries': []}, records=[], chunkSize='1')
    missing = uuid4()
    type_id = database.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    identity = json.dumps({'operation': 'object_key', 'type': {'typeId': str(type_id)}, 'components': []}).encode()
    identity_probe = (identity, json.dumps(model).encode(), None, *release)
    probes.update(
        import_object_identity=identity_probe, temporal_import_object_identity=identity_probe,
        process_import_chunk=(json.dumps(empty_chunk).encode(), documents, uuid4(), 0, *release),
        import_record_source=(missing, b'{}', 'probe'),
        runtime_owned_import_record_source=(missing, 0, b'{}', 'probe'),
        runtime_owned_import_record_sources=(missing, Jsonb([{'operationIndex': 0, 'originalRecordBase64': 'e30='}]), 'probe'),
    )
    copy_writers = {'graph_replace', 'graph_apply_batch'}
    assert {name for name, _ in granted_writers} == probes.keys() | copy_writers
    for name, types in granted_writers:
        if name in copy_writers:
            continue
        args = probes[name]
        assert len(types) == len(args), (name, types)
        if name.startswith('apply_'):
            result = json.loads(native_call(writer, name, args))
            assert result == {'outcome': 'unavailable', 'reason': 'profile'}, (name, result)
        elif name.startswith('recover_'):
            # Static reachability includes recovery's call into shared
            # admission. Receipt-only admission never executes a miss.
            result = json.loads(native_call(writer, name, args))
            assert result == {'outcome': 'unavailable', 'reason': 'request_not_observed'}, (name, result)
        else:
            expected = {
                'import_record_source': psycopg.errors.ObjectNotInPrerequisiteState,
                'runtime_owned_import_record_source': psycopg.errors.NoDataFound,
                'runtime_owned_import_record_sources': psycopg.errors.NoDataFound,
            }.get(name, psycopg.errors.FeatureNotSupported)
            with pytest.raises(expected) as raised, writer.transaction():
                native_call(writer, name, args)
            if expected is psycopg.errors.FeatureNotSupported:
                assert raised.value.diag.message_primary == 'installed engine/forbid import policy required'
        assert guarded_rows(database) == before, name


def test_every_other_write_path_refuses(database):
    """@covers CONTRACT-016-AC19"""
    model = copy_model()
    install_copy_store(database, model)
    _, writer_role = module_roles(database)
    before = guarded_rows(database)
    with login(database, writer_role) as writer:
        assert_other_write_paths_refuse(database, writer, writer_role, model, before)

@pytest.mark.parametrize('copy', [True, False], ids=['copy', 'ordinary'])
def test_history_and_feed_refuse(database, copy):
    """@covers CONTRACT-016-AC19"""
    from base64 import b64decode
    from hashlib import sha256
    from uuid import uuid4
    from psycopg.types.json import Jsonb
    from truss import ModuleAuditGrant

    model = copy_model()
    if copy:
        install_copy_store(database, model)
    else:
        installed = install(database)
        with login(database, installed.registrar_role) as registrar:
            accepted, error = accept(registrar, model)
            assert isinstance(accepted, Ok), (accepted, error)
    reader_role, writer_role = module_roles(database)
    feed_role, audit_role = (database.info.dbname + suffix for suffix in ('_feed', '_audit'))
    for role in (feed_role, audit_role):
        database.execute(sql.SQL('CREATE ROLE {} NOLOGIN NOINHERIT').format(sql.Identifier(role)))

    release = release_args()
    if not copy:
        with login(database, writer_role) as writer:
            probes, _ = group_probes(writer, model)
            native_call(writer, 'apply_group_prepared', probes['apply_group_prepared'])
    entity_type = database.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    object_id = 1 if copy else database.execute('SELECT id FROM truss.object').fetchone()[0]
    attempt_id = uuid4() if copy else database.execute('SELECT id FROM truss.runtime_object_attempt').fetchone()[0]
    with adopted(database) as (assembly, tx):
        consumer = assembly.register_feed_consumer_in_transaction(tx, consumer_id='feed', reader_role=feed_role)
        assert isinstance(consumer, Ok), consumer
        prior = consumer.value.checkpoint.content
        audit = assembly.grant_module_audit_access_in_transaction(tx, ModuleAuditGrant(document_id='docs', module_id='docs', auditor_role=audit_role))
        assert isinstance(audit, Ok) and not hasattr(audit.value, 'reason'), audit
    # The direct group-audit facade is private. Exercise its installed body
    # with the same enrolled auditor as the public paging routine.
    database.execute(sql.SQL('GRANT EXECUTE ON FUNCTION truss.read_mutation_group_audit(uuid,int,text,text) TO {}')
                     .format(sql.Identifier(audit_role)))

    def call(connection, name, args):
        if copy:
            with pytest.raises(psycopg.errors.FeatureNotSupported) as refusal, connection.transaction():
                native_call(connection, name, args)
            assert refusal.value.diag.message_primary == 'this store keeps no history', name
            return None
        result = native_call(connection, name, args)
        return json.loads(result) if isinstance(result, bytes) else result

    selection = Jsonb({'kind': 'object', 'documentId': 'docs', 'moduleId': 'docs', 'definitionId': 'Document', 'id': str(object_id)})
    with login(database, reader_role) as reader:
        graph_page = call(reader, 'person_graph_read_after', (None, 64, Jsonb(['docs']), 1048576, *release))
        history = call(reader, 'read_history', (selection, None, None, 64, 1048576, *release))
        events = call(reader, 'person_graph_entity_events', (selection, 64, 1048576, *release))
        if not copy:
            assert graph_page['transactions'] and history and events
        partner = call(reader, 'person_graph_association_partner', ('0', 'docs', 'docs', 'links', 'o', 'unseen', *release))
        assert partner is None
        attribution = (Jsonb({}), entity_type, object_id)
        if copy:
            call(reader, 'person_query_object_attribution', attribution)
        else:
            with pytest.raises(psycopg.Error) as raised:
                native_call(reader, 'person_query_object_attribution', attribution)
            assert raised.value.diag.message_primary != 'this store keeps no history'

    with login(database, audit_role) as auditor:
        group = call(auditor, 'read_mutation_group_audit', (attempt_id, 64, *release))
        page = call(auditor, 'person_page_mutation_group_audit', (Jsonb({}), 64, None, *release))
        loads = call(auditor, 'person_page_import_load_audit', (Jsonb({}), 64, None, *release))
        chunk = (uuid4(), 0, 64, *release)
        if copy:
            call(auditor, 'person_read_import_load_chunk', chunk)
        else:
            assert group and page and loads
            with pytest.raises(psycopg.Error) as raised:
                native_call(auditor, 'person_read_import_load_chunk', chunk)
            assert raised.value.sqlstate == 'P1403'

    with login(database, feed_role, reader_role) as reader:
        page = call(reader, 'read_feed', ('feed', 64, 1048576, *release))
        if copy:
            target, feed_hash, payload = prior, '0' * 64, b'{}'
        else:
            assert page['outcome'] == 'transaction'
            assert b64decode(page['priorBase64']) == prior
            target, feed_hash, payload = b64decode(page['nextBase64']), page['sha256'], b64decode(page['payloadBase64'])
        interval = ('feed', prior, target, feed_hash)
        reread = call(reader, 'reread_feed', (*interval, 64, 1048576, *release))
        if not copy:
            assert all(reread[key] == page[key] for key in page if key != 'safeWatermarkXid')

        request, registration, scope = b'request', b'destination-registration', b'ack-scope'
        destination, request_sha, publication, receipt = 'destination', sha256(request).hexdigest(), 'publication', b'receipt'
        ack = (*interval, destination, request_sha, publication, receipt, *release)
        with reader.transaction():
            reader.execute('SET TRANSACTION READ ONLY')
            reached = call(reader, 'feed_reached', ('feed', b'{}', 1048576, *release))
            reconciled = call(reader, 'reconcile_feed_ack', ack)
            if not copy:
                assert reached['outcome'] == 'unavailable' and reconciled['outcome'] == 'missing'
        with reader.transaction(force_rollback=True):
            advanced = call(reader, 'acknowledge_feed', (*interval, *release))
            if not copy:
                assert advanced['outcome'] == 'advanced'
        with reader.transaction(force_rollback=True):
            advanced = call(reader, 'acknowledge_feed_with_receipt', ack)
            if not copy:
                assert advanced['outcome'] == 'advanced'

        reader.execute('SELECT pg_advisory_lock(811,812)')
        lock = (811, 812, 'fixture-custody-token-32-characters')
        opened = call(reader, 'open_feed_source_custody',
                      (*interval, payload, 64, 1048576, request, registration, scope,
                       destination, request_sha, publication, *release, *lock))
        custody_id = uuid4() if copy else opened['custodyId']
        custody = (custody_id, request, registration, scope)
        renewed = call(reader, 'renew_feed_source_custody', (*custody, 'before_ack', *release, *lock))
        acknowledged = call(reader, 'acknowledge_feed_under_source_custody', (*custody, *ack, *lock))
        with reader.transaction():
            reader.execute('SET TRANSACTION READ ONLY')
            reconciled = call(reader, 'reconcile_feed_ack_under_source_custody', (*custody, *ack, *lock))
        closed = call(reader, 'close_feed_source_custody', (*custody, True, *release, *lock))
        reader.execute('SELECT pg_advisory_unlock(811,812)')
        if not copy:
            assert renewed['phase'] == 'before_ack'
            assert acknowledged['outcome'] == 'advanced' and reconciled['outcome'] == 'matched'
            assert closed is True

    assert database.execute('SELECT checkpoint_bytes FROM truss.runtime_feed_consumer').fetchall() == [(target,)]
    if copy:
        assert database.execute('TABLE truss.runtime_feed_source_custody').fetchall() == []
        assert database.execute('TABLE truss.runtime_feed_ack_receipt').fetchall() == []
