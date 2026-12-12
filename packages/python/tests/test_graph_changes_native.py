# SPDX-License-Identifier: MIT OR Apache-2.0
"""Copy-store changes at a single committed snapshot."""
import json
import os
import shutil
import signal
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from time import monotonic, sleep

import psycopg
import pytest
from psycopg import sql

from truss import LocalPostgres

from test_graph_copy_store_native import (
    END_REPLACE, START_REPLACE, database, install_copy_store, login, module_roles,
    nested_model, postgres, release_args,
)


@pytest.fixture
def reader(database):
    install_copy_store(database)
    with login(database, module_roles(database)[0]) as connection:
        yield connection


def changes(connection, after=None):
    rows = connection.execute('SELECT * FROM truss.person_graph_changes(%s,%s,%s)',
                              (after, *release_args()))
    return [json.loads(row) for row, in rows]


def test_not_ready(reader):
    assert changes(reader, 'bad') == [{'outcome': 'refused', 'reason': 'not_ready'}]


def write(db, *items):
    with db.transaction():
        db.execute(START_REPLACE)
        for key, item in items:
            db.execute("""INSERT INTO truss.graph_copy_item(kind,type_id,key_bytes,live,version,xid,item)
                VALUES('node',1,%s,%s,1,pg_current_xact_id(),%s)
                ON CONFLICT (kind,type_id,key_sha256) DO UPDATE
                SET live=excluded.live,xid=excluded.xid,item=excluded.item""",
                       (key.encode(), 'deletedNode' not in item, json.dumps(item, ensure_ascii=False)))
        db.execute(END_REPLACE)
        return db.execute('SELECT pg_current_xact_id()::text').fetchone()[0]


def test_one_moment(database, reader):
    """@covers CONTRACT-016-AC15"""
    write(database, ('a', {'node': 'old'}), ('b', {'node': 'kept'}))
    with ThreadPoolExecutor(1) as pool:
        with database.transaction():
            database.execute('LOCK TABLE truss.graph_copy_item IN ACCESS EXCLUSIVE MODE')
            xid = write(database, ('a', {'node': 'new'}))
            pending = pool.submit(changes, reader)
            deadline = monotonic() + 8
            while not database.execute('SELECT pg_backend_pid()=ANY(pg_blocking_pids(%s))',
                                       (reader.info.backend_pid,)).fetchone()[0]:
                assert not pending.done() and monotonic() < deadline
        part, end = pending.result()
    assert sorted(item['node'] for item in part['items']) == ['kept', 'old']
    assert end['position'].endswith(':' + xid)
    assert changes(reader, end['position'])[0]['items'] == [{'node': 'new'}]


def test_resume_includes_old_position(database, reader):
    write(database, ('a', {'node': 'old'}))
    with database.transaction():
        xid = write(database, ('a', {'deletedNode': 'a'}))
        position = changes(reader)[-1]['position']
        assert position.endswith(':' + xid)
    assert changes(reader, position)[0]['items'] == [{'deletedNode': 'a'}]


def test_late_writer(database, reader):
    write(database)
    with database.transaction(), psycopg.connect(database.info.dsn, autocommit=True) as younger:
        database.execute('SELECT pg_current_xact_id()')
        write(younger, ('a', {'node': 'young'}))
        position = changes(reader)[-1]['position']
        write(database, ('a', {'node': 'late'}), ('b', {'node': 'added'}))
    assert sorted(item['node'] for item in changes(reader, position)[0]['items']) == ['added', 'late']


def reset(database, installed):
    with login(database, installed.registrar_role) as registrar:
        registrar.execute('SELECT truss.person_graph_reset_positions(%s,%s)', release_args())


def start_over(detail):
    return [{'outcome': 'refused', 'reason': 'start_over', 'detail': detail}]


def test_start_over(database):
    installed = install_copy_store(database)
    write(database, ('a', {'node': 'a'}))
    with login(database, module_roles(database)[1]) as writer:
        position = changes(writer)[-1]['position']
        prefix, _ = position.rsplit(':', 1)
        for malformed in ('', 'bad', prefix + ':01', prefix + ':18446744073709551616'):
            assert changes(writer, malformed) == start_over('malformed')
        other = position.split(':')
        other[1] = '00000000-0000-0000-0000-000000000000'
        assert changes(writer, ':'.join(other)) == start_over('epoch')
        assert changes(writer, prefix + ':18446744073709551615') == start_over('future')
        reset(database, installed)
        assert changes(writer, position) == start_over('epoch')


def connect(pg):
    return psycopg.connect(pg.info.connection_uri, autocommit=True, options='-c statement_timeout=10000')


def test_crash_does_not_skip_reused_xid(tmp_path):
    """@covers CONTRACT-016-AC15"""
    with LocalPostgres(tmp_path / 'crash') as pg:
        with connect(pg) as db:
            install_copy_store(db)
            role, _ = module_roles(db)
            db.execute(sql.SQL('CREATE ROLE observer LOGIN IN ROLE {}').format(sql.Identifier(role)))
            assert db.execute("SELECT current_setting('fsync'),current_setting('synchronous_commit')").fetchone() == ('on', 'on')
            last = write(db)
            # These transactions take numbers without writing WAL.
            for _ in range(20):
                db.execute('SELECT pg_current_xact_id()')
            with psycopg.connect(db.info.dsn, user='observer', autocommit=True,
                                 options='-c truss.runtime_digest=' + release_args()[1]) as person:
                position = changes(person)[-1]['position']
                os.kill(person.info.backend_pid, signal.SIGKILL)
                with pytest.raises(psycopg.OperationalError):
                    db.execute('SELECT pg_sleep(10)')
        deadline = monotonic() + 10
        while psycopg.pq.PGconn.ping(pg.info.connection_uri.encode()) != psycopg.pq.Ping.OK:
            assert monotonic() < deadline
            sleep(0.05)
        with connect(pg) as db:
            write(db, ('a', {'node': 'new'}))
            for _ in range(20):
                db.execute('SELECT pg_current_xact_id()')
            with login(db, role) as person:
                assert changes(person, position)[0]['items'] == [{'node': 'new'}]
            assert position.endswith(':' + str(int(last) + 1))


def test_copied_store(tmp_path):
    """@covers CONTRACT-016-AC16"""
    original, copy = tmp_path / 'original', tmp_path / 'copy'
    with LocalPostgres(original) as pg, connect(pg) as db:
        installed = install_copy_store(db)
        role, _ = module_roles(db)
        write(db)
        with login(db, role) as person:
            position = changes(person)[-1]['position']
    shutil.copytree(original, copy)
    with LocalPostgres(copy) as pg, connect(pg) as db:
        reset(db, installed)
        assert int(write(db, ('a', {'node': 'a'}))) > int(position.split(':')[-1])
        with login(db, role) as person:
            assert changes(person, position) == start_over('epoch')
    with LocalPostgres(original) as pg, connect(pg) as db:
        with login(db, role) as person:
            assert changes(person, position)[0]['items'] == '0'


def test_own_writes_refused(reader):
    with pytest.raises(psycopg.errors.ActiveSqlTransaction), reader.transaction():
        reader.execute('SELECT pg_current_xact_id()')
        changes(reader)


def test_incomplete_read_grant_is_refused(database):
    install_copy_store(database, nested_model())
    docs, _ = module_roles(database)
    _, items = module_roles(database, 'items')
    write(database, ('a', {'node': 'a'}))
    with login(database, items) as partial:
        assert changes(partial, 'bad') == [{'outcome': 'refused', 'reason': 'authorization_denied'}]
    with login(database, docs) as person:
        assert changes(person) == [{'outcome': 'refused', 'reason': 'authorization_denied'}]
        database.execute(sql.SQL('GRANT {} TO {} WITH SET FALSE').format(sql.Identifier(items), sql.Identifier(docs)))
        assert changes(person)[0]['items'] == [{'node': 'a'}]


def test_read_only_transaction(database, reader):
    write(database, ('a', {'deletedNode': 'a'}))
    with reader.transaction():
        reader.execute('SET TRANSACTION READ ONLY')
        end, = changes(reader)
        assert end['items'] == end['parts'] == '0'


def test_parts(database, reader):
    large = {'node': 'é' * 131072}
    write(database, ('a', {'node': 'a'}), ('b', large), ('c', {'node': 'c'}))
    *parts, end = changes(reader)
    assert [p['part'] for p in parts] == [str(i + 1) for i in range(len(parts))]
    assert [large] in [p['items'] for p in parts]
    assert end['items'] == '3' and end['parts'] == str(len(parts))
    empty, = changes(reader, end['position'])
    assert empty['parts'] == empty['items'] == '0'


def test_answer_survives_install(database):
    install_copy_store(database)
    database.execute('SET search_path=pg_catalog,pg_temp')
    definition, = database.execute("""SELECT pg_get_functiondef(
        'truss.graph_changes_answer(text,oid)'::regprocedure)""").fetchone()
    baseline = files('truss').joinpath('_migrations', release_args()[1] + '.json')
    routines = json.loads(baseline.read_bytes())['inventory']['routines']
    assert 'truss.graph_copy_item' in definition
    assert ['graph_changes_answer', 'after_position text, person oid', definition] in routines
