# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 post-F3v follow-on: the bulk-load reader gate on the direct
``records.read`` adapter surface (``host_operations.run_operation(connection,
'records.read', ...)``) on a private native cluster (PostgreSQL over a Unix
socket, TCP disabled).

The F3a gate closed every routine-backed path; the remaining supported
non-routine path named by CONTRACT-016 reads the fast-load write surface through
Weft's ``records.read`` program. These tests qualify that surface behind
:mod:`truss._bulk_read_gate`: a durable loading generation refuses with
``BULK_READ_BUSY`` (SQLSTATE 55P03) after authorization and before any program
statement runs, the refusal discloses no generation number, an idle caller takes
the session-level shared barrier before its REPEATABLE READ snapshot opens, and
the bulk-load audit itself keeps working outside a load.

The independent-review follow-on added marker-based proof of barrier ordering;
the re-review showed that any SQL-settable state is forgeable by the session
owner -- a GUC set by SQL or even by the startup packet, a hold visible only in
``pg_locks`` -- so the gate consults none of it. Every caller-opened transaction
now refuses ``records.read`` with ``BULK_READ_BARRIER_REQUIRED`` after the
catalog-head privilege read, on both host surfaces; the sole in-transaction
caller is the bulk-load audit, which takes the session barrier itself before
opening its transaction and proceeds through the private module-level function
``host_operations._audit_records_read``, whose gate helper re-applies catalog-head
authorization and reader admission inside that snapshot and refuses every other
connection shape. The tests below prove
a forged marker changes nothing, caller transactions refuse even under a
provably ordered hold, authorization precedes the refusal, and no path leaves a
hold behind. Every test here fails when the gate is removed from either
``host_operations`` surface.

Prerequisites follow the S1b gates -- cargo-built loader plus a qualified UMF
checkout (``TRUSS_BULK_DIFF_UMF_REPO`` / ``TRUSS_BULK_LOADER_UMF_ROOT``); missing
prerequisites fail unless ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out.
"""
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
    """One gated ``records.read`` call; parses the page like the audit does."""
    operation_input = {'release': release, 'limit': limit}
    if continuation is not None:
        operation_input['continuation'] = continuation
    return _page_or_refuse(host_operations.run_operation(reader, 'records.read', operation_input))


def _assert_sanitized(refusal):
    """The busy refusal names no generation and chains no server error."""
    assert refusal.value.reason == 'BULK_READ_BUSY'
    assert refusal.value.sqlstate == '55P03'
    assert not re.search(r'\d', refusal.value.detail), refusal.value.detail
    assert refusal.value.__cause__ is None


def test_records_read_idle_takeover_reads_and_restores(database, audit_env, loaded):
    """An idle caller -- with either autocommit setting -- owns the whole gated
    sequence: barrier before the REPEATABLE READ snapshot, admission inside it,
    committed read, restored autocommit and a released barrier. A single call
    completes whatever fits in one page; continuation pages belong to the
    bulk-load audit's own transaction."""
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
        # The takeover restores the caller's autocommit setting and leaves nothing held.
        assert reader.autocommit is False
        require_idle_connection(reader)
        _assert_reader_released(database, reader)


def test_records_read_loading_refuses_sanitized_before_any_statement(
        database, audit_env, audit_catalog, monkeypatch):
    """A durable loading generation refuses the direct surface with the named reason
    and SQLSTATE, leaking no generation number, before any program statement runs."""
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
        # The failed call left no barrier hold and the session stays usable.
        require_idle_connection(reader)
        _assert_reader_released(database, reader)

    # Once the generation settles, the unchanged store reads clean again.
    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    page, _wire = _page_or_refuse(
        host_operations.run_operation(database, 'records.read', {'release': release}))
    assert isinstance(page['records'], list)
    _assert_reader_released(database, database)


def test_records_read_open_transaction_without_barrier_refuses(database, audit_env, audit_catalog):
    """An open caller transaction with no barrier hold is refused rather than read
    ungated: the bare shape reaches the gate's catalog-head privilege read and then
    the named ``BULK_READ_BARRIER_REQUIRED`` refusal; on this shape the exception
    escapes the caller's transaction block, so the rollback takes nothing from it
    and leaves no hold behind."""
    release = release_input_from_installed_catalog()
    with other_connection(database) as caller:
        with pytest.raises(BulkLoadRefused) as refused:
            with caller.transaction():
                caller.execute('SELECT count(*) FROM truss.graph_copy_item')
                host_operations.run_operation(caller, 'records.read', {'release': release})
        assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
        # The refusal rolled the caller's transaction back and took nothing from it.
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_caller_transaction_refused_despite_ordered_hold(
        database, audit_env, audit_catalog, monkeypatch):
    """A caller-opened transaction refuses even when its ordering is provable: the
    session hold was taken *before* this REPEATABLE READ snapshot pinned, yet the
    gate still refuses, because only the audit's transaction shape may read inside
    a caller-owned transaction. The refusal reaches no program statement, runs
    inside a savepoint that keeps the caller's transaction intact, and leaves no
    hold behind."""
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement inside a caller transaction')

    with other_connection(database) as caller:
        # Session-scope hold taken before any transaction -- exactly the order the
        # old marker machinery demanded -- and it changes nothing.
        caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                       (1953658227, 1735549298))
        try:
            with caller.transaction():
                caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                               prepare=False)
                caller.execute('SELECT count(*) FROM truss.graph_copy_item')  # pins the snapshot
                with monkeypatch.context() as patched:
                    patched.setattr(host_operations, '_execute', unexpected_execute)
                    with pytest.raises(BulkLoadRefused) as refused:
                        host_operations.run_operation(caller, 'records.read', {'release': release})
                assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
                # The savepoint kept the caller's transaction alive and un-aborted.
                assert caller.info.transaction_status == TransactionStatus.INTRANS
        finally:
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_incomplete_gate_installation(database, audit_env, audit_catalog):
    """A store carrying only one of the two gate halves refuses instead of falling
    back to ungated reads."""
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
    """Ordering against a real generation: a direct read queued on the barrier behind
    ``begin`` observes the durable loading state and refuses sanitized once the
    generation commits; the refused caller never learns the generation number."""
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
    """The caller's own catalog-head privilege check runs before the definer gate can
    disclose anything: a permission error stays an ordinary catalog error and leaks no
    generation detail, holding no barrier afterwards."""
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
    # A database without either gate half still runs the program's own savepoint
    # on the implicit transaction a non-autocommit caller used before the gate.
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
    """The custody entry point adopts a caller-opened transaction, so
    ``run_operation_in_transaction`` always refuses ``records.read`` with
    ``BULK_READ_BARRIER_REQUIRED`` after the catalog-head privilege read -- even
    during a loading generation and even with the session barrier held -- and
    settles neither the caller's transaction nor any hold."""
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
            # Exiting the adopted scope settled the caller's transaction normally;
            # the gate itself touched neither transaction nor hold.
            assert caller.info.transaction_status == TransactionStatus.IDLE
        finally:
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_forged_marker_changes_nothing(
        database, audit_env, audit_catalog, monkeypatch):
    """Re-review follow-on: ``truss.records_read_barrier`` carries no meaning for
    the gate. A forged setting -- by SQL inside a transaction that also takes the
    shared barrier after its snapshot pinned, or by the startup packet at backend
    start -- reads back as set and changes nothing: every caller-opened
    transaction still refuses after authorization, reaches no program statement,
    and no path leaves a hold behind."""
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement behind a forged marker')

    # Vector 1: the SQL-set GUC plus an in-transaction hold, all landing after the
    # transaction's snapshot pinned.
    with other_connection(database) as caller:
        with caller.transaction():
            caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ', prepare=False)
            caller.execute('SELECT count(*) FROM truss.graph_copy_item')
            caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                           (1953658227, 1735549298))
            caller.execute("SELECT set_config('truss.records_read_barrier', 'held', false)")
            forged, = caller.execute("SELECT current_setting('truss.records_read_barrier')").fetchone()
            assert forged == 'held'  # the state really is set -- and worthless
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

    # Vector 2: the startup-packet option sets the custom GUC at backend start,
    # before anything could hold the barrier.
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
    """Authorization precedes the refusal: a caller that holds the barrier inside
    its own transaction but lacks the catalog-head read meets an ordinary
    permission error and never learns a load is running; once the catalog-head
    privilege exists, the same call proceeds past authorization to the named
    ``BULK_READ_BARRIER_REQUIRED`` refusal."""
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
                # The savepoint rolled back; the caller's transaction survives.
                assert reader.info.transaction_status == TransactionStatus.INTRANS
                # With the catalog-head read granted, authorization passes and the
                # refusal -- and only the refusal -- follows.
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
    """The public signatures carry no channel keyword: passing ``_audit_channel`` to
    either surface is a TypeError at call binding, and the same name inside the
    operation input stays data -- a payload key cannot buy its way past the gate."""
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with pytest.raises(TypeError):
        host_operations.run_operation(None, 'records.read', {'release': release},
                                      _audit_channel=True)
    with pytest.raises(TypeError):
        host_operations.run_operation_in_transaction(None, None, 'records.read',
                                                     {'release': release}, _audit_channel=True)
    # A same-named key in the Weft input is ordinary payload: it reaches the gate's
    # authorization step and refuses like any other caller-opened transaction.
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
    """The private entry point's admission is load-bearing: when the snapshot it runs
    in can see a durable loading generation, ``_audit_records_read`` refuses with the
    sanitized busy refusal and reaches no program statement -- so removing the
    admission call from ``admit_open_snapshot`` fails this test. This proves
    admission runs; it does not claim to detect a snapshot pinned before the load
    committed, which is outside the gate's guarantee (CONTRACT-016)."""
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement behind a visible loading generation')

    with other_connection(database) as conn:
        # The audit's shape: session barrier first, then the REPEATABLE READ READ
        # ONLY snapshot, then the private entry inside it.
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
                # The savepoint rolled the admit lock back; the caller's transaction
                # survives the refusal.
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
    """The private audit entry point enforces the shape instead of trusting a flag:
    an idle connection or a transaction that is not REPEATABLE READ READ ONLY fails
    before anything runs; inside the audit's own snapshot shape a privilege-limited
    role meets the ordinary catalog-head permission error, and a fully privileged
    caller reads exactly one clean page under the session barrier."""
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        raise AssertionError('the program ran outside the admitted snapshot')

    # An idle connection is the gated public surface's job, never this entry point's.
    with other_connection(database) as conn:
        with pytest.raises(ValueError, match='only inside an open snapshot'):
            with monkeypatch.context() as patched:
                patched.setattr(host_operations, '_execute', unexpected_execute)
                host_operations._audit_records_read(conn, {'release': release})
        # Open, but not read-only: still refused before any statement runs.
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

    # Authorization still applies on the private path: a login role without the
    # catalog-head read meets an ordinary permission error inside the savepoint.
    with store.login(database) as reader:
        role, = reader.execute('SELECT current_user').fetchone()
        with reader.transaction():
            reader.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
            with pytest.raises(errors.InsufficientPrivilege,
                               match='permission denied for table schema_head'):
                host_operations._audit_records_read(reader, {'release': release})
            assert reader.info.transaction_status == TransactionStatus.INTRANS

    # The audit's own shape proceeds: session barrier taken first, then the
    # REPEATABLE READ READ ONLY snapshot, and one clean page from the loaded store.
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
