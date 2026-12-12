# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native node replacement and ordinary graph read parity (CONTRACT-016)."""
import json
from contextlib import contextmanager

import psycopg
import pytest
from psycopg import sql

from truss import CatalogDocument, Ok
from truss.contracts import TextValue
from truss.graph import (
    DeleteEdge, DeleteObject, EdgeType, GraphApplied, GraphEdge, GraphInterface, GraphNotFound,
    NodeRef, NodeType, PutEdge, PutObject,
)

import test_graph_copy_store_native as copy_store
from test_graph_copy_store_native import database, postgres  # pytest fixtures
from test_graph_replace_check_native import LINK, NODE, denied, graph, link, node, ref, scope, string, wire


def composite_model():
    model = copy_store.copy_model()
    module = model['modules'][0]
    record, _, amount = module['elements'][:3]
    amount.update(scalarType='decimal', facets={'precision': 8, 'scale': 2})
    index = {'module': 'docs', 'element': 'Document-index'}
    record['members'].append(index)
    record['keys'][0]['fields'].append(index)
    module['elements'].append({'id': 'Document-index', 'name': 'index', 'kind': 'field', 'scalarType': 'integer',
                               'nullability': 'required', 'cardinality': 'one', 'extensions': {}})
    return model


def replace(connection, body, *, remove=(), allow_empty=False):
    options = wire({'remove': remove, 'allowEmpty': allow_empty})
    return json.loads(connection.execute('SELECT truss.person_graph_replace(%s,%s,%s,%s)',
                                        (body, options, *copy_store.release_args()), prepare=False).fetchone()[0])


def counts(*, created=0, changed=0, deleted=0, unchanged=0):
    return {'outcome': 'replaced', 'created': str(created), 'changed': str(changed),
            'deleted': str(deleted), 'unchanged': str(unchanged)}


@contextmanager
def ordinary_store(database, model):
    name = database.info.dbname + '_ordinary'
    with psycopg.connect(database.info.dsn, dbname='postgres', autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(database.info.dsn, dbname=name, autocommit=True,
                                 options='-c statement_timeout=10000') as ordinary:
                installed = copy_store.install(ordinary)
                with copy_store.login(ordinary, installed.registrar_role) as registrar:
                    accepted, error = copy_store.accept(registrar, model)
                    assert isinstance(accepted, Ok), (accepted, error)
                yield ordinary
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def test_nodes_read_by_key(database):
    model = composite_model()
    copy_store.install_copy_store(database, model)
    _, writer_role = copy_store.module_roles(database)
    node_type = NodeType(*NODE)
    primary = ('alpha', TextValue(kind='decimal', text='1.00'), TextValue(kind='integer', text='0'))
    alias = ('alpha', TextValue(kind='decimal', text='1.0'), TextValue(kind='integer', text='-0'))
    original = [string('alpha'), {'kind': 'decimal', 'text': '1.00'}, {'kind': 'integer', 'text': '0'}]
    alternate = [string('alpha'), {'kind': 'decimal', 'text': '1.0'}, {'kind': 'integer', 'text': '-0'}]
    source = (CatalogDocument('docs', 'r1', json.dumps(model).encode()),)

    def payload(key, title):
        return graph(scope('alpha', [{'type': NODE, 'key': key, 'values': {'title': string(title)}}]))

    def read(connection):
        with copy_store.adopted(connection) as (assembly, tx):
            result = GraphInterface(assembly, documents=source).read_object_by_key(tx, node_type=node_type, key=alias)
            assert isinstance(result, Ok), result
            return result.value

    def apply(connection, operation):
        with copy_store.adopted(connection) as (assembly, tx):
            result = GraphInterface(assembly, documents=source).apply(tx, (operation,), actor='test',
                                                                       now='2026-06-01T00:00:00Z')
            assert isinstance(result, Ok) and isinstance(result.value, GraphApplied), result

    with copy_store.login(database, writer_role) as copier:
        assert replace(copier, payload(original, 'first')) == counts(created=1)
        with ordinary_store(database, model) as ordinary:
            _, ordinary_writer_role = copy_store.module_roles(ordinary)
            with copy_store.login(ordinary, ordinary_writer_role) as writer:
                apply(writer, PutObject(type=node_type, key=primary, values=(('title', 'first'),)))
                initial = read(copier)
                assert dict(initial.values) == dict(read(writer).values)
                assert replace(copier, payload(alternate, 'changed')) == counts(changed=1)
                apply(writer, PutObject(type=node_type, key=primary, values=(('title', 'changed'),)))
                changed = read(copier)
                assert dict(changed.values) == dict(read(writer).values)
                assert changed.identity == initial.identity
                assert changed.version == 2
                assert replace(copier, graph(), remove=('alpha',), allow_empty=True) == counts(deleted=1)
                apply(writer, DeleteObject(type=node_type, key=primary))
                assert isinstance(read(copier), GraphNotFound)
                assert isinstance(read(writer), GraphNotFound)


@pytest.fixture
def roles(database):
    copy_store.install_copy_store(database)
    return copy_store.module_roles(database)


def test_unchanged_nodes_write_nothing(database, roles):
    body = graph(scope('alpha', [node('alpha', 'a.md', title=string('old'))]))

    def snapshot():
        rows = copy_store.guarded_rows(database)
        state = rows.pop('graph_copy_state')
        for table in copy_store.OPEN_WHILE_WRITING:
            rows[table] = database.execute(sql.SQL('SELECT ctid, to_jsonb(t) FROM truss.{} t ORDER BY ctid')
                                           .format(sql.Identifier(table))).fetchall()
        return rows, state

    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, body) == counts(created=1)
        old_rows, old_state = snapshot()
        assert replace(writer, body) == counts(unchanged=1)
        rows, state = snapshot()
    assert rows == old_rows
    assert state[0][0]['writing'] is False
    assert state[0][0]['last_replace_xid'] != old_state[0][0]['last_replace_xid']


def test_node_returns(database):
    copy_store.install_copy_store(database, composite_model())
    _, writer_role = copy_store.module_roles(database)
    original = [string('alpha'), {'kind': 'decimal', 'text': '1.00'}, {'kind': 'integer', 'text': '0'}]
    alternate = [string('alpha'), {'kind': 'decimal', 'text': '1.0'}, {'kind': 'integer', 'text': '-0'}]

    def payload(key):
        return graph(scope('alpha', [{'type': NODE, 'key': key, 'values': {}}]))

    ids = set()
    with copy_store.login(database, writer_role) as writer:
        for index, key in enumerate((original, alternate, alternate)):
            if index:
                assert replace(writer, graph(), remove=('alpha',), allow_empty=True) == counts(deleted=1)
                assert database.execute('SELECT live,object_id,version,item::jsonb FROM truss.graph_copy_item'
                                        ).fetchall() == [(False, None, 2, {'deletedNode': {'type': NODE, 'key': original}})]
            assert replace(writer, payload(key)) == counts(created=1)
            object_id, version, item = database.execute('SELECT object_id,version,item::jsonb FROM truss.graph_copy_item'
                                                        ).fetchone()
            assert object_id not in ids and version == 1
            ids.add(object_id)
            assert item == {'node': {'type': NODE, 'key': original, 'values': {}, 'version': '1'}}
            stored_key = database.execute("""SELECT jsonb_agg(o.props->i.prop_id::text ORDER BY i.ord)
                FROM truss.object o JOIN truss.key_def k USING(type_id)
                CROSS JOIN LATERAL unnest(k.prop_ids) WITH ORDINALITY i(prop_id,ord)""").fetchone()[0]
            assert stored_key == original


def test_durable_commit(database, roles):
    body = graph(scope('alpha', [node('alpha', 'a.md')]))
    with copy_store.login(database, roles[1]) as writer:
        writer.execute('SET synchronous_commit = off')
        with writer.transaction():
            assert writer.execute('SHOW synchronous_commit').fetchone() == ('off',)
            assert replace(writer, body) == counts(created=1)
            assert writer.execute('SHOW synchronous_commit').fetchone() == ('on',)


def test_rollback_leaves_old_graph(database, roles):
    body = graph(scope('alpha', [node('alpha', 'a.md')]))
    changed = graph(scope('alpha', [node('alpha', 'a.md', title=string('changed')), node('alpha', 'b.md')]))
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, body) == counts(created=1)
        old = copy_store.guarded_rows(database)
        database.execute("""
            CREATE FUNCTION public.corrupt_copy_item() RETURNS trigger LANGUAGE plpgsql
            SET search_path=pg_catalog,pg_temp AS $$
            BEGIN NEW.item:='{}'; RETURN NEW; END; $$;
            CREATE TRIGGER corrupt_copy_item BEFORE INSERT OR UPDATE ON truss.graph_copy_item
            FOR EACH ROW EXECUTE FUNCTION public.corrupt_copy_item()
        """)
        with writer.transaction():
            with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='writes differ'), writer.transaction():
                replace(writer, changed)
            assert writer.execute('SELECT 1').fetchone() == (1,)
        assert copy_store.guarded_rows(database) == old
        database.execute('DROP TRIGGER corrupt_copy_item ON truss.graph_copy_item')
        with writer.transaction():
            writer.execute('SET CONSTRAINTS ALL IMMEDIATE')
            with writer.transaction(force_rollback=True):
                assert replace(writer, changed) == counts(created=1, changed=1)
        assert copy_store.guarded_rows(database) == old
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
        assert replace(writer, changed) == counts(created=1, changed=1)


def test_second_replace_in_one_transaction(database, roles):
    body = graph(scope('alpha', [node('alpha', 'a.md')]))
    with copy_store.login(database, roles[1]) as writer, writer.transaction():
        assert replace(writer, body) == counts(created=1)
        assert replace(writer, body) == denied('second_replace')
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)


def test_replace_requires_writer(database, roles):
    with copy_store.login(database, roles[0]) as reader, pytest.raises(psycopg.Error) as error:
        replace(reader, b'\xff')
    assert error.value.sqlstate == 'P1403'
    assert database.execute('SELECT writing,last_replace_xid FROM truss.graph_copy_state').fetchone() == (False, None)


def test_replace_clears_committed_stale_flag(database, roles):
    database.execute(copy_store.START_REPLACE)
    stale = database.execute('SELECT writing,last_replace_xid FROM truss.graph_copy_state').fetchone()
    assert stale[0] is True

    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, graph(scope('alpha', [node('alpha', 'a.md')]))) == counts(created=1)

    writing, xid = database.execute('SELECT writing,last_replace_xid FROM truss.graph_copy_state').fetchone()
    assert writing is False and xid != stale[1]


def test_link_between_scopes(database, roles):
    a, b = ('alpha', 'a.md'), ('beta', 'b.md')
    alpha = scope(a[0], [node(*a)], [link('l1', ref(*a), ref(*b))])
    beta = scope(b[0], [node(*b)])
    source = (CatalogDocument('docs', 'r1', json.dumps(copy_store.copy_model()).encode()),)
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, graph(beta, alpha)) == counts(created=3)
        assert replace(writer, graph(alpha, beta)) == counts(unchanged=3)
        with copy_store.adopted(writer) as (assembly, tx):
            reader = GraphInterface(assembly, documents=source)
            result = reader.read_edge_by_key(tx, edge_type=EdgeType(*LINK), key=('l1',))
            assert isinstance(result, Ok) and isinstance(result.value, GraphEdge), result
            for key in (a, b):
                page = reader.list_incident_edges(tx, node_type=NodeType(*NODE), key=key, direction='both')
                assert isinstance(page, Ok) and page.value.edges == (result.value,), page


def test_links_read_as_after_graph_apply(database, roles):
    """@covers CONTRACT-016-AC20"""
    model = copy_store.copy_model()
    documents = (CatalogDocument('docs', 'r1', json.dumps(model).encode()),)
    node_type, edge_type = NodeType(*NODE), EdgeType(*LINK)
    a, b, c = ('alpha', 'a.md'), ('beta', 'b.md'), ('beta', 'c.md')

    def put_edge(source, target, value):
        return PutEdge(type=edge_type, key=('l1',), source=NodeRef(node_type, source),
                       target=NodeRef(node_type, target), values=(('kind', value),))

    def payload(source, target, value):
        edge = [] if source is None else [link('l1', ref(*source), ref(*target), kind=string(value))]
        return graph(scope('alpha', [node(*a, title=string('A'))], edge if source == a else ()),
                     scope('beta', [node(*b), *([node(*c)] if source else [])], edge if source not in (a, None) else ()))

    def edge_fields(edge):
        return (edge.type, edge.key, edge.source, edge.target, edge.values)

    def read(connection):
        with copy_store.adopted(connection) as (assembly, tx):
            reader = GraphInterface(assembly, documents=documents)
            edge = reader.read_edge_by_key(tx, edge_type=edge_type, key=('l1',)).value
            rows = [edge_fields(edge) if isinstance(edge, GraphEdge) else edge]
            for key in (a, b, c):
                obj = reader.read_object_by_key(tx, node_type=node_type, key=key).value
                page = reader.list_incident_edges(tx, node_type=node_type, key=key, direction='both').value
                rows.append((obj, page) if isinstance(obj, GraphNotFound) else (
                    obj.type, obj.key, obj.values, tuple(map(edge_fields, page.edges))))
            return rows

    initial = tuple(PutObject(type=node_type, key=key, values=(('title', 'A'),) if key == a else ())
                    for key in (a, b, c))
    with ordinary_store(database, model) as ordinary:
        _, ordinary_writer = copy_store.module_roles(ordinary)
        with copy_store.login(database, roles[1]) as copier, copy_store.login(ordinary, ordinary_writer) as writer:
            edge_ids = None
            for ends, value, operations, expected in (
                ((a, b), 'first', (*initial, put_edge(a, b, 'first')), counts(created=4)),
                ((a, b), 'other', (put_edge(a, b, 'other'),), counts(changed=1, unchanged=3)),
                ((a, c), 'other', (put_edge(a, c, 'other'),), counts(changed=1, unchanged=3)),
                ((b, c), 'last', (put_edge(b, c, 'last'),), counts(changed=1, unchanged=3)),
                ((None, None), None, (DeleteEdge(type=edge_type, key=('l1',)), DeleteObject(type=node_type, key=c)),
                 counts(deleted=2, unchanged=2)),
            ):
                assert replace(copier, payload(*ends, value)) == expected
                with copy_store.adopted(writer) as (assembly, tx):
                    result = GraphInterface(assembly, documents=documents).apply(
                        tx, operations, actor='test', now='2026-06-01T00:00:00Z')
                    assert isinstance(result, Ok) and isinstance(result.value, GraphApplied), result
                assert read(copier) == read(writer)
                if ends[0] is not None:
                    current = database.execute("SELECT object_id,edge_id,version FROM truss.graph_copy_item WHERE kind='link'"
                                               ).fetchone()
                    if edge_ids is None:
                        edge_ids = current[:2]
                    assert current[:2] == edge_ids
                    assert database.execute('SELECT ver FROM truss.edge').fetchone() == (1,)


def test_link_moves_from_a_node_that_goes(database):
    model = copy_store.copy_model()
    relationship = model['modules'][0]['relationships'][0]
    relationship['sourceMultiplicity']['max'] = relationship['targetMultiplicity']['max'] = 1
    copy_store.install_copy_store(database, model)
    _, writer_role = copy_store.module_roles(database)
    a, b, c, d, e = [('alpha', name) for name in 'abcde']

    def set_of(keys, link_ends):
        return graph(scope('alpha', [node(*key) for key in keys],
                           [link(key, ref(*source), ref(*target)) for key, source, target in link_ends]))

    def edges():
        return database.execute("""SELECT order_key,edge.id,src.key_bytes,tgt.key_bytes
            FROM truss.edge JOIN truss.graph_copy_item src ON src.kind='node' AND src.object_id=edge.source_id
            JOIN truss.graph_copy_item tgt ON tgt.kind='node' AND tgt.object_id=edge.target_id
            ORDER BY order_key""").fetchall()

    with copy_store.login(database, writer_role) as writer:
        assert replace(writer, set_of((a, b), [('first', a, b)])) == counts(created=3)
        [first] = edges()
        assert replace(writer, set_of((b, c, d, e), [('first', c, b), ('other', e, d)])) == counts(
            created=4, changed=1, deleted=1, unchanged=1)
        moved, other = edges()
        assert moved[:2] == first[:2] and moved[2] != first[2] and moved[3] == first[3]
        assert replace(writer, set_of((b, c, d, e), [('first', c, d), ('other', e, b)])) == counts(changed=2, unchanged=4)
        swapped_first, swapped_other = edges()
        assert swapped_first[:3] == moved[:3] and swapped_first[3] == other[3]
        assert swapped_other[:3] == other[:3] and swapped_other[3] == moved[3]

        before = copy_store.guarded_rows(database)
        failed = replace(writer, set_of((b, c, d, e), [('first', c, d), ('other', e, b), ('third', c, b)]))
        assert failed['reason'] == 'multiplicity'
        assert any(entry['type'] == NODE for entry in failed['nodes'])
        assert copy_store.guarded_rows(database) == before


def test_link_returns(database, roles):
    a, b = ('alpha', 'a'), ('alpha', 'b')
    nodes = [node(*a), node(*b)]
    old_ids = set()
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, graph(scope('alpha', nodes))) == counts(created=2)
        for _ in range(2):
            assert replace(writer, graph(scope('alpha', nodes, [link('l1', ref(*a), ref(*b))]))) == counts(
                created=1, unchanged=2)
            obj, edge, version = database.execute("SELECT object_id,edge_id,version FROM truss.graph_copy_item WHERE kind='link'"
                                                  ).fetchone()
            assert version == 1 and not old_ids.intersection((obj, edge))
            old_ids.update((obj, edge))
            assert replace(writer, graph(scope('alpha', nodes))) == counts(deleted=1, unchanged=2)
            assert database.execute("SELECT live,object_id,edge_id,version FROM truss.graph_copy_item WHERE kind='link'"
                                    ).fetchone() == (False, None, None, 2)


def test_remove_linked_scope(database, roles):
    a, b = ('alpha', 'a'), ('beta', 'b')
    linked = link('l1', ref(*a), ref(*b))
    alpha = scope('alpha', [node(*a)], [linked])
    link_ref = {field: linked[field] for field in ('type', 'key')}
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, graph(alpha, scope('beta', [node(*b)]))) == counts(created=3)
        before = copy_store.guarded_rows(database)
        assert replace(writer, graph(alpha)) == denied('unlisted_scope', scopes=('beta',))
        assert replace(writer, graph(alpha), remove=('beta',)) == denied('missing_end', links=(link_ref,))
        for bad in ({**linked, 'values': {'kind': {'kind': 'integer', 'text': '0'}}},
                    link('', linked['source'], linked['target'])):
            body = graph(scope('alpha', [node(*a)], [bad]), scope('beta', [node(*b)]))
            assert replace(writer, body)['reason'] == 'invalid'
        assert copy_store.guarded_rows(database) == before
        assert replace(writer, graph(scope('alpha', [node(*a)])), remove=('beta',)) == counts(deleted=2, unchanged=1)


def test_link_moves_scope(database, roles):
    a, b, c = ('alpha', 'a'), ('beta', 'b'), ('beta', 'c')
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, graph(scope('alpha', [node(*a)], [link('l1', ref(*a), ref(*b))]),
                                     scope('beta', [node(*b), node(*c)]))) == counts(created=4)
        first = database.execute("SELECT object_id,edge_id FROM truss.graph_copy_item WHERE kind='link'").fetchone()
        assert replace(writer, graph(scope('beta', [node(*b), node(*c)], [link('l1', ref(*c), ref(*b))])),
                       remove=('alpha',)) == counts(changed=1, deleted=1, unchanged=2)
        assert database.execute("SELECT object_id,edge_id,version,item::jsonb#>>'{link,source,key,0,text}' "
                                "FROM truss.graph_copy_item WHERE kind='link'").fetchone() == (*first, 2, 'beta')



@pytest.mark.parametrize('constraints', ['DEFERRED', 'IMMEDIATE'])
def test_comparison_fails(database, roles, constraints):
    """@covers CONTRACT-016-AC20"""
    database.execute("""
        CREATE FUNCTION public.break_copy_write() RETURNS trigger LANGUAGE plpgsql
        SET search_path=pg_catalog,pg_temp AS $$
        DECLARE fault text := current_setting('truss.test_fault',true);
        BEGIN
            IF fault='drop:'||TG_TABLE_NAME||':'||TG_OP THEN RETURN NULL; END IF;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF;
            IF TG_TABLE_NAME='object' AND TG_OP='UPDATE' AND fault IN ('namespace','key_bytes') THEN
                UPDATE truss.object_key_bucket SET key_bytes=key_bytes
                 WHERE object_id=NEW.id AND type_id=NEW.type_id;
            ELSIF TG_TABLE_NAME='object_key_bucket' THEN
                IF fault='namespace' THEN
                    NEW.namespace_bytes:=NEW.namespace_bytes||convert_to(' ','UTF8');
                ELSIF fault='key_bytes' THEN
                    NEW.key_bytes:=NEW.key_bytes||convert_to('00','UTF8');
                ELSIF fault='key_object' THEN
                    -- Exchange the objects of the two new same-type key rows, with both FKs still valid.
                    SELECT o.id INTO STRICT NEW.object_id FROM truss.object o
                     WHERE o.type_id=NEW.type_id AND o.id<>NEW.object_id
                      AND EXISTS(SELECT FROM jsonb_each(o.props) p WHERE p.value->>'text' IN ('new-a','new-b'));
                END IF;
                IF fault IN ('namespace','key_bytes') THEN
                    INSERT INTO truss.key_bucket_guard(namespace_sha256,key_sha256)
                      VALUES(sha256(NEW.namespace_bytes),sha256(NEW.key_bytes)) ON CONFLICT DO NOTHING;
                END IF;
            ELSIF TG_TABLE_NAME='graph_copy_item' AND TG_OP='UPDATE' THEN
                IF NOT NEW.live AND fault='delete_text' THEN NEW.item:='{}'; END IF;
                IF NOT NEW.live AND fault='delete_xid' THEN NEW.xid:='1'::xid8; END IF;
            END IF;
            RETURN NEW;
        END; $$;
    """)
    for table in ('object', 'edge', 'object_key_bucket', 'graph_copy_item'):
        database.execute(sql.SQL("""
            CREATE TRIGGER break_copy_write BEFORE INSERT OR UPDATE OR DELETE ON truss.{}
            FOR EACH ROW EXECUTE FUNCTION public.break_copy_write()
        """).format(sql.Identifier(table)))

    a, b, c = [ref('alpha', name) for name in 'abc']
    nodes = [node('alpha', name) for name in 'abc']
    old = link('l1', a, b, kind=string('old'))
    change = link('l1', a, c, kind=string('change'))
    new = [link('new-a', a, b), link('new-b', c, b)]

    def payload(*links):
        return graph(scope('alpha', nodes, links))

    def dropped(operation, *tables):
        return [f'drop:{table}:{operation}' for table in tables]

    create_faults = dropped('INSERT', 'object', 'edge', 'object_key_bucket', 'graph_copy_item') + ['key_object']
    change_faults = dropped('UPDATE', 'object', 'edge', 'graph_copy_item') + ['namespace', 'key_bytes']
    delete_faults = dropped('DELETE', 'object', 'edge', 'object_key_bucket')
    delete_faults += dropped('UPDATE', 'graph_copy_item') + ['delete_text', 'delete_xid']
    with copy_store.login(database, roles[1]) as writer:
        assert replace(writer, payload(old)) == counts(created=4)
        before = copy_store.guarded_rows(database)
        for body, faults in ((payload(old, *new), create_faults), (payload(change), change_faults),
                             (payload(), delete_faults)):
            for fault in faults:
                with writer.transaction():
                    writer.execute('SET CONSTRAINTS ALL ' + constraints)
                    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='copy-store writes'), writer.transaction():
                        writer.execute("SELECT set_config('truss.test_fault',%s,true)", (fault,))
                        replace(writer, body)
                    assert writer.execute('SELECT 1').fetchone() == (1,)
                assert copy_store.guarded_rows(database) == before, fault
        assert replace(writer, payload(change)) == counts(changed=1, unchanged=3)


def _sized_graph(size, *, revisions=0):
    nodes = [node('alpha', str(i), title=string('revised' if i < revisions else 'title')) for i in range(size)]
    links = [link(str(i), ref('alpha', str(i)), ref('alpha', str((i + 1) % size)), kind=string('cites'))
             for i in range(size)]
    return graph(scope('alpha', nodes, links))


def _analyze_copy_tables(database):
    database.execute('ANALYZE truss.object, truss.object_key_bucket, truss.edge, truss.graph_copy_item')


def test_retry_after_rolled_back_replace_and_analyze(database, roles):
    body = _sized_graph(7000)
    with copy_store.login(database, roles[1]) as writer:
        def temp_bytes():
            writer.execute('SELECT pg_stat_force_next_flush()')
            return database.execute('SELECT temp_bytes FROM pg_stat_database WHERE datname=current_database()').fetchone()[0]

        before = temp_bytes()
        for attempt in range(2):
            with writer.transaction(force_rollback=True):
                writer.execute("SET LOCAL statement_timeout='18s'")
                assert replace(writer, body) == counts(created=14000)
            after = temp_bytes()
            if attempt == 0:
                fresh_bytes = after - before
            else:
                assert after - before < max(1024**3, 3 * fresh_bytes)
            before = after
        _analyze_copy_tables(database)
        with writer.transaction():
            writer.execute("SET LOCAL statement_timeout='18s'")
            assert replace(writer, body) == counts(created=14000)


def test_grow_and_refresh_analyzed_copy_store(database, roles):
    size = 7000
    with copy_store.login(database, roles[1]) as writer, copy_store.login(database, roles[0]) as reader:
        assert replace(writer, _sized_graph(100)) == counts(created=200)
        _analyze_copy_tables(database)
        with writer.transaction():
            writer.execute("SET LOCAL statement_timeout='18s'")
            assert replace(writer, _sized_graph(size)) == counts(created=13800, changed=1, unchanged=199)

        def read(after):
            parts = reader.execute('SELECT * FROM truss.person_graph_changes(%s,%s,%s)',
                                   (after, *copy_store.release_args())).fetchall()
            return json.loads(parts[-1][0])

        snapshot = read(None)
        assert snapshot['items'] == '14000'
        with writer.transaction():
            writer.execute("SET LOCAL statement_timeout='18s'")
            assert replace(writer, _sized_graph(size, revisions=10)) == counts(changed=10, unchanged=13990)
        assert read(snapshot['position'])['items'] == '10'
