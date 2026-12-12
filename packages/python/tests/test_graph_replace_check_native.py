# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native replace validation against a real PostgreSQL copy store."""
import json
from random import Random
from string import ascii_letters, digits, punctuation
from contextlib import contextmanager

import psycopg
import pytest
from psycopg import sql

import test_graph_copy_store_native as copy_store
from test_graph_copy_store_native import database, postgres  # pytest fixtures

NODE = ['docs', 'docs', 'Document']
LINK = ['docs', 'docs', 'links']


def string(text):
    return {'kind': 'string', 'text': text}


def ref(scope, name):
    return {'type': NODE, 'key': [string(scope), string(name)]}


def node(scope, name, **values):
    return {**ref(scope, name), 'values': values}


def link(name, source, target, **values):
    return {'type': LINK, 'key': [string(name)], 'source': source, 'target': target, 'values': values}


def scope(name, nodes, links=()):
    return {'name': name, 'nodes': list(nodes), 'links': list(links)}


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def graph(*scopes):
    return wire({'interfaceVersion': 'truss-graph-replace/0.1.0', 'scopes': scopes})


@pytest.fixture
def store(database):
    return configured_store(database)


def configured_store(database, model=None):
    installed = copy_store.install_copy_store(database, model)
    _, writer_role = copy_store.module_roles(database)
    actor = database.execute('SELECT %s::regrole::oid', (writer_role,)).fetchone()[0]
    return database, installed.owner_role, actor


@contextmanager
def checker(store):
    database, owner, actor = store
    with database.transaction():
        database.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(owner)))

        def check(original_set, *, remove=(), allow_empty=False):
            options = wire({'remove': remove, 'allowEmpty': allow_empty})
            return database.execute('SELECT truss.runtime_graph_replace_check(%s,%s,%s::oid,%s,%s)',
                                    (original_set, options, actor, *copy_store.release_args()),
                                    prepare=False).fetchone()[0]

        yield check


def test_differences_of_two_scopes(store):
    a, b = node('alpha', 'a.md', title=string('A')), node('beta', 'b.md')
    edge = link('l1', ref('alpha', 'a.md'), ref('beta', 'b.md'), kind=string('cites'))
    with checker(store) as check:
        answer = check(graph(scope('alpha', [a], [edge]), scope('beta', [b])))
    assert answer['outcome'] == 'checked'
    assert [(row['kind'], row['change']) for row in answer['items']] == [
        ('node', 'created'), ('node', 'created'), ('link', 'created')]
    assert [json.loads(row['item']) for row in answer['items']] == [
        {'node': {**a, 'version': '1'}}, {'node': {**b, 'version': '1'}},
        {'link': {**edge, 'version': '1'}}]
    assert all(row['keyBytes'] for row in answer['items'])
    assert store[0].execute('SELECT writing,last_replace_xid FROM truss.graph_copy_state').fetchone() == (False, None)


def test_link_key_index_bound(store):
    rng = Random(416)
    key = ''.join(rng.choices(ascii_letters + digits + punctuation, k=2689))
    a, b = node('alpha', 'a.md'), node('alpha', 'b.md')
    source, target = ref('alpha', 'a.md'), ref('alpha', 'b.md')
    with checker(store) as check:
        assert check(graph(scope('alpha', [a, b], [link(key[:-1], source, target)])))['outcome'] == 'checked'
        too_long = link(key, source, target)
        assert check(graph(scope('alpha', [a, b], [too_long]))) == denied(
            'invalid', links=[{**identity(too_long), 'fields': ['key']}])


def identity(item):
    return {field: item[field] for field in ('type', 'key')}


def denied(reason, *, scopes=(), nodes=(), links=(), total=None):
    return {'outcome': 'refused', 'reason': reason, 'scopes': list(scopes), 'nodes': list(nodes),
            'links': list(links), 'total': str(len(scopes) + len(nodes) + len(links) if total is None else total)}


def test_refusal_order_and_exact_lists(store):
    a = node('alpha', 'a')
    end = ref('alpha', 'absent')
    bad = link('l', identity(a), end)
    unknown = {**a, 'type': ['docs', 'docs', 'Unknown']}
    bad_values = node('alpha', 'invalid', title={'kind': 'integer', 'text': '12'}, extra=string('x'),
                      id=string('property already in key'))
    # Framing for ['a', value] uses 13 tuple bytes before value and is hex stored.
    transport_cap = (1048576 - len('umf-key-tuple-v1:hex:')) // 2
    huge = node('a', 'x' * (transport_cap - 13 + 1))
    with checker(store) as check:
        assert check(b'x' * 16777217) == denied('too_large')
        assert check(graph(scope('alpha', [unknown, bad_values], [bad]), scope('alpha', [unknown]))) == denied(
            'invalid', nodes=({**identity(unknown), 'fields': ['type']},
                              {**identity(bad_values), 'fields': ['extra', 'id', 'title']}))

        ends = (identity(a), identity(a))
        empty_id = link('', *ends)
        assert check(graph(scope('a', [huge]), scope('alpha', [a], [empty_id]))) == denied(
            'invalid', nodes=({**identity(huge), 'fields': ['key']},),
            links=({**identity(empty_id), 'fields': ['key']},))

        assert check(graph(scope('alpha', [a], [bad]), scope('alpha', [a], [bad])), remove=('alpha',)) == denied(
            'duplicate', scopes=('alpha',), nodes=(identity(a),), links=(identity(bad),))
        wrong = node('beta', 'b')
        wrong_link = link('cross', identity(wrong), identity(a))
        assert check(graph(scope('alpha', [a, wrong], [wrong_link]))) == denied(
            'wrong_scope', nodes=(identity(wrong),), links=(identity(wrong_link),))
        assert check(graph(scope('empty', []), scope('alpha', [a], [bad])), allow_empty=True) == denied(
            'empty', scopes=('empty',))
        assert check(graph()) == denied('empty')
        assert check(graph(), allow_empty=True)['items'] == []
        assert check(graph(scope('alpha', [a], [bad]))) == denied('missing_end', links=(identity(bad),))


def seed(store, items, *, versions=None):
    database = store[0]
    versions = versions or {}
    with database.transaction():
        database.execute(copy_store.START_REPLACE)
        for idx, item in enumerate(items, start=1):
            version = versions.get(idx, int(item['version']))
            content = json.loads(item['item'])
            content[item['kind']]['version'] = str(version)
            database.execute("""
                INSERT INTO truss.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)
                VALUES(%s,%s,decode(%s,'hex'),true,%s,%s,%s,pg_current_xact_id(),%s::jsonb::text)
            """, (item['kind'], item['typeId'], item['keyBytes'], idx, 100 + idx if item['kind'] == 'link' else None,
                  version, wire(content).decode()))
        database.execute(copy_store.END_REPLACE)


def test_differences_with_stored_rows(store):
    a, b, c = node('alpha', 'a'), node('beta', 'b'), node('gamma', 'c')
    edge = link('l', identity(a), identity(b), kind=string('old'))
    with checker(store) as check:
        initial = check(graph(scope('alpha', [a], [edge]), scope('beta', [b]), scope('gamma', [c])))
    seed(store, initial['items'])
    before = copy_store.guarded_rows(store[0])
    new_edge = {**edge, 'values': {'kind': string('new')}}
    candidate = graph(scope('alpha', [a], [new_edge]), scope('beta', [b, node('beta', 'new')]))
    with checker(store) as check:
        assert check(candidate) == denied('unlisted_scope', scopes=('gamma',))
        answer = check(candidate, remove=('gamma', 'absent'))
    assert [(row['kind'], row['change'], row['version']) for row in answer['items']] == [
        ('node', 'unchanged', '1'), ('node', 'unchanged', '1'), ('node', 'created', '1'),
        ('link', 'changed', '2'), ('node', 'deleted', '2')]
    changed = answer['items'][3]
    assert json.loads(changed['item']) == {'link': {**new_edge, 'version': '2'}}
    assert (changed['objectId'], changed['edgeId']) == ('4', '104')
    assert json.loads(answer['items'][4]['item']) == {'deletedNode': identity(c)}
    with checker(store) as check:
        removed = check(graph(), remove=('gamma', 'alpha', 'beta'), allow_empty=True)
    assert {row['kind'] for row in removed['items']} == {'node', 'link'}
    assert all(row['change'] == 'deleted' for row in removed['items'])
    assert copy_store.guarded_rows(store[0]) == before


def test_multiplicity(database):
    model = copy_store.copy_model()
    model['modules'][0]['relationships'][0]['targetMultiplicity'] = {'min': 1, 'max': 1}
    store = configured_store(database, model)
    a, b, c = (node('alpha', name) for name in ('a', 'b', 'c'))
    edges = [link('l1', identity(a), identity(b)), link('l2', identity(a), identity(b)),
             link('l3', identity(c), identity(a))]
    with checker(store) as check:
        assert check(graph(scope('alpha', [a, b, c], edges))) == denied('multiplicity', nodes=(identity(a), identity(b)))


def test_refusal_is_capped(store):
    n = node('alpha', 'node')
    missing = [link(f'link-{i}', identity(n), ref('alpha', 'absent')) for i in range(101)]
    bad_nodes = [node('alpha', f'node-{i}', bad=string('x')) for i in range(60)]
    bad_links = [link(f'link-{i}', identity(n), identity(n), bad=string('x')) for i in range(60)]
    extra = node('alpha', 'extra', **{name: string('x') for name in ('z', 'e', 'd', 'c', 'b', 'a')})
    with checker(store) as check:
        assert check(graph(scope('alpha', [n], missing))) == denied(
            'missing_end', links=tuple(map(identity, missing[:100])), total=101)
        assert check(graph(scope('alpha', bad_nodes, bad_links))) == denied(
            'invalid', nodes=tuple({**identity(item), 'fields': ['bad']} for item in bad_nodes),
            links=tuple({**identity(item), 'fields': ['bad']} for item in bad_links[:40]), total=120)
        assert check(graph(scope('alpha', [extra]))) == denied(
            'invalid', nodes=({**identity(extra), 'fields': ['a', 'b', 'c', 'd', 'e']},))
        assert check(graph(scope('alpha', [n, n, n]))) == denied('duplicate', nodes=(identity(n),))


def test_largest_refusal(database):
    from base64 import encodebytes

    model = copy_store.copy_model()
    module = model['modules'][0]
    names = [chr(i) * 4096 for i in range(1, 6)]
    for index, name in enumerate(names):
        field_id = f'missing-{index}'
        module['elements'][0]['members'].append({'module': 'docs', 'element': field_id})
        module['elements'].append({'id': field_id, 'name': name, 'kind': 'field', 'scalarType': 'string',
                                   'nullability': 'required', 'cardinality': 'one', 'extensions': {}})
    store = configured_store(database, model)
    prefix = 'n' * 167400
    nodes = [node('alpha', prefix + f'{i:03d}') for i in range(100)]
    original = graph(scope('alpha', nodes))
    assert 16400000 < len(original) <= 16777216
    with checker(store) as check:
        result = check(original)
    assert result == denied('invalid', nodes=tuple({**identity(n), 'fields': names} for n in nodes))
    native_text = store[0].execute('SELECT %s::jsonb::text', (wire(result).decode(),)).fetchone()[0]
    assert len(encodebytes(native_text.encode()).replace(b'\n', b'\\n')) < 50331648


def test_item_limit(store):
    a, b = (node('alpha', end * 60000) for end in ('a', 'b'))
    initial_link = link('size', identity(a), identity(b), kind=string('old'))
    with checker(store) as check:
        initial = check(graph(scope('alpha', [a, b], [initial_link])))
    seed(store, initial['items'], versions={3: 9})

    edge = link('size', identity(a), identity(b), kind=string(''))
    def size(item):
        return store[0].execute('SELECT octet_length(convert_to(%s::jsonb::text,\'UTF8\'))',
                                (wire({'link': {**item, 'version': '10'}}).decode(),)).fetchone()[0]

    remaining = 1048576 - size(edge)
    edge['values']['kind'] = string('\\"' * (remaining // 4) + 'x' * (remaining % 4))
    assert size(edge) == 1048576
    with checker(store) as check:
        exact = check(graph(scope('alpha', [a, b], [edge])))
        planned = exact['items'][2]
        assert (planned['change'], planned['version'], len(planned['item'].encode())) == ('changed', '10', 1048576)
        edge['values']['kind']['text'] += 'x'
        assert check(graph(scope('alpha', [a, b], [edge]))) == denied('too_large', links=(identity(edge),))


def test_busy(store):
    database, owner, actor = store
    with database.transaction(), psycopg.connect(database.info.dsn, autocommit=True) as other:
        database.execute('SELECT pg_advisory_xact_lock(1953658227,1735549296)')
        with checker((other, owner, actor)) as check:
            other.execute("SET LOCAL statement_timeout='1s'")
            assert check(graph()) == denied('busy')


def test_refusal_leaves_transaction_usable(store):
    database = store[0]
    original = copy_store.guarded_rows(database)
    with checker(store) as check:
        assert check(graph()) == denied('empty')
        assert check(graph(scope('alpha', [node('alpha', 'a')])))['outcome'] == 'checked'
        assert database.execute('SELECT 42').fetchone() == (42,)
        assert copy_store.guarded_rows(database) == original
    assert copy_store.guarded_rows(database) == original


def test_second_replace_precedes_shape_validation(store):
    database = store[0]
    with database.transaction():
        database.execute(copy_store.START_REPLACE)
        database.execute(copy_store.END_REPLACE)
        with checker(store) as check:
            assert check(b'not JSON') == denied('second_replace')
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)


def test_closed_input_and_options(store):
    database = store[0]
    incomplete = graph({'name': 'alpha', 'nodes': []})
    bad_calls = [
        (b'{"scopes":[],"scopes":[],"interfaceVersion":"truss-graph-replace/0.1.0"}', wire({'remove': [], 'allowEmpty': True})),
        (incomplete, wire({'remove': [], 'allowEmpty': True})),
        (graph(scope('alpha', [{**node('alpha', 'a'), 'key': [7]}])), wire({'remove': [], 'allowEmpty': False})),
        (graph(), b'{"remove":[],"allowEmpty":true,"extra":0}'),
        (graph(), b'x' * 1048577),
    ]
    with checker(store):
        for body, options in bad_calls:
            with pytest.raises(psycopg.errors.InvalidParameterValue), database.transaction():
                database.execute('SELECT truss.runtime_graph_replace_check(%s,%s,%s::oid,%s,%s)',
                                 (body, options, store[2], *copy_store.release_args()))
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)


def test_equal_keys(database):
    model = copy_store.copy_model()
    module = model['modules'][0]
    record, _, field = module['elements'][:3]
    field.update(scalarType='decimal', facets={'precision': 8, 'scale': 2})
    component = {'module': 'docs', 'element': 'Document-index'}
    record['members'].append(component)
    record['keys'][0]['fields'].append(component)
    module['elements'].append({'id': 'Document-index', 'name': 'index', 'kind': 'field', 'scalarType': 'integer',
                               'nullability': 'required', 'cardinality': 'one', 'extensions': {}})
    store = configured_store(database, model)

    def keyed(decimal, integer):
        return {'type': NODE, 'key': [string('alpha'), {'kind': 'decimal', 'text': decimal},
                                     {'kind': 'integer', 'text': integer}], 'values': {}}

    first, equivalent = keyed('1.00', '0'), keyed('1.0', '-0')
    through = link('same-key', identity(equivalent), identity(equivalent))
    candidate = graph(scope('alpha', [equivalent], [through]))
    with checker(store) as check:
        initial = check(graph(scope('alpha', [first], [through])))
        assert json.loads(initial['items'][1]['item'])['link']['source'] == identity(first)
        assert check(graph(scope('alpha', [first, equivalent, keyed('1.000', '0')]))) == denied(
            'duplicate', nodes=(identity(first),))
    seed(store, initial['items'])

    def assert_first_spelling(plan, outcome):
        assert [(r['change'], r['version']) for r in plan['items']] == [(outcome, '1'), (outcome, '1')]
        assert [r['item'] for r in plan['items']] == [r['item'] for r in initial['items']]
        assert plan['items'][0]['props'] == initial['items'][0]['props']

    with checker(store) as check:
        assert_first_spelling(check(candidate), 'unchanged')
        deleted = check(graph(), remove=('alpha',), allow_empty=True)['items']
    assert {r['kind']: json.loads(r['item']) for r in deleted} == {
        'node': {'deletedNode': identity(first)}, 'link': {'deletedLink': identity(through)}}
    with database.transaction():
        database.execute(copy_store.START_REPLACE)
        for row in deleted:
            database.execute("""UPDATE truss.graph_copy_item
                SET live=false,object_id=NULL,edge_id=NULL,item=%s,version=%s,xid=pg_current_xact_id()
                WHERE kind=%s AND type_id=%s AND key_bytes=decode(%s,'hex')""",
                (row['item'], int(row['version']), row['kind'], row['typeId'], row['keyBytes']))
        database.execute(copy_store.END_REPLACE)
    with checker(store) as check:
        assert_first_spelling(check(candidate), 'created')

    # Preserve the generated hash while modifying the tuple in this disposable database.
    with database.transaction():
        database.execute('ALTER TABLE truss.graph_copy_item ALTER COLUMN key_sha256 DROP EXPRESSION')
        database.execute(copy_store.START_REPLACE)
        database.execute("UPDATE truss.graph_copy_item SET key_bytes='different'::bytea WHERE kind='node'")
        database.execute(copy_store.END_REPLACE)
    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='key hash collision'), checker(store) as check:
        check(candidate)


def test_check_time_for_300_nodes_and_1600_links(store):
    from time import perf_counter

    nodes = [node('alpha', str(i)) for i in range(300)]
    links = [link(str(i), identity(nodes[i % 300]), identity(nodes[(i + 1) % 300])) for i in range(1600)]
    original = graph(scope('alpha', nodes, links))
    with checker(store) as check:
        start = perf_counter()
        outcome = check(original)
        seconds = perf_counter() - start
    assert outcome['outcome'] == 'checked' and len(outcome['items']) == 1900
    print(f'Copy-store preflight for 300 nodes and 1,600 links: {seconds:.3f} s')


def test_authorize_before_parsing(store):
    database, owner, writer = store
    reader = database.execute('SELECT reader_role::regrole::oid FROM truss.module_access').fetchone()[0]
    with checker((database, owner, writer)) as check:
        with pytest.raises(psycopg.errors.InvalidParameterValue), database.transaction():
            check(b'\xff')
    with copy_store.login(database) as outsider:
        outsider_oid = outsider.execute('SELECT session_user::regrole::oid').fetchone()[0]
        for actor in (reader, outsider_oid):
            with pytest.raises(psycopg.Error) as error, checker((database, owner, actor)) as check:
                check(b'\xff')
            assert error.value.sqlstate == 'P1403'
