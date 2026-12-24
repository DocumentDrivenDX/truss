# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016"""
import json
import re
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.pq import TransactionStatus

import test_graph_copy_store_native as store
from test_bulk_fast_control_native import other_connection, wait_until_blocked
from test_bulk_load_audit_native import (_LOADING_ROW, LOADED, _assert_reader_released,
                                         audit_catalog, audit_env, loaded)
from test_graph_copy_store_native import database, postgres  # noqa: F401 -- pytest fixtures
from truss._bulk_load_audit import (_page_or_refuse, require_idle_connection,
                                    release_input_from_installed_catalog)
from truss._bulk_load_catalog import BulkLoadRefused
from truss import host_operations


def _read_one_page(reader, release, *, limit='8', continuation=None):
    operation_input = {'release': release, 'limit': limit}
    if continuation is not None:
        operation_input['continuation'] = continuation
    return _page_or_refuse(host_operations.run_operation(reader, 'records.read', operation_input))


def _assert_sanitized(refusal):
    assert refusal.value.reason == 'BULK_READ_BUSY'
    assert refusal.value.sqlstate == '55P03'
    assert not re.search(r'\d', refusal.value.detail), refusal.value.detail
    assert refusal.value.__cause__ is None


def test_records_read_idle_takeover_reads_and_restores(database, audit_env, loaded):
    release = release_input_from_installed_catalog()
    with other_connection(database) as reader:
        assert reader.autocommit is True
        page, _wire = _read_one_page(reader, release)
        assert len(page['records']) == len(LOADED) and page['continuation'] is None
        require_idle_connection(reader)
        assert reader.autocommit is True
        _assert_reader_released(database, reader)

    with other_connection(database) as reader:
        reader.autocommit = False
        page, _wire = _read_one_page(reader, release)
        assert len(page['records']) == len(LOADED)
        assert reader.autocommit is False
        require_idle_connection(reader)
        _assert_reader_released(database, reader)


def test_records_read_loading_refuses_sanitized_before_any_statement(
        database, audit_env, audit_catalog, monkeypatch):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement during a loading generation')

    with other_connection(database) as reader:
        with monkeypatch.context() as patched:
            patched.setattr(host_operations, '_execute', unexpected_execute)
            with pytest.raises(BulkLoadRefused) as refused:
                host_operations.run_operation(reader, 'records.read', {'release': release})
        _assert_sanitized(refused)
        require_idle_connection(reader)
        _assert_reader_released(database, reader)

    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    page, _wire = _page_or_refuse(
        host_operations.run_operation(database, 'records.read', {'release': release}))
    assert isinstance(page['records'], list)
    _assert_reader_released(database, database)


def test_records_read_open_transaction_without_barrier_refuses(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    with other_connection(database) as caller:
        with pytest.raises(BulkLoadRefused) as refused:
            with caller.transaction():
                caller.execute('SELECT count(*) FROM truss.graph_copy_item')
                host_operations.run_operation(caller, 'records.read', {'release': release})
        assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_caller_transaction_refused_despite_ordered_hold(
        database, audit_env, audit_catalog, monkeypatch):
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement inside a caller transaction')

    with other_connection(database) as caller:
        caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                       (1953658227, 1735549298))
        try:
            with caller.transaction():
                caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                               prepare=False)
                caller.execute('SELECT count(*) FROM truss.graph_copy_item')
                with monkeypatch.context() as patched:
                    patched.setattr(host_operations, '_execute', unexpected_execute)
                    with pytest.raises(BulkLoadRefused) as refused:
                        host_operations.run_operation(caller, 'records.read', {'release': release})
                assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
                assert caller.info.transaction_status == TransactionStatus.INTRANS
        finally:
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_incomplete_gate_installation(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    for kind, name in (('TABLE', 'graph_bulk_load'),
                       ('FUNCTION', 'runtime_bulk_reader_admit()')):
        database.execute(f'ALTER {kind} truss.{name} RENAME TO missing_gate_part')
        try:
            with other_connection(database) as reader:
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(reader, 'records.read', {'release': release})
                assert refused.value.reason == 'BULK_READ_GATE_MISSING'
                require_idle_connection(reader)
                _assert_reader_released(database, reader)
        finally:
            original = name.removesuffix('()')
            suffix = '()' if kind == 'FUNCTION' else ''
            database.execute(f'ALTER {kind} truss.missing_gate_part{suffix} '
                             f'RENAME TO {original}')


def test_records_read_queued_behind_begin_observes_loading(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    with (other_connection(database) as owner, other_connection(database) as reader,
          ThreadPoolExecutor(max_workers=1) as pool):
        with owner.transaction():
            generation, = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()
            read = pool.submit(host_operations.run_operation, reader, 'records.read',
                               {'release': release})
            wait_until_blocked(database, reader.info.backend_pid, owner.info.backend_pid)
        try:
            with pytest.raises(BulkLoadRefused) as refused:
                read.result()
            _assert_sanitized(refused)
            require_idle_connection(reader)
            _assert_reader_released(database, reader)
        finally:
            owner.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))


def test_records_read_catalog_privilege_precedes_disclosure(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with store.login(database) as reader:
        role, = reader.execute('SELECT current_user').fetchone()
        database.execute(sql.SQL('GRANT EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() TO {}')
                         .format(sql.Identifier(role)))
        try:
            with pytest.raises(errors.InsufficientPrivilege,
                               match='permission denied for table schema_head'):
                host_operations.run_operation(reader, 'records.read', {'release': release})
            require_idle_connection(reader)
            _assert_reader_released(database, reader)
        finally:
            database.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() FROM {}')
                             .format(sql.Identifier(role)))


def test_pre_gate_records_read_keeps_implicit_transaction(database):
    program = {'obligations': ['text_results', 'operation_savepoint'],
               'statements': [{'sql': "SELECT 'legacy'::text", 'params': [], 'columns': 1}]}

    def compile_(_):
        return json.dumps({'program': program})

    def check(_, results):
        assert json.loads(results) == {'statements': [{'rows': [['legacy']]}]}
        return json.dumps({'outcome': 'ok'})

    with psycopg.connect(database.info.dsn) as caller:
        assert host_operations.run_operation(caller, 'records.read', pair=(compile_, check)) == {
            'outcome': 'ok'}
        assert caller.autocommit is False
        assert caller.info.transaction_status == TransactionStatus.INTRANS


def test_records_read_refuses_aborted_caller_transaction(database):
    def unexpected(*args):
        pytest.fail('records.read ran inside an aborted caller transaction')

    pair = (unexpected, unexpected)
    with other_connection(database) as caller:
        with store.adopted(caller) as (assembly, tx):
            with pytest.raises(errors.DivisionByZero):
                caller.execute('SELECT 1 / 0')
            with pytest.raises(BulkLoadRefused, match='BULK_READ_BARRIER_REQUIRED'):
                host_operations.run_operation(caller, 'records.read', pair=pair)
            with pytest.raises(BulkLoadRefused, match='BULK_READ_BARRIER_REQUIRED'):
                host_operations.run_operation_in_transaction(
                    assembly._host, tx, 'records.read', pair=pair)
            assert caller.info.transaction_status == TransactionStatus.INERROR
        assert caller.info.transaction_status == TransactionStatus.IDLE


def test_records_read_in_transaction_surface_is_gated(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with other_connection(database) as caller:
        caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                       (1953658227, 1735549298))
        try:
            with store.adopted(caller) as (assembly, tx):
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation_in_transaction(
                        assembly._host, tx, 'records.read', {'release': release})
                assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
                assert not re.search(r'\d', refused.value.detail), refused.value.detail
                assert refused.value.__cause__ is None
            assert caller.info.transaction_status == TransactionStatus.IDLE
        finally:
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_forged_marker_changes_nothing(
        database, audit_env, audit_catalog, monkeypatch):
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement behind a forged marker')

    with other_connection(database) as caller:
        with caller.transaction():
            caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ', prepare=False)
            caller.execute('SELECT count(*) FROM truss.graph_copy_item')
            caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                           (1953658227, 1735549298))
            caller.execute("SELECT set_config('truss.records_read_barrier', 'held', false)")
            forged, = caller.execute("SELECT current_setting('truss.records_read_barrier')").fetchone()
            assert forged == 'held'
            with monkeypatch.context() as patched:
                patched.setattr(host_operations, '_execute', unexpected_execute)
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(caller, 'records.read', {'release': release})
            assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
            assert caller.info.transaction_status == TransactionStatus.INTRANS
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)

    with psycopg.connect(database.info.dsn, autocommit=True,
                         options='-c statement_timeout=10000 '
                                 '-c truss.records_read_barrier=held') as forged_conn:
        forged, = forged_conn.execute(
            "SELECT current_setting('truss.records_read_barrier')").fetchone()
        assert forged == 'held'
        with forged_conn.transaction():
            with monkeypatch.context() as patched:
                patched.setattr(host_operations, '_execute', unexpected_execute)
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(forged_conn, 'records.read',
                                                  {'release': release})
            assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
        require_idle_connection(forged_conn)
        _assert_reader_released(database, forged_conn)


def test_records_read_nested_privilege_precedes_disclosure(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with store.login(database) as reader:
        role, = reader.execute('SELECT current_user').fetchone()
        database.execute(sql.SQL('GRANT EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() TO {}')
                         .format(sql.Identifier(role)))
        try:
            with reader.transaction():
                reader.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ', prepare=False)
                reader.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                               (1953658227, 1735549298))
                with pytest.raises(errors.InsufficientPrivilege,
                                   match='permission denied for table schema_head'):
                    host_operations.run_operation(reader, 'records.read', {'release': release})
                assert reader.info.transaction_status == TransactionStatus.INTRANS
                database.execute(sql.SQL('GRANT SELECT ON TABLE truss.schema_head TO {}')
                                 .format(sql.Identifier(role)))
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(reader, 'records.read', {'release': release})
                assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
                assert reader.info.transaction_status == TransactionStatus.INTRANS
                reader.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                               (1953658227, 1735549298))
        finally:
            database.execute(sql.SQL('REVOKE SELECT ON TABLE truss.schema_head FROM {}')
                             .format(sql.Identifier(role)))
            database.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() FROM {}')
                             .format(sql.Identifier(role)))

def test_public_surfaces_reject_the_audit_keyword(database, audit_env, audit_catalog,
                                                 monkeypatch):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with pytest.raises(TypeError):
        host_operations.run_operation(None, 'records.read', {'release': release},
                                      _audit_channel=True)
    with pytest.raises(TypeError):
        host_operations.run_operation_in_transaction(None, None, 'records.read',
                                                     {'release': release}, _audit_channel=True)
    forged = {'release': release, '_audit_channel': True}
    with other_connection(database) as conn:
        with conn.transaction():
            with pytest.raises(BulkLoadRefused) as refused:
                host_operations.run_operation(conn, 'records.read', forged)
            assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
            assert conn.info.transaction_status == TransactionStatus.INTRANS
        require_idle_connection(conn)


def test_private_entry_admission_refuses_a_visible_loading(database, audit_env, audit_catalog,
                                                           monkeypatch):
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement behind a visible loading generation')

    with other_connection(database) as conn:
        conn.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                     (1953658227, 1735549298))
        acquired = True
        try:
            with conn.transaction():
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
                with monkeypatch.context() as patched:
                    patched.setattr(host_operations, '_execute', unexpected_execute)
                    with pytest.raises(BulkLoadRefused) as refused:
                        host_operations._audit_records_read(conn, {'release': release})
                _assert_sanitized(refused)
                assert refused.value.reason == 'BULK_READ_BUSY'
                assert refused.value.sqlstate == '55P03'
                assert conn.info.transaction_status == TransactionStatus.INTRANS
            conn.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                         (1953658227, 1735549298))
            acquired = False
        finally:
            if acquired:
                conn.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                             (1953658227, 1735549298))
        require_idle_connection(conn)


def test_private_entry_enforces_its_preconditions(database, audit_env, audit_catalog, loaded,
                                                  monkeypatch):
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        raise AssertionError('the program ran outside the admitted snapshot')

    with other_connection(database) as conn:
        with pytest.raises(ValueError, match='only inside an open snapshot'):
            with monkeypatch.context() as patched:
                patched.setattr(host_operations, '_execute', unexpected_execute)
                host_operations._audit_records_read(conn, {'release': release})
        with conn.transaction():
            conn.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                         (1953658227, 1735549298))
            try:
                with pytest.raises(ValueError, match='repeatable read and read only'):
                    host_operations._audit_records_read(conn, {'release': release})
            finally:
                conn.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                             (1953658227, 1735549298))
        require_idle_connection(conn)

    with store.login(database) as reader:
        role, = reader.execute('SELECT current_user').fetchone()
        with reader.transaction():
            reader.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
            with pytest.raises(errors.InsufficientPrivilege,
                               match='permission denied for table schema_head'):
                host_operations._audit_records_read(reader, {'release': release})
            assert reader.info.transaction_status == TransactionStatus.INTRANS

    with other_connection(database) as conn:
        conn.autocommit = True
        conn.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                     (1953658227, 1735549298))
        acquired = True
        try:
            with conn.transaction():
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
                outcome = host_operations._audit_records_read(
                    conn, {'release': release, 'limit': '8'})
                page, raw = _page_or_refuse(outcome)
                assert raw, outcome
            conn.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                         (1953658227, 1735549298))
            acquired = False
        finally:
            if acquired:
                conn.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                             (1953658227, 1735549298))
        _assert_reader_released(database, conn)
