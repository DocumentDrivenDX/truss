# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 bounded copy writes on a private native PostgreSQL cluster."""
import json

import psycopg
import pytest

import test_graph_copy_store_native as store
from test_graph_closure_native import copy_weft  # pytest fixture
from test_graph_copy_store_native import database, postgres  # pytest fixtures
from test_graph_replace_check_native import LINK, graph, link, node, ref, scope, string, wire
from test_graph_replace_native import composite_model, replace, roles  # pytest fixtures


def batch(*, puts=(), links=(), deletes=(), unlink=()):
    return wire({'interfaceVersion': 'truss-graph-apply-batch/0.1.0',
                 'putNodes': puts, 'putLinks': links, 'deleteNodes': deletes, 'deleteLinks': unlink})


def apply(writer, body):
    raw = writer.execute('SELECT truss.person_graph_apply_batch(%s,%s,%s)',
                         (body, *store.release_args()), prepare=False).fetchone()[0]
    return json.loads(raw)


def counts(*, created=0, changed=0, deleted=0, unchanged=0):
    return {'outcome': 'applied', 'created': str(created), 'changed': str(changed),
            'deleted': str(deleted), 'unchanged': str(unchanged)}


def link_ref(key):
    return {'type': LINK, 'key': [string(key)]}


def test_batch_applies_only_named_keys(database, roles):
    a, b, c = ('alpha', 'a'), ('beta', 'b'), ('alpha', 'c')
    ab = link('ab', ref(*a), ref(*b), kind=string('cites'))
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[node(*b, title=string('old'))])) == counts(created=1)
        before_b = database.execute('SELECT object_id,version,xid,item FROM truss.graph_copy_item').fetchone()
        first = batch(puts=[node(*a), node(*c)], links=[ab])
        assert apply(writer, first) == counts(created=3)
        before = store.guarded_rows(database)
        assert apply(writer, first) == counts(unchanged=3)
        after = store.guarded_rows(database)
        assert {k: v for k, v in before.items() if k != 'graph_copy_state'} == {
            k: v for k, v in after.items() if k != 'graph_copy_state'}
        assert database.execute("""SELECT object_id,version,xid,item FROM truss.graph_copy_item
                                  WHERE item::jsonb#>>'{node,key,0,text}'='beta'""").fetchone() == before_b
        first_edge = database.execute('SELECT id FROM truss.edge').fetchone()
        assert apply(writer, batch(links=[link('ab', ref(*c), ref(*b))], deletes=[ref(*a)])) == counts(changed=1, deleted=1)
        assert database.execute('SELECT id FROM truss.edge').fetchone() == first_edge
        assert apply(writer, batch(unlink=[link_ref('ab'), link_ref('unknown')], deletes=[ref(*a), ref(*b)])) == counts(
            deleted=2, unchanged=2)
        assert database.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone() == (4,)
        assert database.execute('SELECT count(*) FROM truss.edge').fetchone() == (0,)
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (1,)


def test_validation_precedes_incident_links(database, roles):
    a, b, absent = ('alpha', 'a'), ('beta', 'b'), ('alpha', 'unknown')
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[node(*a), node(*b)], links=[link('ab', ref(*a), ref(*b))])) == counts(created=3)
        before = store.guarded_rows(database)
        result = apply(writer, batch(deletes=[ref(*b)], links=[link('bad', ref(*absent), ref(*b))]))
        assert result == {'outcome': 'refused', 'reason': 'missing_end', 'truncated': False,
                          'diagnostics': [{'array': 'putLinks', 'index': 0, 'fields': ['source', 'target']}]}
        assert apply(writer, batch(deletes=[ref(*b)]))['reason'] == 'has_edges'
        wrong_type = {**ref(*b), 'type': LINK}
        assert apply(writer, batch(links=[link('bad', ref(*a), wrong_type)]))['reason'] == 'invalid'
        assert store.guarded_rows(database) == before


def test_composite_key_spelling_and_cross_array_duplicates(database):
    store.install_copy_store(database, composite_model())
    _, writer_role = store.module_roles(database)
    a = {**ref('alpha', 'a'), 'key': [string('alpha'), {'kind': 'decimal', 'text': '1.00'},
                                        {'kind': 'integer', 'text': '0'}]}
    alias = {**a, 'key': [string('alpha'), {'kind': 'decimal', 'text': '1.0'},
                          {'kind': 'integer', 'text': '-0'}]}
    with store.login(database, writer_role) as writer:
        assert replace(writer, graph(scope('alpha', [{**a, 'values': {}}])))['created'] == '1'
        original_id = database.execute('SELECT object_id FROM truss.graph_copy_item').fetchone()[0]
        result = apply(writer, batch(puts=[{**a, 'values': {}}], deletes=[alias]))
        assert result['reason'] == 'duplicate'
        assert result['diagnostics'] == [{'array': 'putNodes', 'index': 0}, {'array': 'deleteNodes', 'index': 0}]
        assert apply(writer, batch(deletes=[alias])) == counts(deleted=1)
        assert database.execute('SELECT version,item::jsonb FROM truss.graph_copy_item').fetchone() == (
            2, {'deletedNode': a})
        resurrect = batch(puts=[{**alias, 'values': {}}], links=[link('self', alias, alias)])
        assert apply(writer, resurrect) == counts(created=2)
        item_id, body = database.execute("SELECT object_id,item::jsonb FROM truss.graph_copy_item WHERE kind='node'").fetchone()
        assert item_id != original_id and body == {'node': {**a, 'values': {}, 'version': '1'}}
        assert database.execute("SELECT item::jsonb#>'{link,source}' FROM truss.graph_copy_item WHERE kind='link'").fetchone() == (a,)
        assert apply(writer, resurrect) == counts(unchanged=2)


def test_wire_and_limits(database, roles):
    entry = ref('alpha', 'a')
    with store.login(database, roles[1]) as writer:
        for invalid in (
            None, b'\xff', b'{}', batch(), batch(deletes=[{**entry, 'extra': True}]),
            batch(deletes=[{**entry, 'key': [0]}]), batch(links=[{'type': LINK, 'key': [string('a')], 'values': {}}]),
            batch(deletes=[entry]).replace(b'"putNodes":[]', b'"putNodes":[],"putNodes":[]'),
        ):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                apply(writer, invalid)
        assert apply(writer, b'x' * 2097153)['reason'] == 'too_large'
        valid = batch(deletes=[entry])
        assert apply(writer, valid + b' ' * (2097152 - len(valid))) == counts(unchanged=1)
        assert apply(writer, batch(deletes=[entry] * 2049))['reason'] == 'too_large'
        limit = batch(deletes=[ref('alpha', str(i)) for i in range(2048)])
        assert apply(writer, limit) == counts(unchanged=2048)
        huge_field = '\x01' * 11000
        raw = writer.execute('SELECT truss.person_graph_apply_batch(%s,%s,%s)',
                             (batch(puts=[node('a', 'a', **{huge_field: string('x')})]), *store.release_args()),
                             prepare=False).fetchone()[0]
        assert len(raw) <= 65536 and json.loads(raw)['truncated'] is True
        refused = apply(writer, batch(puts=[node('a', str(i), z=string('x'), a=string('x')) for i in range(101)]))
        assert refused['reason'] == 'invalid' and refused['truncated']
        assert [d['index'] for d in refused['diagnostics']] == list(range(100))
        assert all(d['fields'] == ['a', 'z'] for d in refused['diagnostics'])


@pytest.mark.parametrize('first,second', [('batch', 'batch'), ('batch', 'replace'), ('replace', 'batch'), ('replace', 'replace')])
def test_second_writer_with_noop_and_lower_xid(database, roles, first, second):
    empty_replace = graph()

    def invoke(writer, kind):
        if kind == 'batch':
            return apply(writer, batch(deletes=[ref('alpha', 'unknown')]))
        return replace(writer, empty_replace, allow_empty=True)

    with store.login(database, roles[1]) as older, store.login(database, roles[1]) as newer:
        with older.transaction():
            old_xid = older.execute('SELECT pg_current_xact_id()::text').fetchone()[0]
            assert apply(newer, batch(deletes=[ref('alpha', 'unknown')])) == counts(unchanged=1)
            high = database.execute('SELECT last_replace_xid::text FROM truss.graph_copy_state').fetchone()[0]
            assert int(high) > int(old_xid)
            assert invoke(older, first)['outcome'] in ('applied', 'replaced')
            assert invoke(older, second)['reason'] == ('second_write' if second == 'batch' else 'second_replace')
        assert database.execute('SELECT write_xid::text,last_replace_xid::text,writing FROM truss.graph_copy_state').fetchone() == (
            old_xid, high, False)


def test_batch_multiplicity_across_commits(database):
    model = store.copy_model()
    relationship = model['modules'][0]['relationships'][0]
    relationship['sourceMultiplicity'].update(min=1, max=1)
    relationship['targetMultiplicity'].update(min=1, max=1)
    store.install_copy_store(database, model)
    _, writer_role = store.module_roles(database)
    a, b = ('alpha', 'a'), ('beta', 'b')
    with store.login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[node(*a)]))['reason'] == 'multiplicity'
        assert apply(writer, batch(puts=[node(*a), node(*b)], links=[
            link('a', ref(*a), ref(*a)), link('b', ref(*b), ref(*b))])) == counts(created=4)
        result = apply(writer, batch(unlink=[link_ref('a')]))
        assert result['reason'] == 'multiplicity'
        assert result['diagnostics'][0]['array'] == 'deleteLinks'
        assert result['diagnostics'][0]['relationship'] == LINK
        assert apply(writer, batch(links=[link('a', ref(*a), ref(*b)), link('b', ref(*b), ref(*a))])) == counts(changed=2)
        assert apply(writer, batch(links=[link('parallel', ref(*a), ref(*b))]))['reason'] == 'multiplicity'
        assert apply(writer, batch(deletes=[ref(*a), ref(*b)], unlink=[link_ref('a'), link_ref('b')])) == counts(deleted=4)


def test_batch_rights_and_store_mode(database):
    from test_graph_replace_native import ordinary_store

    store.install_copy_store(database, store.nested_model())
    reader, writer = store.module_roles(database)
    item_reader, _ = store.module_roles(database, 'items')
    for role in (reader, writer, item_reader):
        with store.login(database, role) as connection, pytest.raises(psycopg.Error) as error:
            apply(connection, b'\xff')
        assert error.value.sqlstate == 'P1403'
    with store.login(database, writer, item_reader) as connection:
        assert apply(connection, batch(puts=[node('alpha', 'a')])) == counts(created=1)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute('SELECT truss.runtime_graph_copy_begin()')
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute('DELETE FROM truss.object')
    with ordinary_store(database, store.copy_model()) as ordinary:
        with store.login(ordinary, store.module_roles(ordinary)[1]) as connection:
            with pytest.raises(psycopg.errors.FeatureNotSupported):
                apply(connection, b'\xff')


@pytest.mark.parametrize(('table', 'event', 'when', 'body'), [
    ('object', 'INSERT', '', 'RETURN NULL;'),
    ('object', 'UPDATE', '', "NEW.props:=OLD.props; RETURN NEW;"),
    ('edge', 'UPDATE', '', 'RETURN NULL;'),
    ('key_bucket_guard', 'INSERT', '', "NEW.namespace_sha256:=sha256(NEW.namespace_sha256); RETURN NEW;"),
    ('edge', 'DELETE', '', 'RETURN NULL;'),
    ('object', 'DELETE', 'node', 'RETURN NULL;'),
    ('object', 'DELETE', 'link', 'RETURN NULL;'),
    ('edge', 'INSERT', '', 'RETURN NULL;'),
    ('graph_copy_item', 'INSERT OR UPDATE', '', 'RETURN NULL;'),
    ('graph_copy_item', 'INSERT OR UPDATE', '', "NEW.item:='{}'; RETURN NEW;"),
    ('object', 'INSERT', '', """
        IF pg_trigger_depth()=1 THEN
          INSERT INTO truss.object(type_id,props,rev,ver) VALUES (NEW.type_id,NEW.props,NEW.rev,NEW.ver);
        END IF;
        RETURN NEW;
    """),
])
def test_bad_dml_rolls_back_and_writer_savepoint_is_reusable(database, roles, table, event, when, body):
    # Both a physical phase and the Changes index must roll back on each fault.
    a, b, c = ('alpha', 'a'), ('alpha', 'b'), ('beta', 'c')
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[node(*a), node(*b)], links=[
            link('old', ref(*a), ref(*b)), link('carry', ref(*b), ref(*b))])) == counts(created=4)
        before = store.guarded_rows(database)
        if when:
            oid = database.execute("""SELECT object_id FROM truss.graph_copy_item WHERE kind=%s
                AND (item::jsonb#>>'{link,key,0,text}'='old' OR item::jsonb#>>'{node,key,1,text}'='a')""", (when,)).fetchone()[0]
            when = f'WHEN (OLD.id={oid})'
        database.execute(f"""
            CREATE FUNCTION public.batch_fault() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN {body} END; $$;
            CREATE TRIGGER batch_fault BEFORE {event} ON truss.{table}
            FOR EACH ROW {when} EXECUTE FUNCTION public.batch_fault();
        """)
        request = batch(puts=[node(*c), node(*b, title=string('changed'))], links=[
            link('new', ref(*c), ref(*b)), link('carry', ref(*b), ref(*c))],
            deletes=[ref(*a)], unlink=[link_ref('old')])
        with writer.transaction():
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match=r'writes (differ|violate storage constraints)'), writer.transaction():
                apply(writer, request)
            assert writer.execute('SELECT 1').fetchone() == (1,)
        assert store.guarded_rows(database) == before
        database.execute(f'DROP TRIGGER batch_fault ON truss.{table}')
        with writer.transaction():
            with writer.transaction(force_rollback=True):
                assert apply(writer, request) == counts(created=2, changed=2, deleted=2)
            assert apply(writer, request) == counts(created=2, changed=2, deleted=2)


def test_cancellation_keeps_first_batch_unpublished(database, roles):
    from test_graph_changes_native import changes

    a, b = ('alpha', 'a'), ('beta', 'b')
    request = batch(puts=[node(*a), node(*b)], links=[link('ab', ref(*a), ref(*b))])
    database.execute("""
        CREATE FUNCTION public.delay_edge() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF current_setting('application_name')='cancel-batch' THEN PERFORM pg_sleep(10); END IF;
          RETURN NEW;
        END; $$;
        CREATE TRIGGER delay_edge BEFORE INSERT ON truss.edge FOR EACH ROW EXECUTE FUNCTION public.delay_edge()
    """)
    with store.login(database, roles[1]) as writer, store.login(database, roles[0]) as reader:
        with writer.transaction():
            writer.execute("SET LOCAL application_name='cancel-batch'")
            writer.execute("SET LOCAL statement_timeout='200ms'")
            with pytest.raises(psycopg.errors.QueryCanceled), writer.transaction():
                apply(writer, request)
            assert changes(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]
            writer.execute("SET LOCAL application_name='write-batch'")
            writer.execute("SET LOCAL statement_timeout='10s'")
            assert apply(writer, request) == counts(created=3)
            assert changes(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]
        assert sum(len(row['items']) for row in changes(reader) if isinstance(row.get('items'), list)) == 3


def test_batch_item_exact_utf8_bound(database, roles):
    from test_graph_changes_native import changes

    a = ('alpha', 'a')
    draft = node(*a, title=string('🦆"\\'))
    text = database.execute('SELECT %s::jsonb::text', (wire({'node': {**draft, 'version': '1'}}).decode(),)).fetchone()[0]
    draft['values']['title']['text'] += 'a' * (1048576 - len(text.encode()))
    with store.login(database, roles[1]) as writer, store.login(database, roles[0]) as reader:
        assert apply(writer, batch(puts=[draft])) == counts(created=1)
        assert database.execute('SELECT octet_length(item) FROM truss.graph_copy_item').fetchone() == (1048576,)
        assert changes(reader)[0]['items'] == [{'node': {**draft, 'version': '1'}}]
        draft['values']['title']['text'] += 'x'
        assert apply(writer, batch(puts=[draft]))['reason'] == 'too_large'
        assert database.execute('SELECT version FROM truss.graph_copy_item').fetchone() == (1,)


def test_batch_and_replace_visibility_and_locking(database):
    from test_graph_changes_native import changes

    installed = store.install_copy_store(database)
    reader_role, writer_role = store.module_roles(database)
    a, b = ('alpha', 'a'), ('beta', 'b')
    with (store.login(database, writer_role, installed.registrar_role) as writer,
          store.login(database, writer_role, installed.registrar_role) as other,
          store.login(database, reader_role) as reader):
        assert apply(writer, batch(puts=[node(*a)])) == counts(created=1)
        first = changes(reader)
        position = first[-1]['position']
        with writer.transaction():
            assert apply(writer, batch(puts=[node(*b)], links=[link('ab', ref(*a), ref(*b))])) == counts(created=2)
            assert changes(reader) == first
            assert replace(other, graph(scope('alpha', [node(*a)])))['reason'] == 'busy'
            assert apply(other, batch(deletes=[ref(*a)]))['reason'] == 'busy'
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute('SELECT truss.person_graph_reset_positions(%s,%s)', store.release_args())
        assert sum(len(row['items']) for row in changes(reader, position) if isinstance(row.get('items'), list)) == 2
        assert replace(other, graph(scope('alpha', [node(*a)])))['reason'] == 'unlisted_scope'
        with writer.transaction():
            assert replace(writer, graph(scope('alpha', [node(*a)])), remove=['beta'])['deleted'] == '2'
            writer.execute('SELECT truss.person_graph_reset_positions(%s,%s)', store.release_args())
            assert changes(reader, position)[-1].get('position')
        assert changes(reader, position) == [{'outcome': 'refused', 'reason': 'start_over', 'detail': 'epoch'}]


def test_batch_admission_checks_wrapper_guard_and_attachments(database, roles, copy_weft):
    from truss.graph_closure import inspect_graph_closure

    registrar, = database.execute('SELECT registrar_oid::regrole::text FROM truss.catalog_runtime_installation').fetchone()

    def inspect():
        with database.transaction():
            return inspect_graph_closure(database, reader_roles=(roles[0],), writer_roles=(roles[1],),
                                         registrar_role=registrar)

    assert inspect().passed
    with database.transaction(force_rollback=True):
        database.execute('ALTER FUNCTION truss.person_graph_apply_batch(bytea,text,text) RENAME TO missing_batch')
        assert any('person_graph_apply_batch' in p for p in inspect().problems)
    with database.transaction(force_rollback=True):
        database.execute('ALTER FUNCTION truss.runtime_copy_guard() RESET search_path')
        assert any('runtime_copy_guard' in p for p in inspect().problems)
    with database.transaction(force_rollback=True):
        database.execute('ALTER TABLE truss.graph_copy_state DISABLE TRIGGER runtime_copy_guard')
        assert 'copy-store write triggers differ' in inspect().problems



def test_batch_exact_values_and_absence(database):
    model = store.copy_model()
    model['modules'][0]['elements'][3]['scalarType'] = 'integer'
    store.install_copy_store(database, model)
    _, writer_role = store.module_roles(database)
    value = {'kind': 'integer', 'text': '9223372036854775807'}
    with store.login(database, writer_role) as writer:
        for version, values, expected in [
            ('1', {'title': value}, counts(created=1)),
            ('2', {'title': {'kind': 'null'}}, counts(changed=1)),
            ('3', {}, counts(changed=1)),
        ]:
            payload = node('alpha', 'a', **values)
            assert apply(writer, batch(puts=[payload])) == expected
            assert database.execute('SELECT item::jsonb FROM truss.graph_copy_item').fetchone() == (
                {'node': {**payload, 'version': version}},)
            assert apply(writer, batch(puts=[payload])) == counts(unchanged=1)


def test_degree_probe_stops_at_the_planned_threshold(database):
    model = store.copy_model()
    model['modules'][0]['relationships'][0]['targetMultiplicity']['max'] = 4
    store.install_copy_store(database, model)
    _, writer_role = store.module_roles(database)
    a, b = ('alpha', 'a'), ('beta', 'b')
    with store.login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[node(*a), node(*b)], links=[
            link(str(k), ref(*a), ref(*b)) for k in range(4)])) == counts(created=6)
    node_id, rel_id = database.execute('SELECT source_id,rel_type_id FROM truss.edge LIMIT 1').fetchone()
    # Isolate the outgoing side of a planned insertion to examine the exact
    # budget boundary. It takes one side and four candidates to prove overflow.
    from psycopg.types.json import Jsonb

    plan = [Jsonb({'operation': 2, 'idx': 0, 'kind': 'link', 'type_id': rel_id, 'source_id': node_id})]
    for limit, reason in ((4, 'work_limit'), (5, 'multiplicity')):
        result = database.execute("SELECT truss.runtime_graph_batch_multiplicity(%s::jsonb[],'{}',%s)",
                                  (plan, limit)).fetchone()[0]
        assert json.loads(result)['reason'] == reason
    with database.transaction():
        database.execute('SET LOCAL enable_seqscan=off')
        database.execute('SET LOCAL enable_bitmapscan=off')
        for column, index in (('source_id', 'edge_out'), ('target_id', 'edge_in')):
            [query], = database.execute(f"""EXPLAIN (FORMAT JSON, COSTS OFF)
                SELECT 1 FROM truss.edge WHERE {column}=%s AND rel_type_id=%s LIMIT 4""",
                                        (node_id, rel_id)).fetchone()
            assert query['Plan']['Plans'][0]['Index Name'] == index


def test_unbounded_sides_do_not_consume_the_affected_side_budget(database):
    model = store.copy_model()
    relationship = model['modules'][0]['relationships'][0]
    relationship['sourceMultiplicity'].update(min=0, max='*')
    relationship['targetMultiplicity'].update(min=0, max='*')
    store.install_copy_store(database, model)
    _, writer_role = store.module_roles(database)
    with store.login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[node('alpha', 'unbounded')])) == counts(created=1)


@pytest.mark.parametrize('locked', ['schema_head', 'graph_copy_state'])
def test_copy_catalog_and_state_locks_are_nowait(database, roles, locked):
    with store.login(database, roles[1]) as writer, database.transaction():
        database.execute(f'SELECT 1 FROM truss.{locked} FOR UPDATE')
        with pytest.raises(psycopg.errors.LockNotAvailable):
            apply(writer, batch(puts=[node('alpha', 'a')]))


def test_noop_batch_freezes_catalog_and_makes_changes_ready(database):
    from test_graph_changes_native import changes

    installed = store.install_copy_store(database)
    reader_role, writer_role = store.module_roles(database)
    with (store.login(database, writer_role) as writer, store.login(database, reader_role) as reader,
          store.login(database, installed.registrar_role) as registrar):
        assert changes(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]
        candidate = store.copy_model()
        candidate['id'] = 'other-docs'
        original = store.catalog_payload(registrar, candidate, 'r1')
        with writer.transaction():
            assert apply(writer, batch(deletes=[ref('alpha', 'never-stored')])) == counts(unchanged=1)
            store.refused(registrar, 'SELECT * FROM truss.catalog_accept(%s,%s,%s,%s,%s,%s)',
                          (*original, 'conflicting-catalog'), error=psycopg.errors.LockNotAvailable)
            assert changes(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]
        [trailer] = changes(reader)
        assert trailer['items'] == '0'
        store.refused(registrar, 'SELECT * FROM truss.catalog_accept(%s,%s,%s,%s,%s,%s)',
                      (*original, 'new-catalog'), match='catalog is fixed')
        assert database.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone() == (0,)


def test_batch_compares_full_key_bytes_on_hash_match(database, roles):
    from psycopg import sql

    before = node('alpha', 'before')
    other = ref('alpha', 'different-key')
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[before])) == counts(created=1)
        # Emulate a digest collision without replacing the hash function used
        # to derive the request key. Change the stored digest expression on
        # this test database so the index routes the other key to this row.
        digest, = database.execute("""SELECT encode(sha256(truss.derive_catalog_key_tuple(
          c.type_id,k.key_num,%s::jsonb)),'hex') FROM truss.graph_copy_item c
          JOIN truss.key_def k USING(type_id)""", (json.dumps(other['key']),)).fetchone()
        database.execute(sql.SQL("""ALTER TABLE truss.graph_copy_item ALTER COLUMN key_sha256
                                    SET EXPRESSION AS (decode({},'hex'))""").format(sql.Literal(digest)))
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='key hash collision'):
            apply(writer, batch(deletes=[other]))
        assert database.execute('SELECT item::jsonb FROM truss.graph_copy_item').fetchone() == (
            {'node': {**before, 'version': '1'}},)


def test_changes_includes_late_batch_after_higher_xid_replace(database, roles):
    from test_graph_changes_native import changes

    a, b, c = ('alpha', 'a'), ('beta', 'b'), ('gamma', 'c')
    with (store.login(database, roles[1]) as older, store.login(database, roles[1]) as newer,
          store.login(database, roles[0]) as reader):
        assert apply(newer, batch(puts=[node(*a)])) == counts(created=1)
        with older.transaction():
            xid, = older.execute('SELECT pg_current_xact_id()::text').fetchone()
            assert replace(newer, graph(scope('alpha', [node(*a)]), scope('beta', [node(*b)])))['created'] == '1'
            position = changes(reader)[-1]['position']
            assert int(position.rsplit(':', 1)[1]) <= int(xid)
            assert apply(older, batch(puts=[node(*c)])) == counts(created=1)
            assert sum(len(row['items']) for row in changes(reader) if isinstance(row.get('items'), list)) == 2
        incremental = [item for row in changes(reader, position) if isinstance(row.get('items'), list) for item in row['items']]
        assert {item['node']['key'][1]['text'] for item in incremental} == {'b', 'c'}
        assert int(changes(reader)[-1]['position'].rsplit(':', 1)[1]) > int(xid)
