# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native tests for the F2 fast-load controls (ADR-014 Part A2 fast mode).

Covers runtime_graph_bulk_begin/_end/_abort plus their common guard helpers:
atomic begin under rollback, the generation fence and liveness refusals, the
session-wide writer lock held across the begin commit, owner-private controls
with no grants to existing module roles, reserved publishing xid proven through
the committed feed boundary, exact server-side surface restore on end and
abort, item/xid agreement, orphan takeover recovery, and the F2r crash-recovery
slice: the transaction worker barrier drain before takeover rebuilds, stale
lease and reused-connection refusal against settled generations, and the shared
ordinary-writer fence over durable loading state.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
import json
from time import monotonic, sleep

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from truss import ActionBinding, ActionRefusal, ActionWireError, SchemaBinding, TrussActionTransport

from test_graph_apply_batch_native import apply, batch
from test_graph_copy_store_native import database, install, install_copy_store, login, module_roles, postgres, release_args
from test_graph_replace_check_native import graph, node, scope
from test_graph_replace_native import replace
from test_bulk_load_driver_native import segments_for, surface_shape
from test_bulk_load_process_native import loader_binary  # noqa: F401 -- builds the crate; skips without it
from truss._bulk_load_catalog import LoaderBinding, loader_context, read_bulk_catalog
from truss._bulk_load_driver import load_single_transaction
from truss._bulk_load_process import pinned_umf_revision

WRITER_LOCK_KEY = '(1953658227, 1735549296)'
OWNER_LOCK_KEY = '(1953658227, 1735549297)'
BARRIER_LOCK_KEY = '(1953658227, 1735549298)'
FAST_CONTROLS = ['runtime_graph_bulk_abort', 'runtime_graph_bulk_begin', 'runtime_graph_bulk_end']
FAST_ROUTINES = {
    'runtime_bulk_guard': '',
    'runtime_bulk_lock_active': 'integer',
    'runtime_bulk_reserve_publishing': '',
    'runtime_bulk_restore_surface': 'jsonb, jsonb, jsonb',
    'runtime_bulk_worker_admit': 'bigint',
    'runtime_bulk_writer_fence': '',
    'runtime_graph_bulk_abort': 'bigint',
    'runtime_graph_bulk_begin': 'bigint',
    'runtime_graph_bulk_end': 'bigint',
}
INITIAL_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')


def surface(connection):
    """The full prior write surface, observed outside truss: constraints, triggers, indexes."""
    constraints = connection.execute("""
        SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid)
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class t ON t.oid=c.conrelid AND t.relnamespace='truss'::regnamespace
        WHERE c.contype IN ('p','u','f') ORDER BY 1,2""").fetchall()
    triggers = connection.execute("""
        SELECT g.tgrelid::regclass::text, g.tgname, g.tgenabled
        FROM pg_catalog.pg_trigger g
        JOIN pg_catalog.pg_class t ON t.oid=g.tgrelid AND t.relnamespace='truss'::regnamespace
        WHERE NOT g.tgisinternal ORDER BY 1,2""").fetchall()
    indexes = connection.execute("""
        SELECT pg_get_indexdef(i.indexrelid)
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class t ON t.oid=i.indrelid AND t.relnamespace='truss'::regnamespace
        WHERE NOT EXISTS(SELECT 1 FROM pg_catalog.pg_constraint pc WHERE pc.conindid=i.indexrelid)
        ORDER BY 1""").fetchall()
    return constraints, triggers, indexes


def bulk_row(connection):
    return connection.execute("""
        SELECT state, generation, owner_pid, publishing_xid
        FROM truss.graph_bulk_load WHERE singleton_id=1""").fetchone()


def initial_table_counts(connection):
    return tuple(connection.execute(
        'SELECT count(*) FROM truss.' + name).fetchone()[0] for name in INITIAL_TABLES)


@contextmanager
def other_connection(database):
    with psycopg.connect(database.info.dsn, autocommit=True, options='-c statement_timeout=10000') as connection:
        yield connection


def wait_until_blocked(observer, blocked_pid, blocking_pid):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        blockers = observer.execute('SELECT pg_blocking_pids(%s)', (blocked_pid,)).fetchone()[0]
        if blocking_pid in blockers:
            return
        sleep(0.01)
    pytest.fail(f'backend {blocked_pid} did not block on backend {blocking_pid}')


def insert_item(connection, xid_text, key):
    connection.execute("""
        INSERT INTO truss.graph_copy_item(kind, type_id, key_bytes, live, version, xid, item)
        VALUES('node', 1, %s, true, 1, %s::xid8, '{}')""", (key, xid_text))


def transaction_xid(connection):
    return connection.execute('SELECT pg_current_xact_id()').fetchone()[0]


def assert_locks_available(connection, expected):
    with connection.transaction():
        for key in (WRITER_LOCK_KEY, OWNER_LOCK_KEY):
            assert connection.execute(
                'SELECT pg_try_advisory_xact_lock' + key).fetchone() == (expected,)


def test_begin_is_atomic_under_rollback(database):
    """A begin that never commits leaves neither state nor surface changed; the
    session writer lock survives the rollback until the controlling session
    releases it through the quiet abort path."""
    install_copy_store(database)
    before = surface(database)
    counts_before = initial_table_counts(database)
    with suppress(psycopg.Rollback):
        with database.transaction():
            assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
            assert bulk_row(database)[0] == 'loading'
            raise psycopg.Rollback()
    assert surface(database) == before
    assert initial_table_counts(database) == counts_before
    assert bulk_row(database) is None
    # The rolled-back begin still holds its session lock: another writer refuses.
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_WRITER_BUSY'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # An in-place retry must refuse without adding a hold that abort can't clear.
    with pytest.raises(psycopg.Error, match='BULK_LOAD_ACTIVE'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
    database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
    with other_connection(database) as other:
        assert_locks_available(other, True)


def test_begin_generation_fence(database):
    """With no recorded load only generation 0 may begin; any other expectation
    refuses by name without changing anything."""
    install_copy_store(database)
    before = surface(database)
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(1)')
    assert surface(database) == before
    assert bulk_row(database) is None
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
    # A second begin must quote the recorded generation; quoting zero refuses.
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')


def test_begin_active_and_stale_after_committed_generation(database):
    """While a generation loads, a begin quoting the recorded generation refuses
    against the live owner; after the load completes the next generation advances
    the fence and the old generation becomes stale."""
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    assert generation == 1
    with pytest.raises(psycopg.Error, match='BULK_LOAD_ACTIVE'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(1)')
    # A second session cannot begin while the owner holds the graph lock.
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_WRITER_BUSY'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(1)')
    with database.transaction():
        observed = transaction_xid(database)
        assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone() == (observed,)
    assert bulk_row(database)[:2] == ('loaded', 1)
    # Zero no longer quotes the recorded fence once a generation completed.
    with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # Quoting the recorded generation starts the next one from the completed state.
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(1)').fetchone() == (2,)


def test_fast_end_surface_and_reserved_xid(database):
    """End restores the exact prior surface inside the still-open publication
    transaction, publishes the feed boundary at the single coordinator xid, keeps
    the loaded items, and leaves the journal untouched (fast mode writes none)."""
    install_copy_store(database)
    before = surface(database)
    journal_before = database.execute('SELECT count(*) FROM truss.journal').fetchone()[0]
    written = ['truss.object', 'truss.edge', 'truss.key_bucket_guard',
               'truss.object_key_bucket', 'truss.graph_copy_item']
    referencing = {r[0] for r in database.execute(
        """SELECT c.conname FROM pg_catalog.pg_constraint c
            WHERE c.contype='f' AND c.confrelid::regclass::text = ANY(%s)""",
        (written,)).fetchall()}
    (before_begin,) = database.execute('SELECT clock_timestamp()').fetchone()
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    (after_begin,) = database.execute('SELECT clock_timestamp()').fetchone()
    assert generation == 1
    row = bulk_row(database)
    owner_pid = database.execute('SELECT pg_backend_pid()').fetchone()[0]
    assert row[0] == 'loading' and row[1] == 1 and row[2] == owner_pid and row[3] is None
    # The p/u/f constraints touching the written tables are gone and the
    # selected guards are disabled; unrelated schema constraints stay.
    dropped_expected = {name for rel, name, _ in before[0] if rel in written} | referencing
    remaining = {name for _, name, _ in surface(database)[0]}
    assert not dropped_expected & remaining
    assert database.execute(
        "SELECT count(*) FROM pg_catalog.pg_trigger WHERE NOT tgisinternal AND tgenabled='D'").fetchone()[0] >= 5

    owner_timestamp, started_at = database.execute(
        'SELECT owner_backend_start, started_at FROM truss.graph_bulk_load').fetchone()
    assert owner_timestamp == started_at
    assert before_begin <= started_at <= after_begin
    (description,) = database.execute(
        "SELECT obj_description('truss.graph_bulk_load'::regclass, 'pg_class')").fetchone()
    assert 'informational load start time (owner_backend_start)' in description
    with other_connection(database) as other:
        with database.transaction():
            database.execute('SET LOCAL synchronous_commit=off')
            observed = transaction_xid(database)
            assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
            insert_item(other, str(observed), b'\x01')
            insert_item(other, str(observed), b'\x02')
            (before_end,) = database.execute('SELECT clock_timestamp()').fetchone()
            assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone() == (observed,)
            (after_end,) = database.execute('SELECT clock_timestamp()').fetchone()
            assert database.execute('SHOW synchronous_commit').fetchone() == ('on',)
            assert other.execute('SELECT last_replace_xid, writing FROM truss.graph_copy_state').fetchone() == (None, False)
            assert_locks_available(other, False)
        assert_locks_available(other, True)
    assert database.execute(
        'SELECT last_replace_xid, writing FROM truss.graph_copy_state').fetchone() == (observed, False)
    (finished_at,) = database.execute('SELECT finished_at FROM truss.graph_bulk_load').fetchone()
    assert before_end <= finished_at <= after_end
    assert bulk_row(database)[:2] == ('loaded', 1)
    # The exact prior surface is back: constraints, triggers (enablement included) and indexes.
    assert surface(database) == before
    # Loaded items survive the end; the journal gained nothing (fast mode writes none).
    assert initial_table_counts(database)[-1] == 2
    assert database.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before


def test_fast_end_requires_reserved_publishing_xid(database):
    """End without a reserved publishing xid refuses by name and keeps the session
    writer lock held so no writer reaches a half-restored schema; the owning
    session then retries cleanly through reserve and end."""
    install_copy_store(database)
    before = surface(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with pytest.raises(psycopg.Error, match='BULK_PUBLISHING_REQUIRED'):
        database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))
    assert bulk_row(database)[:2] == ('loading', generation)
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_OWNER_ALIVE'):
            other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    # Retry from the owning session works: reserve, then end.
    with database.transaction():
        observed = transaction_xid(database)
        assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,)).fetchone() == (observed,)
    assert bulk_row(database)[:2] == ('loaded', generation)
    assert surface(database) == before


def test_fast_end_item_xid_mismatch_and_abort_recovery(database):
    """An item committed under a foreign xid refuses the end; the abort path
    truncates the loaded items, restores the surface and records the failure."""
    install_copy_store(database)
    before = surface(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with database.transaction():
        observed = transaction_xid(database)
        assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
        insert_item(database, str(observed), b'\x01')
        insert_item(database, '4242424242', b'\x02')
        with pytest.raises(psycopg.Error, match='BULK_ITEM_XID_MISMATCH'), database.transaction():
            database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))
    assert bulk_row(database)[:2] == ('loading', generation)
    # The owning session aborts: items truncated, surface restored, failure recorded.
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    assert bulk_row(database)[:2] == ('failed', generation)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before
    # Repeat aborts are quiet no-ops whatever generation they quote.
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    database.execute('SELECT truss.runtime_graph_bulk_abort(0)')
    assert bulk_row(database)[:2] == ('failed', generation)


def test_fast_end_rejects_wrong_xid_committed_while_waiting(database):
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]

    def publish():
        with database.transaction():
            reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
            assert reserved != '99'
            database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))

    with ThreadPoolExecutor() as pool, other_connection(database) as worker:
        with worker.transaction():
            assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,)).fetchone() == (generation,)
            insert_item(worker, '99', b'\x01')
            # Without the barrier, end misses the uncommitted item and blocks
            # on the worker's relation lock during restore instead.
            publication = pool.submit(publish)
            wait_until_blocked(worker, database.info.backend_pid, worker.info.backend_pid)
        with pytest.raises(psycopg.Error, match='BULK_ITEM_XID_MISMATCH'):
            publication.result()

    assert bulk_row(database)[:2] == ('loading', generation)
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))


def test_fast_end_requires_read_committed(database):
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with pytest.raises(psycopg.errors.FeatureNotSupported, match='BULK_READ_COMMITTED_REQUIRED'), database.transaction():
        database.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        database.execute('SELECT truss.runtime_bulk_reserve_publishing()')
        database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,))
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))


def test_orphan_takeover_recovers(database):
    """A load whose controlling session died is reported as an orphan to the next
    begin and recovered by any session's takeover abort, which must hold the
    writer lock; the recovered store accepts the next generation."""
    install_copy_store(database)
    before = surface(database)
    # Control the load from a dedicated connection whose exit releases the session
    # writer lock, exactly like a controlling session dying mid-load.
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        with owner.transaction():
            owner.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()
            insert_item(owner, '1', b'\x01')
    assert generation == 1
    # Simulate the controlling session's death beyond pid reuse: the recorded owner no longer exists.
    database.execute("""UPDATE truss.graph_bulk_load SET owner_pid=2000000,
        owner_backend_start='2000-01-01T00:00:00Z' WHERE singleton_id=1""")
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_ORPHAN'):
            other.execute('SELECT truss.runtime_graph_bulk_begin(%s)' % generation)
        # Takeover abort: recovers the dead load and leaves the store reusable.
        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    assert bulk_row(database)[:2] == ('failed', generation)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before
    # The writer lock was released by the takeover: the next generation begins.
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(%s)' % generation).fetchone() == (generation + 1,)


def kill_owner(database):
    """Simulate the controlling session's death beyond pid reuse."""
    database.execute("""UPDATE truss.graph_bulk_load SET owner_pid=2000000,
        owner_backend_start='2000-01-01T00:00:00Z' WHERE singleton_id=1""")


def test_fast_worker_barrier_drains_before_takeover_rebuild(database):
    """A takeover abort proves drain before rebuilding: it waits on the
    exclusive worker barrier while an admitted worker keeps its transaction
    open, times out without touching the surface, and completes only after the
    worker rolls back; the stale lease cannot re-admit afterwards."""
    install_copy_store(database)
    before = surface(database)
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        insert_item(owner, '4242424242', b'\x01')
    assert generation == 1
    kill_owner(database)
    with psycopg.connect(database.info.dsn, autocommit=False) as worker:
        try:
            assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,)).fetchone() == (generation,)
            # Admission alone must block cleanup, before the worker takes any
            # relation lock on the tables abort truncates or restores.
            with other_connection(database) as other:
                other.execute("SET lock_timeout='250ms'")
                for _ in range(2):
                    # Drain unproven: each retry times out on the barrier the
                    # worker holds shared, leaving the load untouched and this
                    # backend's acquired session locks in place (fail-closed).
                    with pytest.raises(psycopg.errors.LockNotAvailable, match='lock timeout'):
                        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
                    assert bulk_row(database)[:2] == ('loading', generation)
                    assert initial_table_counts(database) == (0, 0, 0, 0, 1)
                    held = {row[0] for row in other.execute(
                        "SELECT objid FROM pg_locks WHERE locktype='advisory'"
                        ' AND pid=pg_backend_pid() AND granted').fetchall()}
                    assert held == {1735549296, 1735549297}
                worker.rollback()
                other.execute("SET lock_timeout='0'")
                other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
                assert_locks_available(other, True)
            assert bulk_row(database)[:2] == ('failed', generation)
            assert initial_table_counts(database) == (0, 0, 0, 0, 0)
            assert surface(database) == before
            # The old worker lease refuses against the settled state, and the
            # restored guard rejects any late write from the reused connection.
            with pytest.raises(psycopg.Error, match='BULK_NOT_LOADING'):
                worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))
            worker.rollback()
            with pytest.raises(psycopg.Error, match='guarded graph writer'):
                insert_item(worker, '4242424242', b'\x03')
            worker.rollback()
        finally:
            worker.close()
    # The recovered store accepts the next generation.
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(%s)' % generation).fetchone() == (generation + 1,)
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % (generation + 1))


def test_fast_queued_worker_rechecks_state_after_cleanup(database):
    install_copy_store(database)
    with other_connection(database) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    kill_owner(database)
    with ThreadPoolExecutor() as pool, other_connection(database) as worker:
        with database.transaction():
            # Let the worker see loading on its first read, then queue it
            # behind the same exclusive barrier the takeover abort takes.
            database.execute('SELECT pg_advisory_xact_lock' + BARRIER_LOCK_KEY)
            admission = pool.submit(worker.execute, 'SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))
            wait_until_blocked(database, worker.info.backend_pid, database.info.backend_pid)
            database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
        with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION: .* settled to failed'):
            admission.result()
    assert bulk_row(database)[:2] == ('failed', generation)


def test_fast_queued_worker_rechecks_generation_after_next_begin(database):
    install_copy_store(database)
    with ThreadPoolExecutor() as pool, other_connection(database) as owner, other_connection(database) as worker:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        # Hold the barrier across the abort commit. The same session can begin
        # the next generation before the queued worker takes its second snapshot.
        owner.execute('SELECT pg_advisory_lock' + BARRIER_LOCK_KEY)
        with owner.transaction():
            owner.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
            admission = pool.submit(worker.execute, 'SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))
            wait_until_blocked(owner, worker.info.backend_pid, owner.info.backend_pid)
        assert bulk_row(database)[:2] == ('failed', generation)
        current = owner.execute('SELECT truss.runtime_graph_bulk_begin(%s)', (generation,)).fetchone()[0]
        assert current == generation + 1
        assert bulk_row(database)[:2] == ('loading', current)
        assert owner.execute('SELECT pg_advisory_unlock' + BARRIER_LOCK_KEY).fetchone() == (True,)
        with pytest.raises(psycopg.Error, match=f'BULK_STALE_GENERATION: generation {current} settled to loading'):
            admission.result()
        owner.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (current,))


def test_fast_stale_worker_refuses_before_waiting_on_barrier(database):
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    current = database.execute('SELECT truss.runtime_graph_bulk_begin(%s)', (generation,)).fetchone()[0]
    assert current == generation + 1

    with other_connection(database) as worker:
        worker.execute("SET lock_timeout='250ms'")
        with database.transaction():
            database.execute('SELECT pg_advisory_xact_lock' + BARRIER_LOCK_KEY)
            with pytest.raises(psycopg.Error, match='BULK_STALE_GENERATION: worker quoted'):
                worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))
        assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (current,)).fetchone() == (current,)
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (current,))


@pytest.mark.parametrize('isolation', ['REPEATABLE READ', 'SERIALIZABLE'])
def test_fast_worker_refuses_old_transaction_snapshot_after_cleanup(database, isolation):
    install_copy_store(database)
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with other_connection(database) as worker:
        with worker.transaction():
            worker.execute('SET TRANSACTION ISOLATION LEVEL ' + isolation)
            assert bulk_row(worker)[:2] == ('loading', generation)
            database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
            assert bulk_row(database)[:2] == ('failed', generation)
            with pytest.raises(psycopg.errors.FeatureNotSupported, match='BULK_READ_COMMITTED_REQUIRED'), worker.transaction():
                worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))


def test_fast_ordinary_writers_refuse_durable_loading_even_after_owner_death(database):
    """Ordinary writer entries acquire the freed writer lock but still refuse
    the durable loading generation by name -- ApplyBatch, Replace and reset all
    share the fence -- until the takeover abort rebuilds the surface."""
    installed = install_copy_store(database)
    _, writer_role = module_roles(database)
    entry = node('alpha', 'fenced.md')
    before = surface(database)
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    kill_owner(database)
    with login(database, writer_role) as writer:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            apply(writer, batch(puts=[entry]))
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            replace(writer, graph(scope('alpha', [entry])))
    with login(database, installed.registrar_role) as registrar:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            registrar.execute('SELECT truss.person_graph_reset_positions(%s,%s)', release_args())
    with other_connection(database) as other:
        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    assert bulk_row(database)[:2] == ('failed', generation)
    assert surface(database) == before
    with login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[entry]))['outcome'] == 'applied'


def test_loading_refuses_batch_replace_and_reset(database):
    """F2w interlock: every ordinary write entry refuses while a durable loading
    generation exists -- busy at the session writer lock while the owner lives,
    refused by name once the owner died -- and the refusals write or rebuild
    nothing."""
    installed = install_copy_store(database)
    _, writer_role = module_roles(database)
    entry = node('alpha', 'interlock.md')
    counts_before = initial_table_counts(database)
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        # Owner alive: the session writer lock refuses every entry as busy.
        with login(database, writer_role) as writer:
            assert apply(writer, batch(puts=[entry]))['reason'] == 'busy'
            assert replace(writer, graph(scope('alpha', [entry])))['reason'] == 'busy'
        with login(database, installed.registrar_role) as registrar:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='writer is active'):
                registrar.execute('SELECT truss.person_graph_reset_positions(%s,%s)', release_args())
        assert bulk_row(database)[:2] == ('loading', generation)
        # Begin captured and dropped the write surface; the refusals below must
        # neither rebuild nor extend it while the load stays durable.
        loading_surface = surface(database)
    # The controlling session's exit frees the writer lock like a mid-load death;
    # the recorded owner no longer exists, and liveness selects recovery, never
    # whether the surface stays fenced.
    kill_owner(database)
    with login(database, writer_role) as writer:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            apply(writer, batch(puts=[entry]))
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            replace(writer, graph(scope('alpha', [entry])))
    with login(database, installed.registrar_role) as registrar:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            registrar.execute('SELECT truss.person_graph_reset_positions(%s,%s)', release_args())
    # Refusals wrote nothing and rebuilt nothing: the load stays durable with
    # its captured surface still down.
    assert initial_table_counts(database) == counts_before
    assert surface(database) == loading_surface
    assert bulk_row(database)[:2] == ('loading', generation)


def test_failed_load_recovery_allows_writes(database):
    """A takeover abort settles the dead load to failed and rebuilds the exact
    prior surface; the recovered store accepts ordinary writes again --
    ApplyBatch, Replace and position reset all work -- so recovery never leaves
    the copy store permanently shut. This guards the recovery state (abort must
    leave state failed and the store writable), not the fence: it runs after the
    abort, when no durable generation remains to refuse."""
    installed = install_copy_store(database)
    _, writer_role = module_roles(database)
    entry = node('alpha', 'recovered.md')
    before = surface(database)
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
        with owner.transaction():
            owner.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()
            insert_item(owner, '1', b'\x01')
    kill_owner(database)
    with other_connection(database) as other:
        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    assert bulk_row(database)[:2] == ('failed', generation)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before
    with login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[entry]))['outcome'] == 'applied'
        assert replace(writer, graph(scope('alpha', [node('alpha', 'fresh.md')])) )['outcome'] == 'replaced'
    with login(database, installed.registrar_role) as registrar:
        assert json.loads(registrar.execute(
            'SELECT truss.person_graph_reset_positions(%s,%s)', release_args()).fetchone()[0]) == {'outcome': 'reset'}


def test_part_a_still_works(database, loader_binary):
    """The Part A single-transaction load still initializes an installed copy
    store through the shared gate: it refuses the durable loading generation even
    after the controlling session died, the takeover abort recovers, and the load
    then commits its graph with the exact prior surface restored."""
    binary, umf_root, _commit = loader_binary
    install_copy_store(database)
    before = surface_shape(database)
    # The binding the preflight would build itself, pointed at the checkout and
    # binary this session verified (the default resolves both from the environment).
    with database.cursor() as cursor:
        context = loader_context(cursor, read_bulk_catalog(cursor), pinned_umf_revision())
    binding = LoaderBinding(umf_root=umf_root, context=context, binary=binary)
    with psycopg.connect(database.info.dsn, autocommit=True) as owner:
        generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    # The owning session's exit frees the writer lock like a mid-load death; the
    # durable generation still fences the Part A driver inside copy_begin.
    kill_owner(database)
    with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
        load_single_transaction(database, lambda xid: segments_for(database, xid), loader=binding)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert bulk_row(database)[:2] == ('loading', generation)
    # The takeover abort recovers; the Part A load runs again on the empty store.
    with other_connection(database) as other:
        other.execute('SELECT truss.runtime_graph_bulk_abort(%s)' % generation)
    assert bulk_row(database)[:2] == ('failed', generation)
    assert surface_shape(database) == before
    report = load_single_transaction(database, lambda xid: segments_for(database, xid), loader=binding)
    assert isinstance(report.receipts.get('object'), object) and report.receipts['object'].rows == 2
    assert database.execute("SELECT props->'title' FROM truss.object ORDER BY id").fetchall() \
        == [('first',), ('second',)]
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before  # every dropped index and constraint came back


def test_controls_are_owner_only_with_exactly_three_routines(database):
    """Exactly three routines exist under the runtime_graph_bulk family, all
    SECURITY DEFINER with a pinned search_path and owned by the installing role;
    PUBLIC and ordinary module roles gain no EXECUTE right and cannot call them."""
    installed = install_copy_store(database)
    names = sorted(row[0] for row in database.execute("""
        SELECT p.proname FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='truss' AND p.proname LIKE 'runtime_graph_bulk%%'""").fetchall())
    assert names == FAST_CONTROLS
    properties = database.execute("""
        SELECT p.proname, pg_catalog.oidvectortypes(p.proargtypes), p.prosecdef, p.proconfig,
               r.rolname, pg_catalog.has_function_privilege(p.proowner, p.oid, 'EXECUTE'),
               ARRAY(SELECT a.grantee FROM pg_catalog.aclexplode(
                   coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a
                   WHERE a.grantee<>p.proowner AND a.privilege_type='EXECUTE')
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
        JOIN pg_catalog.pg_roles r ON r.oid=p.proowner
        WHERE n.nspname='truss' AND p.proname = ANY(%s)
        ORDER BY p.proname""", (list(FAST_ROUTINES),)).fetchall()
    assert properties == [
        (name, args, True, ['search_path=pg_catalog, pg_temp', 'row_security=off'],
         installed.owner_role, True, [])
        for name, args in FAST_ROUTINES.items()
    ]
    # An ordinary person role and a module-writer member both refuse by ACL.
    database.execute('CREATE ROLE truss_module_docs_writer NOLOGIN NOINHERIT')
    for memberships in ((), ('truss_module_docs_writer',)):
        with login(database, *memberships) as person:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match='permission denied'):
                person.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    # The state home stays private even while a control exists: ordinary roles
    # cannot read the row and cannot call the control through the ACL.
    with login(database) as person:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            person.execute('SELECT count(*) FROM truss.graph_bulk_load')

def test_begin_refuses_nonempty_written_tables(database):
    install_copy_store(database)
    with database.transaction():
        observed = transaction_xid(database)
        database.execute('SELECT truss.runtime_graph_copy_begin()')
        insert_item(database, str(observed), b'\x03')
        database.execute('SELECT truss.runtime_graph_copy_end()')
    before = surface(database)
    with pytest.raises(psycopg.Error, match='BULK_GRAPH_NOT_EMPTY'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    assert bulk_row(database) is None
    assert initial_table_counts(database) == (0, 0, 0, 0, 1)
    assert surface(database) == before
    with other_connection(database) as other:
        assert_locks_available(other, True)


def test_begin_refuses_foreign_key_from_outside_truss(database):
    install_copy_store(database)
    database.execute("""
        CREATE SCHEMA bulk_reference;
        CREATE TABLE bulk_reference.anchor (
            object_id bigint, object_type integer,
            CONSTRAINT anchor_object_fk FOREIGN KEY (object_id, object_type)
                REFERENCES truss.object (id, type_id)
        )
        """)
    before = surface(database)
    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match='BULK_EXTERNAL_CONSTRAINT'):
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    assert bulk_row(database) is None
    assert surface(database) == before
    assert database.execute("""
        SELECT conname FROM pg_catalog.pg_constraint
        WHERE conrelid='bulk_reference.anchor'::regclass AND contype='f'
        """).fetchall() == [('anchor_object_fk',)]
    with other_connection(database) as other:
        assert_locks_available(other, True)


def test_begin_refuses_foreign_ownership_lock(database):
    install_copy_store(database)
    with other_connection(database) as other:
        assert other.execute('SELECT pg_try_advisory_lock' + OWNER_LOCK_KEY).fetchone() == (True,)
        with pytest.raises(psycopg.Error, match='BULK_LOAD_ACTIVE'):
            database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
        assert bulk_row(database) is None
        assert other.execute('SELECT pg_try_advisory_xact_lock' + WRITER_LOCK_KEY).fetchone() == (True,)


@pytest.mark.parametrize('statement', [
    'SELECT truss.runtime_bulk_reserve_publishing()',
    'SELECT truss.runtime_graph_bulk_end(1)',
])
def test_publication_requires_loading_and_owner(database, statement):
    install_copy_store(database)
    with pytest.raises(psycopg.Error, match='BULK_NOT_LOADING'):
        database.execute(statement)
    assert database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone() == (1,)
    with other_connection(database) as other:
        with pytest.raises(psycopg.Error, match='BULK_OWNER_MISMATCH'):
            other.execute(statement)


def test_committed_reservation_cannot_publish_from_a_different_xid(database):
    install_copy_store(database)
    database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    with database.transaction():
        observed = transaction_xid(database)
        assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
        with pytest.raises(psycopg.Error, match='BULK_PUBLISHING_RESERVED'), database.transaction():
            database.execute('SELECT truss.runtime_bulk_reserve_publishing()')
    insert_item(database, str(observed), b'\x01')
    with pytest.raises(psycopg.Error, match='BULK_PUBLISHING_XID_MISMATCH'):
        database.execute('SELECT truss.runtime_graph_bulk_end(1)')
    assert bulk_row(database)[3] == observed
    assert database.execute('SELECT last_replace_xid, writing FROM truss.graph_copy_state').fetchone() == (None, False)
    assert initial_table_counts(database) == (0, 0, 0, 0, 1)
    database.execute('SELECT truss.runtime_graph_bulk_abort(1)')


@pytest.mark.parametrize('statement', [
    'SELECT truss.runtime_graph_bulk_begin(1)',
    'SELECT truss.runtime_graph_bulk_abort(1)',
])
def test_takeover_waits_for_current_state_row(database, statement):
    install_copy_store(database)
    with other_connection(database) as owner:
        owner.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    with other_connection(database) as other, database.transaction():
        database.execute('SELECT 1 FROM truss.graph_bulk_load FOR UPDATE')
        other.execute("SET lock_timeout='100ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable, match='lock timeout'):
            other.execute(statement)
        # Neither refusal nor worker recovery may leave the shared lock held.
        assert_locks_available(database, True)
    assert bulk_row(database)[:2] == ('loading', 1)


def test_end_rollback_keeps_writer_fenced_until_takeover(database):
    install_copy_store(database)
    before = surface(database)
    database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    with other_connection(database) as other:
        with suppress(psycopg.Rollback), database.transaction():
            observed = transaction_xid(database)
            assert database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone() == (observed,)
            insert_item(other, str(observed), b'\x01')
            assert database.execute('SELECT truss.runtime_graph_bulk_end(1)').fetchone() == (observed,)
            assert_locks_available(other, False)
            other.execute("SET lock_timeout='100ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable, match='lock timeout'):
                other.execute('SELECT truss.runtime_graph_bulk_abort(1)')
            raise psycopg.Rollback()
        assert bulk_row(other)[:2] == ('loading', 1)
        assert other.execute('SELECT last_replace_xid, writing FROM truss.graph_copy_state').fetchone() == (None, False)
        assert_locks_available(other, True)
        other.execute('SELECT truss.runtime_graph_bulk_abort(1)')
    assert bulk_row(database)[:2] == ('failed', 1)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before


def assert_copy_writes_busy(database, writer_role):
    entry = node('alpha', 'fenced.md')
    with login(database, writer_role) as writer:
        assert apply(writer, batch(puts=[entry])) == {
            'outcome': 'refused', 'reason': 'busy', 'diagnostics': [], 'truncated': False,
        }
        assert replace(writer, graph(scope('alpha', [entry]))) == {
            'outcome': 'refused', 'reason': 'busy', 'total': '0', 'scopes': [], 'nodes': [], 'links': [],
        }


@pytest.mark.parametrize('surface_column', ['constraint_surface', 'trigger_surface'])
@pytest.mark.parametrize('takeover', [False, True], ids=['owner', 'takeover'])
def test_abort_failed_restore_quotes_relation_and_keeps_fence(database, surface_column, takeover):
    install_copy_store(database)
    _, writer_role = module_roles(database)
    before = surface(database)
    if takeover:
        with other_connection(database) as owner:
            owner.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    else:
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    insert_item(database, '4242424242', b'\x01')
    dismantled = surface(database)
    column = sql.Identifier(surface_column)
    (saved_surface,) = database.execute(
        sql.SQL('SELECT {} FROM truss.graph_bulk_load').format(column)).fetchone()
    # SQL syntax in this payload must be treated as part of a relation name.
    database.execute(sql.SQL("""
        UPDATE truss.graph_bulk_load
        SET {column}=jsonb_set({column}, '{{0,0}}', to_jsonb(%s::text))
        """).format(column=column), ('object ADD CHECK (false)',))

    # Two failed attempts on the same backend must leave exactly one hold per
    # key so a subsequent successful retry can release both.
    for _ in range(2):
        with pytest.raises(psycopg.errors.UndefinedTable, match=r'truss\.object ADD CHECK \(false\)'):
            database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        assert bulk_row(database)[:2] == ('loading', 1)
        assert initial_table_counts(database) == (0, 0, 0, 0, 1)
        assert surface(database) == dismantled
        assert_copy_writes_busy(database, writer_role)
        with other_connection(database) as other:
            assert_locks_available(other, False)
    assert database.execute('SELECT last_replace_xid, writing FROM truss.graph_copy_state').fetchone() == (None, False)

    database.execute(sql.SQL('UPDATE truss.graph_bulk_load SET {}=%s').format(column), (Jsonb(saved_surface),))
    with other_connection(database) as other:
        with database.transaction():
            database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
            assert_locks_available(other, False)
        assert_locks_available(other, True)
    assert bulk_row(database)[:2] == ('failed', 1)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert surface(database) == before


@pytest.mark.parametrize('takeover', [False, True], ids=['owner', 'takeover'])
def test_canceled_abort_keeps_fence(database, takeover):
    install_copy_store(database)
    if takeover:
        with other_connection(database) as owner:
            owner.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    else:
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    with other_connection(database) as blocker:
        with blocker.transaction():
            blocker.execute('LOCK TABLE truss.graph_copy_item IN ACCESS SHARE MODE')
            with pytest.raises(psycopg.errors.QueryCanceled, match='statement timeout'), database.transaction():
                database.execute("SET LOCAL statement_timeout='250ms'")
                database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        assert bulk_row(blocker)[:2] == ('loading', 1)
        assert_locks_available(blocker, False)
        database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        assert_locks_available(blocker, True)


def test_abort_truncates_only_the_five_load_tables(database):
    install(database)
    # Use a pre-existing NOT VALID foreign key so abort can replay its original
    # definition while preserving a test reservation that refers to a load row.
    database.execute("""
        ALTER TABLE truss.object_key_reservation_bucket
        DROP CONSTRAINT object_key_reservation_guard_fk, ADD CONSTRAINT object_key_reservation_guard_fk
        FOREIGN KEY (namespace_sha256, key_sha256)
        REFERENCES truss.key_bucket_guard (namespace_sha256, key_sha256) NOT VALID
        """)
    database.execute("""
        INSERT INTO truss.journal(entity_kind,entity_id,entity_type,ver,op,rev,new_value,origin)
        VALUES ('o',731,1,1,'create',1,
                '{"interfaceVersion":"truss-journal-exact-bytes/0.2.0-proposal","component":"event"}',
                '{"interfaceVersion":"truss-journal-exact-bytes/0.2.0-proposal","component":"origin"}')
        """)
    journal_before = database.execute('SELECT * FROM truss.journal').fetchall()
    feed_before = database.execute('SELECT * FROM truss.graph_copy_state').fetchall()
    before = surface(database)
    database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    database.execute("INSERT INTO truss.object(id,type_id,rev) VALUES (731,1,1)")
    database.execute("""
        INSERT INTO truss.edge (rel_type_id,source_id,source_type,target_id,target_type,rev)
        VALUES (1,731,1,731,1,1)
        """)
    database.execute("""
        INSERT INTO truss.key_bucket_guard (namespace_sha256,key_sha256) VALUES (sha256('ns'),sha256('key'));
        INSERT INTO truss.object_key_bucket
          (type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)
          VALUES (1,1,731,'ns','key','context');
        INSERT INTO truss.object_key_reservation_bucket
          (namespace_bytes,key_bytes,original_reservation_bytes) VALUES ('ns','key','reservation');
        """)
    insert_item(database, '4242424242', b'\x01')
    assert initial_table_counts(database) == (1, 1, 1, 1, 1)
    with other_connection(database) as other:
        with database.transaction():
            database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
            assert_locks_available(other, False)
        assert_locks_available(other, True)
    assert bulk_row(database)[:2] == ('failed', 1)
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    assert database.execute('SELECT * FROM truss.journal').fetchall() == journal_before
    assert database.execute('SELECT * FROM truss.graph_copy_state').fetchall() == feed_before
    assert database.execute("""
        SELECT namespace_bytes,key_bytes,original_reservation_bytes
        FROM truss.object_key_reservation_bucket
        """).fetchall() == [(b'ns', b'key', b'reservation')]
    assert surface(database) == before


def execute_leased_action(connection, discard, *, assembly_factory=None):
    class Lease:
        def __enter__(self):
            return connection

        def __exit__(self, *args):
            pass

        def discard(self):
            discard()

    binding = ActionBinding('sample.Create', dict, lambda *args: pytest.fail('dispatched on the load owner'),
                            validate_receipt=lambda body, native: True)
    digest = 'a' * 64
    transport = TrussActionTransport(
        connection_factory=Lease,
        assembly_factory=assembly_factory or (lambda host: pytest.fail('composed on the load owner')),
        schemas={digest: SchemaBinding(digest, lambda assembly, tx: None, {binding.action_id: binding})},
    )
    return transport.execute({
        'contract': 'umf.access/1', 'schema': digest, 'kind': 'apply',
        'action': 'sample.Create', 'inputs': {'x': 1}, 'idempotency_key': 'bulk-owner-test',
    })


@pytest.mark.parametrize('rolled_back', [False, True], ids=['loading', 'rolled-back-begin'])
def test_action_transport_refuses_a_lease_of_the_owner_backend(database, rolled_back):
    install_copy_store(database)
    if rolled_back:
        with suppress(psycopg.Rollback), database.transaction():
            database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
            raise psycopg.Rollback()
        assert bulk_row(database) is None
    else:
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)')

    def unexpected_discard():
        pytest.fail('refusal should leave the leased backend connected')

    result = execute_leased_action(database, unexpected_discard)
    assert result == {'schema': 'a' * 64, 'error': {'code': 'BUSY'}}
    assert database.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with other_connection(database) as other:
        assert_locks_available(other, False)
        database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        assert_locks_available(other, True)

    def observe_admission(host):
        # A distinct result proves the same backend reached composition after
        # releasing the locks and the BUSY came from the ownership filter.
        raise ActionRefusal(ActionWireError.CONFLICT)

    result = execute_leased_action(database, unexpected_discard, assembly_factory=observe_admission)
    assert result == {'schema': 'a' * 64, 'error': {'code': 'CONFLICT'}}
    assert database.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


@pytest.mark.parametrize('stage', ['probe', 'savepoint rollback', 'transaction rollback'])
def test_action_transport_reraises_interrupt_from_bulk_owner_admission(database, monkeypatch, stage):
    from truss import psycopg_host

    install_copy_store(database)
    database.execute('SELECT truss.runtime_graph_bulk_begin(0)')
    interruption = KeyboardInterrupt(stage)
    discarded = []
    execute_guarded = psycopg_host._GuardedCursor.execute
    execute_connection = psycopg.Connection.execute

    def interrupt_admission(cursor, statement, *args, **kwargs):
        if stage == 'probe' and statement == psycopg_host._ACTION_IDENTITY_SQL:
            raise interruption
        if (stage == 'savepoint rollback' and isinstance(statement, sql.Composable)
                and statement.as_string(database).startswith('ROLLBACK TO SAVEPOINT ')):
            raise interruption
        return execute_guarded(cursor, statement, *args, **kwargs)

    def interrupt_rollback(connection, statement, *args, **kwargs):
        if stage == 'transaction rollback' and connection is database and statement == 'ROLLBACK':
            raise interruption
        return execute_connection(connection, statement, *args, **kwargs)

    monkeypatch.setattr(psycopg_host._GuardedCursor, 'execute', interrupt_admission)
    monkeypatch.setattr(psycopg.Connection, 'execute', interrupt_rollback)
    with pytest.raises(KeyboardInterrupt) as raised:
        execute_leased_action(database, lambda: discarded.append(True))
    assert raised.value is interruption
    assert discarded == ([] if stage == 'probe' else [True])
    if stage == 'transaction rollback':
        execute_connection(database, 'ROLLBACK')
    assert database.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    with other_connection(database) as other:
        assert_locks_available(other, False)
        database.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        assert_locks_available(other, True)
