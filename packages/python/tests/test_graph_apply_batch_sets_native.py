# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 set-based batch writes against one-at-a-time writes and refusals."""
from contextlib import contextmanager
from uuid import uuid4

import psycopg
from psycopg import sql

import test_graph_copy_store_native as store
from test_graph_apply_batch_native import apply, batch, counts, link_ref
from test_graph_closure_native import copy_weft
from test_graph_copy_store_native import database, postgres
from test_graph_replace_check_native import link, node, ref, string, wire
from test_graph_replace_native import roles

NODES = 1000
CONNECTED = 700


def name(i):
    return f'n{i:04d}'


def source_node(i):
    return ref('alpha', name(i))


def edge(i, target=None):
    return link(f'l{i:04d}', source_node(i % CONNECTED),
                source_node((i * 7 + 1) % CONNECTED if target is None else target), kind=string('cites'))


def digest(connection):
    return connection.execute("""SELECT count(*),md5(string_agg(kind||':'||version||':'||item,E'\\n' ORDER BY kind,item))
                                 FROM truss.graph_copy_item""").fetchone()


@contextmanager
def second_database(postgres):
    name = 'copy_' + uuid4().hex[:16]
    with psycopg.connect(postgres, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(postgres, dbname=name, autocommit=True, options='-c statement_timeout=10000') as connection:
                yield connection
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def first_batch():
    return dict(puts=[node('alpha', name(i), title=string(f'title {i}')) for i in range(NODES)],
                links=[edge(i) for i in range(1048)])


def second_batch():
    return dict(
        puts=[node('alpha', name(i), title=string(f'changed {i}')) for i in range(500)]
        + [node('alpha', name(NODES + i), title=string(f'new {i}')) for i in range(100)],
        links=[edge(i, target=(i + 2) % CONNECTED) for i in range(200, 600)]
        + [link(f'm{i:04d}', source_node(NODES + i % 100), source_node(i % CONNECTED)) for i in range(548)],
        unlink=[link_ref(f'l{i:04d}') for i in range(200)],
        deletes=[source_node(i) for i in range(CONNECTED, NODES)])


def singletons(operations):
    for field, entries in operations.items():
        for entry in entries:
            yield {field: [entry]}


def test_maximum_batch_stores_what_one_at_a_time_stores(database, postgres, roles):
    first, second = first_batch(), second_batch()
    assert len(first['puts']) + len(first['links']) == 2048
    assert sum(len(v) for v in second.values()) == 2048
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(**first)) == counts(created=2048)
        assert apply(writer, batch(**second)) == counts(created=648, changed=900, deleted=500)
        big = digest(database)
        assert big[0] == 2048 + 648
        assert apply(writer, batch(**second)) == counts(unchanged=2048)
        assert digest(database) == big
    with second_database(postgres) as other:
        store.install_copy_store(other)
        other_roles = store.module_roles(other)
        with store.login(other, other_roles[1]) as writer:
            for field in ('puts', 'links'):
                for start in range(0, len(first[field]), 100):
                    part = first[field][start:start + 100]
                    assert apply(writer, batch(**{field: part})) == counts(created=len(part))
            tally = {'created': 0, 'changed': 0, 'deleted': 0}
            for request in singletons({k: second[k] for k in ('puts', 'unlink', 'links', 'deletes')}):
                result = apply(writer, batch(**request))
                for key in tally:
                    tally[key] += int(result[key])
            assert tally == {'created': 648, 'changed': 900, 'deleted': 500}
        assert digest(other) == big


def test_a_bad_item_in_the_middle_names_it_and_writes_nothing(database, roles):
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[node('alpha', name(i)) for i in range(4)])) == counts(created=4)
        before = store.guarded_rows(database)
        puts = [node('alpha', name(10 + i), title=string('x')) for i in range(60)]
        puts[30] = node('alpha', name(40), nope=string('x'))
        links = [link(f'k{i}', source_node(i % 4), source_node((i + 1) % 4)) for i in range(40)]
        refused = apply(writer, batch(puts=puts, links=links))
        assert refused == {'outcome': 'refused', 'reason': 'invalid', 'truncated': False,
                           'diagnostics': [{'array': 'putNodes', 'index': 30, 'fields': ['nope']}]}
        links[20] = link('k20', source_node(0), source_node(900))
        refused = apply(writer, batch(puts=puts[:30], links=links))
        assert refused == {'outcome': 'refused', 'reason': 'missing_end', 'truncated': False,
                           'diagnostics': [{'array': 'putLinks', 'index': 20, 'fields': ['target']}]}
        puts[30] = node('alpha', name(40), title=string('🦆'))
        stored = database.execute('SELECT %s::jsonb::text', (wire({'node': {**puts[30], 'version': '1'}}).decode(),)).fetchone()[0]
        puts[30]['values']['title']['text'] += 'x' * (1048577 - len(stored.encode()))
        links[20] = link('k20', source_node(0), source_node(1))
        refused = apply(writer, batch(puts=puts, links=links))
        assert refused == {'outcome': 'refused', 'reason': 'too_large', 'truncated': False,
                           'diagnostics': [{'array': 'putNodes', 'index': 30}]}
        assert store.guarded_rows(database) == before
        assert apply(writer, batch(puts=puts[:30], links=links)) == counts(created=70)


def test_duplicate_keys_in_a_batch_are_refused_without_writes(database, roles):
    with store.login(database, roles[1]) as writer:
        assert apply(writer, batch(puts=[node('alpha', name(i)) for i in range(4)])) == counts(created=4)
        before = store.guarded_rows(database)
        puts = [node('alpha', name(10 + i)) for i in range(50)]
        puts[44] = puts[5]
        refused = apply(writer, batch(puts=puts, deletes=[source_node(1)], unlink=[link_ref('gone')]))
        assert refused == {'outcome': 'refused', 'reason': 'duplicate', 'truncated': False,
                           'diagnostics': [{'array': 'putNodes', 'index': 5}, {'array': 'putNodes', 'index': 44}]}
        refused = apply(writer, batch(puts=puts[:10] + [node('alpha', name(1))], deletes=[source_node(1)]))
        assert [d['array'] for d in refused['diagnostics']] == ['putNodes', 'deleteNodes']
        twin = link('same', source_node(0), source_node(1))
        refused = apply(writer, batch(links=[twin, link('same', source_node(1), source_node(2))], unlink=[link_ref('same')]))
        assert refused['reason'] == 'duplicate' and len(refused['diagnostics']) == 3
        assert store.guarded_rows(database) == before


def test_a_batch_at_the_request_size_limit_is_applied(database, roles):
    puts = [node('alpha', name(i), title=string('t' * 860)) for i in range(2048)]
    body = batch(puts=puts)
    assert 2000000 < len(body) <= 2097152
    with store.login(database, roles[1]) as writer:
        assert apply(writer, body) == counts(created=2048)
        assert apply(writer, body) == counts(unchanged=2048)
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2048,)
