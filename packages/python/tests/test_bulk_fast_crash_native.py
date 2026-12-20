# SPDX-License-Identifier: MIT OR Apache-2.0
"""Native tests for bulk load slice F4c: death recovery of bounded parallel loads.

A controlling session or a worker connection can die at every phase of
``load_parallel`` -- before the begin commit lands, right after it, with a worker
COPY transaction still outstanding behind a lock barrier, after another COPY has
committed, while the publication rebuilds the write surface, before the publication
COMMIT lands, and after it lands but before the caller receives its receipt. Each
death leaves the generation recoverable exactly as the F2r controls promise: the
durable loading state fences every writer by name, a takeover abort drains the
worker barrier, truncates whatever committed and restores the byte-exact prior
surface, and the recovered store accepts the next generation. A publication whose
COMMIT landed is never undone by the lost reply: the loaded generation, its feed
boundary and its audited contents survive the caller's death.

Deaths are real backend terminations driven by barriers (statement parking on the
controlling connection, a blocked worker COPY, a shared-lock blocker behind the
rebuild DDL), never timing guesses; every wait carries a deadline so a leaked lock
fails the test instead of hanging it. One test restarts a private PostgreSQL
instance over committed loading state. Every database is created from a private
server or a scratch data directory and filled with invented rows only."""

import threading
from time import monotonic, sleep

import psycopg
import pytest

from test_graph_apply_batch_native import apply, batch
from test_graph_copy_store_native import (database, install_copy_store, login,
                                          module_roles, postgres)
from test_graph_replace_check_native import node
from test_bulk_fast_control_native import (assert_locks_available, bulk_row,
                                           initial_table_counts, insert_item,
                                           other_connection, surface,
                                           wait_until_blocked)
from test_bulk_fast_driver_native import (catalog_counts_empty, counts_by_table,
                                          fast_corpus)
from test_bulk_load_audit_native import CATALOG, LOADED, prepare_node_corpus
from test_bulk_load_process_native import loader_binary  # noqa: F401 -- builds the crate; skips without it
from truss import LocalPostgres
from truss._bulk_load_audit import (audit_bulk_load, release_input_from_installed_catalog,
                                    require_idle_connection)
from truss._bulk_load_parallel import load_parallel

CONTROLLER_APP = 'f4c-controller'
WORKER_APP = 'f4c-worker'
BLOCKER_APP = 'f4c-blocker'


class ClientDeath(Exception):
    """Stands in for the controlling process vanishing before it can deliver a
    receipt or clean up; it travels like any other first failure out of the driver."""


def _wait_until(predicate, timeout=60, what='condition'):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.01)
    pytest.fail(f'the {what} never appeared within {timeout}s')


def _backend_pid(source, app):
    row = source.execute(
        'SELECT pid FROM pg_catalog.pg_stat_activity WHERE application_name=%s',
        (app,)).fetchone()
    assert row is not None, f'no backend registered as {app}'
    return row[0]


def _terminate(source, app):
    """Real connection death: another backend terminates the named connection, and
    the termination is confirmed gone from pg_stat_activity before returning. A slow
    terminate must never let a released park resume on a still-live backend and abort
    or close the load out from under the fault."""
    pid = _backend_pid(source, app)
    # The target can already be gone when the signal is sent.
    source.execute('SELECT pg_catalog.pg_terminate_backend(%s)', (pid,))
    deadline = monotonic() + 30
    while monotonic() < deadline:
        alive = source.execute(
            'SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE pid=%s',
            (pid,)).fetchone()[0]
        if alive == 0:
            return pid
        sleep(0.01)
    pytest.fail(f'backend {pid} ({app}) was still present 30s after the termination request')


def test_terminate_accepts_backend_exit_after_pid_lookup(database, monkeypatch):
    with psycopg.connect(database.info.dsn, application_name=CONTROLLER_APP) as target:
        pid = target.info.backend_pid
        execute = database.execute

        def exit_before_signal(query, params=None):
            if 'pg_terminate_backend' in query:
                target.close()
                _wait_until(lambda: execute(
                    'SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid=%s', (pid,)
                ).fetchone() is None, timeout=5, what='the target backend exit')
            return execute(query, params)

        monkeypatch.setattr(database, 'execute', exit_before_signal)
        assert _terminate(database, CONTROLLER_APP) == pid


def _open_worker(source):
    return psycopg.connect(source.info.dsn, application_name=WORKER_APP,
                           options='-c statement_timeout=30000')


def _open_blocker(source):
    """A third session holding ACCESS EXCLUSIVE on truss.object: worker COPYs queue
    behind it mid-transaction, and the rebuild DDL queues behind it at publication."""
    blocker = psycopg.connect(source.info.dsn, application_name=BLOCKER_APP,
                              options='-c statement_timeout=60000')
    blocker.execute('LOCK TABLE truss.object IN ACCESS EXCLUSIVE MODE')
    return blocker


def _close(conns):
    for conn in conns:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 -- closing a dead connection is best effort
            pass


def _non_idle_f4c_backends(source):
    """Backends of this test's applications sitting in anything but plain idle: the
    proof that no stale worker keeps a transaction or lease open after recovery."""
    return source.execute(
        "SELECT count(*) FROM pg_catalog.pg_stat_activity "
        "WHERE application_name LIKE 'f4c-%' AND state IS DISTINCT FROM 'idle'"
    ).fetchone()[0]


def _copy_blocked_workers(source):
    return source.execute(
        "SELECT count(*) FROM pg_catalog.pg_stat_activity "
        "WHERE application_name=%s AND state='active' AND wait_event_type='Lock' "
        "AND query LIKE 'COPY%%'", (WORKER_APP,)).fetchone()[0]


class FaultyController:
    """Wraps the psycopg connection driving ``load_parallel``, parking it at a named
    SQL boundary. Main thread observes the parked state, terminates the backend, then
    releases the park; the controller dies where the phase says it should."""

    def __init__(self, connection, phase):
        self._inner = connection
        self._phase = phase
        self._txns = 0                  # transaction() entries: preflight, begin, publish
        self.arrived = threading.Event()   # the park point was reached
        self.hold = threading.Event()      # main released the park
        self.landed = threading.Event()    # the publication COMMIT landed
        self.death_gate = threading.Event()  # main finished observing; die now

    def execute(self, query, *args, **kwargs):
        text = str(query)
        if self._phase == 'after-begin-commit' and 'runtime_bulk_reserve_publishing' in text:
            # Begin committed and is visible; the reservation never starts.
            self.arrived.set()
            self._await_death()
        if self._phase == 'during-rebuild' and 'runtime_graph_bulk_end' in text:
            # Park before the rebuild DDL: main places its lock blocker first, so
            # the rebuild queues behind it deterministically instead of racing it.
            self.arrived.set()
            self.hold.wait(timeout=120)
        cursor = self._inner.execute(query, *args, **kwargs)
        if self._phase == 'before-begin-commit' and 'runtime_graph_bulk_begin' in text:
            # The begin ran but its transaction never commits: nothing is durable.
            self.arrived.set()
            self._await_death()
        if self._phase == 'mid-copy-outstanding' and 'runtime_bulk_reserve_publishing' in text:
            # Resume only once main has placed its lock blocker: worker COPYs then
            # stall mid-transaction behind it while the generation stays loading.
            self.arrived.set()
            self.hold.wait(timeout=120)
        if self._phase == 'before-publication' and 'runtime_graph_bulk_end' in text:
            # The rebuild DDL ran inside the open publication transaction; the COMMIT
            # itself never reaches the server.
            self.arrived.set()
            self._await_death()
        return cursor

    def _await_death(self):
        self.hold.wait(timeout=120)
        raise ClientDeath('the controlling backend was terminated')

    def transaction(self):
        self._txns += 1
        return _PublishGuard(self._inner.transaction(), self, self._txns)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _PublishGuard:
    """Fires once on the publication transaction's successful exit -- the third
    ``transaction()`` block load_parallel opens (preflight, begin, publish): the
    COMMIT lands, then the controlling process dies before the receipt can reach
    the caller. Counting blocks keeps the hook off the earlier transactions whose
    commits main may already have observed."""

    def __init__(self, inner, controller, index):
        self._inner = inner
        self._controller = controller
        self._index = index

    def __enter__(self):
        return self._inner.__enter__()

    def __exit__(self, et, ev, tb):
        result = self._inner.__exit__(et, ev, tb)
        if et is None and self._controller._phase == 'after-publication' and self._index == 3:
            self._controller.landed.set()
            self._controller.death_gate.wait(timeout=120)
            raise ClientDeath('the commit landed; the reply never reached the caller')
        return result


def _run_controller(results, proxy, workers, segments_of, loader=None):
    try:
        results['report'] = load_parallel(proxy, workers, segments_of,
                                          max_workers=len(workers),
                                          max_queue_bytes=1 << 20, loader=loader)
    except BaseException as exc:  # noqa: BLE001 -- the death travels out like any failure
        results['error'] = exc


def _corpus(database, objects=6):
    return lambda xid: fast_corpus(database, xid, objects=objects)


def _park_after_first_unit(database, park, objects=8):
    """Yield the first object unit, then hold the queue open: the worker's COPY for
    that unit commits while the coordinator waits, proving one COPY landed before
    the death."""
    def segments_of(xid):
        segments = fast_corpus(database, xid, objects=objects)
        yield segments[0]
        park.wait(timeout=120)
        yield from segments[1:]
    return segments_of


def _loading_row(source):
    return bulk_row(source)


def _assert_orphaned(source, generation, controller_pid):
    """The durable loading state survives the death and fences everything by name."""
    row = bulk_row(source)
    assert row[0] == 'loading' and row[1] == generation
    assert row[2] == controller_pid  # ownership recorded against the dead backend
    with other_connection(source) as observer:
        # No advisory lock leaked with the dead backend: the state row, not a lock,
        # carries the fence across the death.
        assert_locks_available(observer, True)
        # A retry while the orphan stands is refused by name before any COPY renders.
        retry_worker = _open_worker(source)
        try:
            with pytest.raises(psycopg.Error, match='BULK_LOAD_ORPHAN'):
                load_parallel(observer, [retry_worker], lambda xid: [])
        finally:
            retry_worker.close()
    _, writer_role = module_roles(source)
    with login(source, writer_role) as writer:
        with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
            apply(writer, batch(puts=[node('alpha', 'f4c-orphan.md')]))


def _takeover_and_recover(source, before_surface, journal_before, generation):
    """A fresh session aborts the orphan: the worker barrier drains, whatever
    committed is truncated, and the exact prior surface is restored."""
    with other_connection(source) as observer:
        observer.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    row = bulk_row(source)
    assert row[0] == 'failed' and row[1] == generation
    assert counts_by_table(source) == {table: 0 for table in
                                       ('object', 'edge', 'key_bucket_guard',
                                        'object_key_bucket', 'graph_copy_item')}
    assert catalog_counts_empty(source)
    # Byte-exact restoration: every constraint, trigger and index back in place.
    assert surface(source) == before_surface
    assert source.execute('SELECT last_replace_xid, writing '
                          'FROM truss.graph_copy_state').fetchone() == (None, False)
    assert source.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before


def _assert_stale_workers_refuse(source, workers, generation):
    """Recovered store: the dead generation's workers hold no admission and their
    writes stay guarded; no stale worker transaction remains open."""
    for worker in workers:
        worker.rollback()
        with pytest.raises(psycopg.Error, match='BULK_NOT_LOADING'):
            worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,))
        worker.rollback()
        with pytest.raises(psycopg.Error, match='guarded graph writer'):
            insert_item(worker, '1', b'\x01')
        worker.rollback()
    assert _non_idle_f4c_backends(source) == 0


def _fresh_parallel_load(source, *, expected_generation, objects=6):
    """The recovered store accepts the next generation end to end."""
    workers = [_open_worker(source) for _ in range(2)]
    try:
        report = load_parallel(source, workers, _corpus(source, objects),
                               max_workers=2, max_queue_bytes=1 << 20)
    finally:
        _close(workers)
    assert report.generation == expected_generation
    assert counts_by_table(source) == {'object': objects, 'edge': 1,
                                       'key_bucket_guard': 1, 'object_key_bucket': 1,
                                       'graph_copy_item': 1}
    row = bulk_row(source)
    assert row[0] == 'loaded' and row[1] == expected_generation
    # Typed feed behavior: one item generation, its xid is the feed boundary, and the
    # boundary agrees with the single stored copy-item xid.
    boundary = source.execute(
        'SELECT s.last_replace_xid, s.writing, '
        '(SELECT DISTINCT xid FROM truss.graph_copy_item) FROM truss.graph_copy_state s'
    ).fetchone()
    assert boundary[1] is False
    assert boundary[0] == boundary[2]
    kinds = source.execute('SELECT kind, count(*) FROM truss.graph_copy_item GROUP BY kind').fetchall()
    assert kinds == [('node', 1)]
    return report


PHASES = ('after-begin-commit', 'after-one-copy-committed', 'before-begin-commit',
          'before-publication', 'during-rebuild', 'mid-copy-outstanding')


@pytest.mark.parametrize('phase', PHASES)
def test_fast_kill_at_phase(database, loader_binary, phase):
    install_copy_store(database)
    before_surface = surface(database)
    journal_before = database.execute('SELECT count(*) FROM truss.journal').fetchone()[0]

    controller_conn = psycopg.connect(database.info.dsn, application_name=CONTROLLER_APP,
                                      options='-c statement_timeout=60000')
    proxy = FaultyController(controller_conn, phase)
    single_worker = phase in ('mid-copy-outstanding', 'after-one-copy-committed')
    workers = [_open_worker(database) for _ in range(1 if single_worker else 2)]
    park = threading.Event()
    segments_of = (_park_after_first_unit(database, park, objects=8)
                   if phase == 'after-one-copy-committed' else _corpus(database))
    results = {}
    thread = threading.Thread(target=_run_controller,
                              args=(results, proxy, workers, segments_of), daemon=True)
    thread.start()
    blocker = None
    controller_pid = None
    dismantled = None
    try:
        if phase == 'before-begin-commit':
            _wait_until(proxy.arrived.is_set, what='the begin park')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            # Nothing durable yet: the begin transaction is still open.
            assert bulk_row(database) is None
            assert database.execute('SELECT generation FROM truss.runtime_bulk_guard()').fetchone() is None
            with other_connection(database) as observer:
                assert_locks_available(observer, False)  # locks held by the live controller
            _terminate(database, CONTROLLER_APP)
            proxy.hold.set()
            thread.join(timeout=90)
            assert not thread.is_alive() and 'report' not in results
            # Inert death: no state row, empty tables, intact surface, released locks.
            assert bulk_row(database) is None
            assert initial_table_counts(database) == (0, 0, 0, 0, 0)
            assert surface(database) == before_surface
            with other_connection(database) as observer:
                assert_locks_available(observer, True)
            for worker in workers:
                with pytest.raises(psycopg.Error, match='guarded graph writer'):
                    insert_item(worker, '1', b'\x01')
                worker.rollback()
            assert _non_idle_f4c_backends(database) == 0
            _fresh_parallel_load(database, expected_generation=1)
            assert surface(database) == before_surface
            return

        expected_committed = None  # rows durable at death, per phase
        if phase == 'after-begin-commit':
            _wait_until(proxy.arrived.is_set, what='the reserve park')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            row = _loading_row(database)
            assert row[0] == 'loading' and row[1] == 1 and row[2] == controller_pid
            assert row[3] is None  # the publishing reservation never started
            dismantled = surface(database)
            assert dismantled != before_surface  # the write surface is down while loading
            _terminate(database, CONTROLLER_APP)
            proxy.hold.set()
        elif phase == 'mid-copy-outstanding':
            _wait_until(proxy.arrived.is_set, what='the reserve park')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            assert _loading_row(database)[0] == 'loading'
            dismantled = surface(database)
            blocker = _open_blocker(database)
            proxy.hold.set()  # workers start; their COPYs stall behind the blocker
            _wait_until(lambda: _copy_blocked_workers(database) >= 1,
                        what='a worker COPY blocked mid-transaction')
            # The COPY transaction is outstanding: active and lock-waiting, with its
            # delivered rows uncommitted. Reading truss.object here would queue behind
            # the blocked COPY itself, so pg_stat_activity carries the evidence; the
            # uncommitted rows surface in the takeover truncation below.
            _terminate(database, CONTROLLER_APP)
            blocker.close()
            blocker = None
        elif phase == 'after-one-copy-committed':
            _wait_until(lambda: counts_by_table(database)['object'] >= 1,
                        what='the first COPY commit')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            assert _loading_row(database)[0] == 'loading'
            dismantled = surface(database)
            _terminate(database, CONTROLLER_APP)
            park.set()  # the remaining units flow; they commit before the death lands
        elif phase == 'during-rebuild':
            _wait_until(lambda: (_loading_row(database) or ('',))[0] == 'loading',
                        what='the loading state')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            dismantled = surface(database)
            assert dismantled != before_surface
            _wait_until(proxy.arrived.is_set, what='the rebuild park')
            blocker = psycopg.connect(database.info.dsn, application_name=BLOCKER_APP,
                                      options='-c statement_timeout=60000')
            blocker.execute('LOCK TABLE truss.object IN ACCESS SHARE MODE')
            blocker_pid = _backend_pid(database, BLOCKER_APP)
            proxy.hold.set()  # the controller enters end(); its rebuild DDL queues
            with other_connection(database) as observer:
                # The controller sits in the rebuild DDL, blocked behind the blocker.
                wait_until_blocked(observer, controller_pid, blocker_pid)
            _terminate(database, CONTROLLER_APP)
            blocker.close()
            blocker = None
        elif phase == 'before-publication':
            _wait_until(proxy.arrived.is_set, what='the publication park')
            controller_pid = _backend_pid(database, CONTROLLER_APP)
            row = _loading_row(database)
            assert row[0] == 'loading' and row[1] == 1
            # The rebuild ran inside the open publication transaction: its locks are
            # held but invisible to everyone else until the COMMIT that never comes.
            _wait_until(lambda: database.execute(
                "SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype='relation' "
                "AND granted AND mode='AccessExclusiveLock' "
                "AND relation='truss.object'::regclass AND pid=%s",
                (controller_pid,)).fetchone()[0] == 1, what='the publication locks')
            dismantled = surface(database)
            assert row[3] is None  # the reserved xid is invisible outside the dead txn
            assert database.execute('SELECT last_replace_xid, writing '
                                    'FROM truss.graph_copy_state').fetchone() == (None, False)
            _terminate(database, CONTROLLER_APP)
            proxy.hold.set()
        thread.join(timeout=90)
        assert not thread.is_alive() and 'report' not in results
        # Rows every worker committed before its death stay durable until the takeover.
        expected_committed = counts_by_table(database)

        _assert_orphaned(database, 1, controller_pid)
        # Whatever committed before the death survives until the takeover truncates it.
        assert counts_by_table(database) == expected_committed
        if dismantled is not None:
            assert surface(database) == dismantled  # the rebuild never completed
        _takeover_and_recover(database, before_surface, journal_before, 1)
        _assert_stale_workers_refuse(database, workers, 1)
        _fresh_parallel_load(database, expected_generation=2)
        assert surface(database) == before_surface
    finally:
        if blocker is not None:
            blocker.close()
        _close(workers)
        _close([controller_conn])
        if thread.is_alive():
            thread.join(timeout=10)


def _assert_lost_commit_reply_preserves_loaded(database, segments_of, expected_counts,
                                               *, loader=None):
    before_surface = surface(database)
    journal_before = database.execute('SELECT count(*) FROM truss.journal').fetchone()[0]

    controller_conn = psycopg.connect(database.info.dsn, application_name=CONTROLLER_APP,
                                      options='-c statement_timeout=60000')
    proxy = FaultyController(controller_conn, 'after-publication')
    workers = [_open_worker(database) for _ in range(2)]
    results = {}
    thread = threading.Thread(target=_run_controller,
                              args=(results, proxy, workers, segments_of, loader), daemon=True)
    thread.start()
    try:
        _wait_until(lambda: (_loading_row(database) or ('',))[0] == 'loading',
                    what='the loading state')
        _wait_until(proxy.landed.is_set, what='the publication COMMIT landing')
        # The generation published even though the caller never received its receipt.
        row = bulk_row(database)
        assert row[0] == 'loaded' and row[1] == 1
        # end records the published xid in the state row; only a later begin clears it.
        assert row[3] is not None
        assert surface(database) == before_surface
        assert counts_by_table(database) == expected_counts
        assert database.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before
        boundary = database.execute(
            'SELECT s.last_replace_xid, s.writing, '
            '(SELECT DISTINCT xid FROM truss.graph_copy_item) FROM truss.graph_copy_state s'
        ).fetchone()
        assert boundary[1] is False and boundary[0] == boundary[2]

        # Now the process really dies, before the reply could be delivered.
        _terminate(database, CONTROLLER_APP)
        proxy.death_gate.set()
        thread.join(timeout=90)
        assert not thread.is_alive() and 'report' not in results and 'error' in results

        # The loaded generation survives the death untouched: nobody re-opens it.
        assert bulk_row(database)[:2] == ('loaded', 1)
        assert surface(database) == before_surface
        _assert_stale_workers_refuse(database, workers, 1)

        # The survivor holds the graph: the fence refuses a new generation over
        # published data rather than silently overwriting it, and the store keeps
        # reading exactly as published.
        with pytest.raises(psycopg.Error, match='BULK_GRAPH_NOT_EMPTY'):
            database.execute('SELECT truss.runtime_graph_bulk_begin(1)')
        assert bulk_row(database)[:2] == ('loaded', 1)
        assert surface(database) == before_surface

        assert counts_by_table(database) == expected_counts
    finally:
        _close(workers)
        _close([controller_conn])
        if thread.is_alive():
            thread.join(timeout=10)


def test_fast_lost_commit_reply_preserves_loaded(database, loader_binary):
    install_copy_store(database, CATALOG)
    binary, umf_root, commit = loader_binary
    segments_of, binding = prepare_node_corpus(database, binary=binary, umf_root=umf_root,
                                               commit=commit)
    count = len(LOADED)
    _assert_lost_commit_reply_preserves_loaded(
        database, segments_of, {'object': count, 'edge': 0, 'key_bucket_guard': count,
                                'object_key_bucket': count, 'graph_copy_item': count},
        loader=binding)

    # Audit the entire surviving node load on the pinned bridge (ADR-014).
    audit = audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            umf_root=umf_root)
    assert audit.clean
    assert audit.report['verifiedFully'] is True
    assert audit.report['findingsTotal'] == 0
    assert audit.report['scanned'] == count
    require_idle_connection(database)


def test_fast_lost_commit_reply_preserves_relationships(database, loader_binary):
    install_copy_store(database)
    _assert_lost_commit_reply_preserves_loaded(
        database, _corpus(database), {'object': 6, 'edge': 1, 'key_bucket_guard': 1,
                                      'object_key_bucket': 1, 'graph_copy_item': 1})


def test_fast_restart_recovers_loading(tmp_path_factory, loader_binary):
    data_dir = tmp_path_factory.mktemp('f4c-restart') / 'data'
    with LocalPostgres(data_dir) as server:
        uri = server.info.connection_uri
        with psycopg.connect(uri, autocommit=True,
                             options='-c statement_timeout=10000') as admin:
            admin.execute('CREATE DATABASE f4c_restart')
        with psycopg.connect(uri, dbname='f4c_restart', autocommit=True,
                             options='-c statement_timeout=10000') as conn:
            install_copy_store(conn)
        before_surface = None
        with psycopg.connect(uri, dbname='f4c_restart', autocommit=True,
                             options='-c statement_timeout=10000') as conn:
            before_surface = surface(conn)
            journal_before = conn.execute('SELECT count(*) FROM truss.journal').fetchone()[0]
        # An owner begins generation one, reserves the publishing xid, writes one
        # committed item, then dies without ever reaching the publication.
        with psycopg.connect(uri, dbname='f4c_restart', autocommit=True,
                             options='-c statement_timeout=10000') as owner:
            generation = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
            assert generation == 1
            with owner.transaction():
                reserved = owner.execute('SELECT truss.runtime_bulk_reserve_publishing()',
                                         prepare=False).fetchone()[0]
                insert_item(owner, str(reserved), b'\x01')
            owner_pid = owner.execute('SELECT pg_backend_pid()').fetchone()[0]
            loading = bulk_row(owner)
            owner.close()
        assert loading[0] == 'loading' and loading[1] == 1
        assert loading[2] == owner_pid and loading[3] is not None

    # The server stops with that committed loading state on disk; restart into it.
    with LocalPostgres(data_dir) as restarted:
        uri = restarted.info.connection_uri
        with psycopg.connect(uri, dbname='f4c_restart', autocommit=True,
                             options='-c statement_timeout=10000') as conn:
            # The loading state survived the restart verbatim: same generation, same
            # recorded owner, same committed reservation. The liveness check sees a
            # dead backend and reports the orphan instead of resurrecting ownership.
            assert bulk_row(conn) == loading
            assert surface(conn) != before_surface  # the dismantled surface persisted
            assert counts_by_table(conn)['graph_copy_item'] == 1
            assert conn.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before
            with pytest.raises(psycopg.Error, match='BULK_LOAD_ORPHAN'):
                conn.execute('SELECT truss.runtime_graph_bulk_begin(1)')
            _, writer_role = module_roles(conn)
            with login(conn, writer_role) as writer:
                with pytest.raises(psycopg.Error, match='BULK_LOAD_FENCED'):
                    apply(writer, batch(puts=[node('alpha', 'f4c-restart.md')]))
            with other_connection(conn) as observer:
                assert_locks_available(observer, True)  # no locks leaked across the stop
            # Takeover recovers exactly, and the restarted server takes the next load.
            conn.execute('SELECT truss.runtime_graph_bulk_abort(1)')
            assert bulk_row(conn)[:2] == ('failed', 1)
            assert counts_by_table(conn) == {table: 0 for table in
                                             ('object', 'edge', 'key_bucket_guard',
                                              'object_key_bucket', 'graph_copy_item')}
            assert surface(conn) == before_surface
            assert conn.execute('SELECT last_replace_xid, writing '
                                'FROM truss.graph_copy_state').fetchone() == (None, False)
            assert conn.execute('SELECT count(*) FROM truss.journal').fetchone()[0] == journal_before
            _fresh_parallel_load(conn, expected_generation=2)
            assert surface(conn) == before_surface
