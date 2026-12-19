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
the session-level shared barrier before its REPEATABLE READ snapshot opens, an
open caller transaction without the barrier hold is refused, a nested caller
under the barrier keeps its own transaction intact, and the bulk-load audit
itself keeps working outside a load. The independent review follow-on adds the
three surfaces it found open: the custody entry point
``host_operations.run_operation_in_transaction`` passes the same gate; a
REPEATABLE READ snapshot pinned *before* the barrier grant refuses instead of
reading stale rows; and the nested shape authorizes (catalog-head read) before
the definer gate can disclose anything. Every test here fails when the gate is
removed from either ``host_operations`` surface.

Prerequisites follow the S1b gates -- cargo-built loader plus a qualified UMF
checkout (``TRUSS_BULK_DIFF_UMF_REPO`` / ``TRUSS_BULK_LOADER_UMF_ROOT``); missing
prerequisites fail unless ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out.
"""
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import errors, sql
from psycopg.pq import TransactionStatus

import test_graph_copy_store_native as store
from test_bulk_fast_control_native import other_connection, wait_until_blocked
from test_bulk_load_audit_native import (_LOADING_ROW, LOADED, _assert_reader_released,
                                         audit_catalog, audit_env, load_corpus, loaded)
from test_graph_copy_store_native import database, postgres  # noqa: F401 -- pytest fixtures
from truss._bulk_load_audit import (_page_or_refuse, require_idle_connection,
                                    release_input_from_installed_catalog)
from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_read_gate import hold_barrier, release_barrier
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
    completes whatever fits in one page; continuation pages stay a
    single-transaction property covered by the nested shape below."""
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
    """An open caller transaction whose snapshot could already have observed rows is
    refused rather than read ungated: the barrier had to be taken before it opened."""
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


def test_records_read_nested_caller_under_session_barrier(database, audit_env, audit_catalog):
    """A caller that took the session barrier at session scope *before* opening its
    own REPEATABLE READ transaction (``hold_barrier`` marks the hold so the gate
    can prove the ordering) is admitted inside that snapshot within a savepoint;
    the gate never settles or joins the caller's transaction. Loading refuses
    sanitized and leaves the caller's transaction usable; settlement restores
    reads."""
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with other_connection(database) as caller:
        hold_barrier(caller)
        try:
            with caller.transaction():
                caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                               prepare=False)
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(caller, 'records.read', {'release': release})
                _assert_sanitized(refused)
                # The savepoint kept the caller's transaction alive and un-aborted.
                assert caller.info.transaction_status == TransactionStatus.INTRANS
                assert caller.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone()[0] == 0
        finally:
            release_barrier(caller)
        require_idle_connection(caller)
        _assert_reader_released(database, caller)

    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    load_corpus(database, audit_env)
    with other_connection(database) as caller:
        hold_barrier(caller)
        try:
            with caller.transaction():
                caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                               prepare=False)
                # Pagination stays coherent inside the one caller transaction: every
                # continuation page sees the same pinned snapshot.
                seen = pages = 0
                continuation = None
                while True:
                    page, _wire = _read_one_page(caller, release, limit='1', continuation=continuation)
                    seen += len(page['records'])
                    pages += 1
                    continuation = page['continuation']
                    if continuation is None:
                        break
                assert pages >= len(LOADED) and seen == len(LOADED)
        finally:
            release_barrier(caller)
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


def test_records_read_in_transaction_surface_is_gated(database, audit_env, audit_catalog):
    """Review fix 1: the custody entry point is the same direct adapter path and
    passes the same gate -- ``run_operation_in_transaction`` refuses a durable
    loading generation with the sanitized busy refusal before custody is entered,
    and the caller's transaction survives the refusal."""
    release = release_input_from_installed_catalog()
    database.execute(_LOADING_ROW)
    with other_connection(database) as caller:
        hold_barrier(caller)
        try:
            with store.adopted(caller) as (assembly, tx):
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation_in_transaction(
                        assembly._host, tx, 'records.read', {'release': release})
                _assert_sanitized(refused)
            # The gate settled neither the caller's transaction nor the hold.
            assert caller.info.transaction_status == TransactionStatus.IDLE
        finally:
            release_barrier(caller)
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_snapshot_before_the_barrier_refuses(
        database, audit_env, audit_catalog, monkeypatch):
    """Review fix 2: a REPEATABLE READ snapshot pinned before the barrier grant
    cannot be made safe -- admission would run on the stale snapshot and could
    miss a durable loading generation -- so the call refuses instead of reading.
    The sanctioned recovery takes the barrier at session scope and opens a fresh
    transaction."""
    release = release_input_from_installed_catalog()

    def unexpected_execute(*args, **kwargs):
        pytest.fail('records.read reached a program statement behind a stale snapshot')

    with other_connection(database) as caller:
        with caller.transaction():
            caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ', prepare=False)
            # The snapshot pins here, before any generation exists.
            caller.execute('SELECT count(*) FROM truss.graph_copy_item')
            database.execute(_LOADING_ROW)
            # The hold lands only now -- inside the transaction, after its snapshot.
            caller.execute('SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)',
                           (1953658227, 1735549298))
            with monkeypatch.context() as patched:
                patched.setattr(host_operations, '_execute', unexpected_execute)
                with pytest.raises(BulkLoadRefused) as refused:
                    host_operations.run_operation(caller, 'records.read', {'release': release})
            assert refused.value.reason == 'BULK_READ_BARRIER_REQUIRED'
            # The savepoint kept the caller's transaction alive and un-aborted.
            assert caller.info.transaction_status == TransactionStatus.INTRANS
            caller.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                           (1953658227, 1735549298))
        require_idle_connection(caller)
        _assert_reader_released(database, caller)

    # Once the generation settles, the sanctioned recovery -- take the barrier at
    # session scope, then open a fresh REPEATABLE READ transaction -- reads clean.
    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    with other_connection(database) as caller:
        hold_barrier(caller)
        try:
            with caller.transaction():
                caller.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                               prepare=False)
                page, _wire = _read_one_page(caller, release)
                assert isinstance(page['records'], list)
        finally:
            release_barrier(caller)
        require_idle_connection(caller)
        _assert_reader_released(database, caller)


def test_records_read_nested_privilege_precedes_disclosure(database, audit_env, audit_catalog):
    """Review fix 3: the nested shape authorizes before it admits -- a caller that
    holds the barrier inside its own transaction but lacks the catalog-head read
    meets an ordinary permission error and never learns a load is running."""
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
                reader.execute('SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)',
                               (1953658227, 1735549298))
        finally:
            database.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() FROM {}')
                             .format(sql.Identifier(role)))