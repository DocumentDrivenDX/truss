# SPDX-License-Identifier: MIT OR Apache-2.0
"""The installed copy-store path through the Python host and Weft."""
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from time import monotonic, sleep

import psycopg
import pytest
from psycopg import sql

from truss import CatalogDocument, LocalPostgres, Ok
from truss.graph import EdgeType, GraphEdge, GraphInterface, GraphNotFound, NodeType, _cells, _release
from truss.graph_closure import GRAPH_ENTRY_ROUTINES, inspect_graph_closure
from truss.host_operations import run_operation, run_operation_in_transaction

import test_graph_copy_store_native as copy_store
from test_graph_closure_native import copy_weft  # pytest fixture
from test_graph_copy_store_native import database, postgres  # pytest fixtures
from test_graph_replace_check_native import LINK, NODE, link, node, ref, scope, string, wire


@pytest.fixture
def store(database, copy_weft):
    installed = copy_store.install_copy_store(database)
    reader, writer = copy_store.module_roles(database)
    return installed, reader, writer


def operation(connection, name, *, on_item=None, **data):
    with copy_store.adopted(connection) as (assembly, tx):
        result = run_operation_in_transaction(
            assembly._host, tx, name, {'release': _release(), **data}, on_item=on_item)
        assert isinstance(result, Ok), result
        return result.value


def replace(connection, *scopes, remove=(), allow_empty=False):
    outcome = operation(connection, 'graph.replace', scopes=scopes, options={'remove': remove, 'allowEmpty': allow_empty})
    assert outcome['outcome'] == 'ok', outcome
    return outcome['value']


def read_changes(connection, after=None):
    items = []
    outcome = operation(connection, 'graph.changes', after=after, on_item=items.append)
    assert outcome['outcome'] == 'ok', outcome
    answer = outcome['value']
    assert answer['kind'] == 'changes' and int(answer['items']) == len(items), answer
    return answer['position'], items


def test_item_at_limit_is_sent(database, store):
    """@covers CONTRACT-016-AC17"""
    _, reader_role, writer_role = store
    # The key cells exercise quoted characters on both ends as well as in a value.
    first, second = ('alpha', 'a\\' * 50), ('alpha', 'b"' * 50)
    edge = link('limit', ref(*first), ref(*second), kind=string(''))

    def item_text():
        return database.execute('SELECT %s::jsonb::text',
                                (wire({'link': {**edge, 'version': '1'}}).decode(),)).fetchone()[0]

    missing = (1 << 20) - len(item_text().encode())
    edge['values']['kind'] = string('\\"' * (missing // 4) + 'x' * (missing % 4))
    expected = item_text()
    assert len(expected.encode()) == 1 << 20
    with copy_store.login(database, writer_role) as writer:
        assert replace(writer, scope('alpha', [node(*first), node(*second)], [edge]))['created'] == '3'
    with copy_store.login(database, reader_role) as reader:
        _, items = read_changes(reader)
        assert json.loads(expected) in items
        raw = reader.execute('SELECT * FROM truss.person_graph_changes(NULL,%s,%s)',
                             copy_store.release_args()).fetchall()
        part, = [text for text, in raw if json.loads(text).get('items') == [json.loads(expected)]]
        assert part.split(',"items":[', 1)[1][:-2] == expected


def test_one_moment_and_inclusive_resume_with_replace(database, store):
    """@covers CONTRACT-016-AC15"""
    _, reader_role, writer_role = store
    with copy_store.login(database, writer_role) as writer, copy_store.login(database, reader_role) as reader:
        initial = [node('alpha', 'a'), node('alpha', 'b')]
        assert replace(writer, scope('alpha', initial))['created'] == '2'
        with psycopg.connect(database.info.dsn, autocommit=True) as gate, ThreadPoolExecutor(1) as pool:
            with gate.transaction():
                gate.execute('LOCK TABLE truss.graph_copy_item IN ACCESS EXCLUSIVE MODE')
                gate.execute(sql.SQL('SET LOCAL SESSION AUTHORIZATION {}').format(sql.Identifier(writer.info.user)))
                result = run_operation(gate, 'graph.replace', {
                    'release': _release(), 'scopes': [scope('alpha', initial[1:])],
                    'options': {'remove': [], 'allowEmpty': False},
                })
                assert result.get('value', {}).get('deleted') == '1', result
                xid = gate.execute('SELECT pg_current_xact_id()::text').fetchone()[0]
                # The bare Weft call avoids obtaining a snapshot during host adoption.
                def read_old():
                    old = []
                    with reader.transaction():
                        answer = run_operation(reader, 'graph.changes', {'release': _release(), 'after': None},
                                               on_item=old.append)
                    return answer, old

                pending = pool.submit(read_old)
                deadline = monotonic() + 8
                while not gate.execute('SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))',
                                       (reader.info.backend_pid,)).fetchone()[0]:
                    assert not pending.done() and monotonic() < deadline
                    sleep(0.01)
            answer, old = pending.result()
        assert answer['outcome'] == 'ok', answer
        assert sorted(item['node']['key'][1]['text'] for item in old) == ['a', 'b']
        prefix, boundary = answer['value']['position'].rsplit(':', 1)
        assert int(boundary) <= int(xid)
        deleted = [{'deletedNode': ref('alpha', 'a')}]
        assert read_changes(reader, answer['value']['position'])[1] == deleted
        assert read_changes(reader, f'{prefix}:{xid}')[1] == deleted


def test_link_replace_survives_server_crash(tmp_path, copy_weft):
    directory = tmp_path / 'link-crash'
    a, b = ('alpha', 'a'), ('alpha', 'b')
    data = scope('alpha', [node(*a), node(*b)], [link('one', ref(*a), ref(*b), kind=string('cites'))])
    with LocalPostgres(directory) as server:
        with psycopg.connect(server.info.connection_uri, autocommit=True, options='-c statement_timeout=10000') as admin:
            copy_store.install_copy_store(admin)
            reader, writer = copy_store.module_roles(admin)
            prefix = admin.execute("""SELECT 'truss-graph-copy/0.1:'||i.installation_id::text||':'||s.epoch::text
                FROM truss.graph_copy_state s CROSS JOIN truss.catalog_runtime_installation i""").fetchone()[0]
            admin.execute('CREATE ROLE crash_writer LOGIN')
            admin.execute(sql.SQL('GRANT {} TO crash_writer WITH SET FALSE').format(sql.Identifier(writer)))
            with psycopg.connect(admin.info.dsn, user='crash_writer', autocommit=True,
                                 options='-c statement_timeout=10000') as connection:
                connection.execute('SET synchronous_commit=off')
                with connection.transaction():
                    assert replace(connection, data)['created'] == '3'
                    assert connection.execute('SHOW synchronous_commit').fetchone() == ('on',)
                    xid = int(connection.execute('SELECT pg_current_xact_id()::text').fetchone()[0])
                # SIGQUIT to this test's postmaster, without a shutdown checkpoint.
                server._run('pg_ctl', '-D', str(directory), '-m', 'immediate', '-w', '-t', '60', 'stop')
    with LocalPostgres(directory) as server, psycopg.connect(
            server.info.connection_uri, autocommit=True, options='-c statement_timeout=10000') as admin:
        with copy_store.login(admin, reader) as connection:
            pos, items = read_changes(connection)
            assert pos == f'{prefix}:{xid + 1}'
            assert read_changes(connection, f'{prefix}:{xid}')[1] == items
            assert not read_changes(connection, pos)[1]
            assert {json.dumps(i, sort_keys=True) for i in items} == {
                json.dumps({kind: {**item, 'version': '1'}}, sort_keys=True)
                for kind, group in (('node', data['nodes']), ('link', data['links'])) for item in group
            }
            with copy_store.adopted(connection) as (assembly, tx):
                found = GraphInterface(assembly, documents=()).read_edge_by_key(
                    tx, edge_type=EdgeType(*LINK), key=('one',))
                assert isinstance(found, Ok) and isinstance(found.value, GraphEdge), found


def _identity(kind, item):
    return kind, wire([item['type'], item['key']])


def _apply_copy(items, previous=None):
    mirror = {} if previous is None else dict(previous)
    for sent in items:
        kind, item = next(iter(sent.items()))
        if kind in ('deletedNode', 'deletedLink'):
            mirror.pop(_identity('node' if kind == 'deletedNode' else 'link', item), None)
        else:
            mirror[_identity(kind, item)] = item
    return mirror


def _assert_readable_copy(connection, model, mirror, known):
    from truss.graph import _decoded_key

    def content(row, row_type):
        key = _cells(row.key)
        values = {name: _cells((value,))[0] for name, value in row.values}
        key_fields = ('id',) if isinstance(row, GraphEdge) else ('project', 'id', 'index')
        for field, expected in zip(key_fields, key, strict=True):
            if field in values:
                assert values.pop(field) == expected
        shared = {'type': row_type, 'key': key, 'version': str(row.version), 'values': values}
        if isinstance(row, GraphEdge):
            shared.update(source={'type': NODE, 'key': _cells(row.source.key)},
                          target={'type': NODE, 'key': _cells(row.target.key)})
        return shared

    with copy_store.adopted(connection) as (assembly, tx):
        api = GraphInterface(assembly, documents=(CatalogDocument('docs', 'r1', json.dumps(model).encode()),))
        for address, item in known.items():
            kind, _ = address
            key = _decoded_key(item['key'])
            if kind == 'node':
                assert item['type'] == NODE
                node_type = NodeType(*item['type'])
                read = api.read_object_by_key(tx, node_type=node_type, key=key)
            else:
                assert item['type'] == LINK
                read = api.read_edge_by_key(tx, edge_type=EdgeType(*item['type']), key=key)
            assert isinstance(read, Ok), read
            if address not in mirror:
                assert isinstance(read.value, GraphNotFound), read
            else:
                assert content(read.value, item['type']) == mirror[address]
                if kind == 'node':
                    page = api.list_incident_edges(tx, node_type=node_type, key=key, direction='both')
                    assert isinstance(page, Ok), page
                    adjacent = {key: edge for key, edge in mirror.items() if key[0] == 'link'
                                and any(edge[end] == {'type': item['type'], 'key': item['key']}
                                        for end in ('source', 'target'))}
                    assert {_identity('link', edge): edge for edge in
                            (content(found, LINK) for found in page.value.edges)} == adjacent


def test_whole_path(database, copy_weft):
    """@covers CONTRACT-016-AC14"""
    from test_graph_replace_native import composite_model

    model = composite_model()
    copy_store.install_copy_store(database, model)
    reader_role, writer_role = copy_store.module_roles(database)

    def node_key(name, index, decimal='1.0'):
        return {'type': NODE, 'key': [string(name), {'kind': 'decimal', 'text': decimal},
                                     {'kind': 'integer', 'text': str(index)}]}

    alpha = [{**node_key('alpha', i), 'values': {}} for i in range(10)]
    beta = {**node_key('beta', 0), 'values': {}}
    references = [node_key('alpha', i) for i in range(10)]
    moved = link('moved', references[0], node_key('beta', 0), kind=string('first'))
    returned = link('returned', references[1], references[2])
    refreshed = [{**item, 'values': {'title': string('fresh')}} for item in alpha]
    refreshed[0] = {**node_key('alpha', 0, '1.00'), 'values': refreshed[0]['values']}
    changed = {**moved, 'source': node_key('alpha', 0, '1.00'), 'values': {'kind': string('new')}}
    near = {**changed, 'target': references[3]}
    reduced = refreshed[:2] + refreshed[3:]
    respelled = {**refreshed[2], **node_key('alpha', 2, '1.00')}
    revived = {**returned, 'target': node_key('alpha', 2, '1.00')}

    other = scope('beta', [beta])
    phases = (
        ((scope('alpha', alpha, [moved, returned]), other), (), 'created', '13'),
        ((scope('alpha', refreshed, [moved, returned]), other), (), 'changed', '10'),
        ((scope('alpha', refreshed, [changed, returned]), other), (), 'changed', '1'),
        ((scope('alpha', refreshed, [near, returned]), other), (), 'changed', '1'),
        ((scope('alpha', refreshed, [near, returned]),), ('beta',), 'deleted', '1'),
        ((scope('alpha', reduced, [near]),), (), 'deleted', '2'),
        ((scope('alpha', [*reduced, respelled], [near, revived]),), (), 'created', '2'),
        ((scope('alpha', reduced, [near]),), (), 'deleted', '2'),
    )
    def key(kind, item):
        cells = tuple((cell['kind'], Decimal(cell['text']) if cell['kind'] in ('decimal', 'integer')
                       else cell['text']) for cell in item['key'])
        return kind, tuple(item['type']), cells

    position, mirror, known = None, {}, {}
    with copy_store.login(database, writer_role) as writer, copy_store.login(database, reader_role) as reader:
        for scopes, remove, count, total in phases:
            assert replace(writer, *scopes, remove=remove)[count] == total
            next_position, items = read_changes(reader, position)
            mirror = _apply_copy(items, mirror)
            expected = {key(kind, item) for submitted in scopes for kind in ('node', 'link')
                        for item in submitted[kind + 's']}
            assert {key(kind, item) for (kind, _), item in mirror.items()} == expected
            assert read_changes(reader, next_position) == (next_position, [])
            assert _apply_copy(read_changes(reader)[1]) == mirror
            known.update(mirror)
            assert all(item['key'][1]['text'] == '1.0' for (kind, _), item in mirror.items() if kind == 'node')
            assert all(item[end]['key'][1]['text'] == '1.0'
                       for (kind, _), item in mirror.items() if kind == 'link' for end in ('source', 'target'))
            _assert_readable_copy(reader, model, mirror, known)
            position = next_position


def test_new_routines_in_closure(database, store):
    installed, reader_role, writer_role = store
    a, b = ('alpha', 'a'), ('alpha', 'b')
    with copy_store.login(database, writer_role) as actor:
        database.execute(sql.SQL("ALTER ROLE {} SET track_functions='all'").format(sql.Identifier(actor.info.user)))
        with psycopg.connect(actor.info.dsn, autocommit=True) as writer:
            with writer.transaction():
                replace(writer, scope('alpha', [node(*a), node(*b)], [link('one', ref(*a), ref(*b))]))
                written = writer.execute("""SELECT funcid FROM pg_stat_xact_user_functions
                    WHERE schemaname='truss' AND calls>0""").fetchall()
            with writer.transaction():
                assert len(read_changes(writer)[1]) == 3
                observed = writer.execute("""SELECT funcid FROM pg_stat_xact_user_functions
                    WHERE schemaname='truss' AND calls>0""").fetchall() + written
            with database.transaction():
                database.execute('SET LOCAL search_path=pg_catalog,pg_temp')
                called = database.execute("""SELECT proname,pg_get_function_identity_arguments(oid)
                    FROM pg_proc WHERE oid=ANY(%s::oid[])""", ([oid for oid, in observed],)).fetchall()
                report = inspect_graph_closure(database, reader_roles=(reader_role,), writer_roles=(writer_role,),
                                               caller_roles=(writer.info.user,), registrar_role=installed.registrar_role)
    assert report.passed, report.problems
    assert report.entries == GRAPH_ENTRY_ROUTINES
    assert {'graph_replace', 'graph_changes', 'graph_changes_answer'} <= {name for name, _ in called}
    assert {f'{name}({arguments})' for name, arguments in called} <= set(report.routines)
    with database.transaction(force_rollback=True):
        database.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION truss.graph_reset_positions(text,text) FROM {}')
                         .format(sql.Identifier(installed.registrar_role)))
        denied = inspect_graph_closure(database, reader_roles=(reader_role,), writer_roles=(writer_role,),
                                       registrar_role=installed.registrar_role)
        assert any(problem.startswith('graph_reset_positions(') and 'lacks the release grant' in problem
                   for problem in denied.problems), denied.problems


def test_default_installation(database, store):
    from truss._migration_verify import verify_artifact
    from truss.graph_closure import _baseline
    from test_graph_replace_native import ordinary_store

    copy_installation, reader, writer = store
    with ordinary_store(database, copy_store.copy_model()) as ordinary:
        ordinary_reader, ordinary_writer = copy_store.module_roles(ordinary)
        for connection, read, write, registrar in (
            (database, reader, writer, copy_installation.registrar_role),
            (ordinary, ordinary_reader, ordinary_writer, ordinary.execute(
                'SELECT registrar_oid::regrole::text FROM truss.catalog_runtime_installation').fetchone()[0]),
        ):
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute('SET LOCAL search_path=pg_catalog,pg_temp')
                verify_artifact(cursor, _baseline())
                report = inspect_graph_closure(connection, reader_roles=(read,), writer_roles=(write,),
                                               registrar_role=registrar)
                assert report.passed, report.problems


def test_other_writers_after_replace(database, store):
    """@covers CONTRACT-016-AC19"""
    _, _, writer_role = store
    model = copy_store.copy_model()
    with copy_store.login(database, writer_role) as writer:
        assert replace(writer, scope('alpha', [node('alpha', 'a')]))['created'] == '1'
        before = copy_store.guarded_rows(database)
        copy_store.assert_other_write_paths_refuse(database, writer, writer_role, model, before)
        with writer.transaction():
            assert replace(writer, scope('alpha', [node('alpha', 'a', title=string('changed'))]))['changed'] == '1'
            copy_store.assert_other_write_paths_refuse(database, writer, writer_role, model, before)
        after = copy_store.guarded_rows(database)
        assert {table: rows for table, rows in after.items() if table not in ('object', 'graph_copy_item', 'graph_copy_state')} == {
            table: rows for table, rows in before.items() if table not in ('object', 'graph_copy_item', 'graph_copy_state')}
        assert database.execute('SELECT ver FROM truss.object').fetchall() == [(2,)]
