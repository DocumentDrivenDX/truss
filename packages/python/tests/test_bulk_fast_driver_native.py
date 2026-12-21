"""Native coverage for bulk load slice F4: bounded parallel bulk COPY behind F2r.

The coordinator runs outside the load fence on the caller's pool connection while
each supplied dedicated worker connection streams its own chunk under its own
admitted COPY transaction: one publishing xid for the whole run, queued bytes and
worker count bounded by the host, the first failure propagated after every worker
joined, and the failed generation aborted before any receipt surfaces. A refused
begin leaves the inert store untouched and never renders a segment.

Every database here is created from the module's private server, filled with
invented rows only, and dropped with the fixture; loader receipts, normalized row
comparisons and the restoration surface are checked rather than timing.
"""

import threading
from contextlib import contextmanager
from datetime import date, datetime, time
from hashlib import sha256
from time import sleep
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from truss import _bulk_load_parallel
from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_driver import load_single_transaction
from truss._bulk_load_parallel import ParallelLoadReport, _UnitQueue, load_parallel

from test_bulk_load_driver_native import NS_BYTES, KEY_BYTES, SCOPE_PROPS
from test_bulk_load_driver_native import _bytea, object_line, surface_shape
from test_bulk_load_driver_native import _docs_model_with_target_multiplicity, multiplicity_segments
from test_bulk_load_process_native import loader_binary  # noqa: F401  pytest fixture
from test_graph_copy_store_native import database, install_copy_store  # noqa: F401
from test_graph_copy_store_native import postgres  # noqa: F401  pytest fixture

WRITTEN_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket',
                  'graph_copy_item')
POISON_ROW = 'nul\u0000line\n'


@contextmanager
def sibling_database(postgres):
    """A second freshly created database on the module's private server."""
    name = 'fast_' + uuid4().hex[:16]
    with psycopg.connect(postgres, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(postgres, dbname=name, autocommit=True,
                                 options='-c statement_timeout=10000') as connection:
                yield connection
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def fast_corpus(database, xid, *, objects=6):
    """Invented multi-segment corpus: every object gets its own unit.

    Segment granularity changes unit counts and receipts accounting, never payload
    content, so the same corpus must land identical rows through either path.
    """
    type_id = database.execute(
        "SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    rev = database.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    key_num = database.execute(
        'SELECT min(key_num) FROM truss.key_def WHERE type_id=%s', (type_id,)
    ).fetchone()[0]
    rel_type_id = database.execute(
        "SELECT rel_type_id FROM truss.rel_def WHERE rel_id='links'").fetchone()[0]
    segments = [('object', [object_line(900001 + i, type_id, rev, f'doc-{i}')])
                for i in range(objects)]
    segments += [
        ('key_bucket_guard', ['%s\t%s\t0\n' % (_bytea(sha256(NS_BYTES).digest()),
                                              _bytea(sha256(KEY_BYTES).digest()))]),
        ('object_key_bucket', ['920001\t%d\t%d\t900001\t%s\t%s\t%s\n' % (
            type_id, key_num, _bytea(NS_BYTES), _bytea(KEY_BYTES), SCOPE_PROPS)]),
        ('graph_copy_item', ['node\t%d\t%s\tt\t900001\t\\N\t1\t%s\t'
                             '{"node": {"type": ["docs", "docs", "Document"], '
                             '"key": ["d-1"]}}\n' % (type_id, _bytea(KEY_BYTES), xid)]),
        ('edge', ['910001\t%d\t900001\t%d\t900002\t%d\to-1\t%s\n' % (
            rel_type_id, type_id, type_id, rev)]),
    ]
    return segments


def normalized_rows(connection, table):
    """Whole-table row tuples with generated identities and timestamps normalized.

    COPY text lands literal columns verbatim; the xid column differs per run and the
    high-water id sequences differ per database, so comparisons normalize the xid
    marker, bytea hex, and temporal strings into stable forms.
    """
    order = {'object': 'id', 'edge': 'id', 'key_bucket_guard': 'namespace_sha256',
             'object_key_bucket': 'storage_row_id', 'graph_copy_item': 'kind'}[table]
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL('SELECT * FROM truss.{table} ORDER BY {order}').format(
            table=sql.Identifier(table), order=sql.Identifier(order)))
        columns = [column.name for column in cursor.description]
        rows = []
        for row in cursor.fetchall():
            rows.append(tuple(
                'XID' if column == 'xid' else
                'TS' if column.endswith('_at') or isinstance(value, (datetime, date, time)) else
                value.hex() if isinstance(value, (bytes, bytearray, memoryview)) else
                value
                for column, value in zip(columns, row)))
    return rows


def receipt_totals(report):
    return {table: (receipt.rows, receipt.nbytes)
            for table, receipt in report.receipts.items()}


def open_workers(source, count):
    workers = []
    for _ in range(count):
        worker = psycopg.connect(source.info.dsn, options='-c statement_timeout=30000')
        try:
            workers.append(worker)
        except Exception:
            worker.close()
            raise
    return workers


def counts_by_table(database):
    return {table: database.execute(sql.SQL(
        'SELECT count(*) FROM truss.{}').format(sql.Identifier(table))).fetchone()[0]
        for table in WRITTEN_TABLES}


def test_fast_copy_matches_single_transaction(database, postgres, loader_binary):
    """F4 copies land exactly what H1's single transaction lands, receipts included."""
    install_copy_store(database)
    with sibling_database(postgres) as twin:
        install_copy_store(twin)
        before = surface_shape(database)
        single = load_single_transaction(database, lambda xid: fast_corpus(database, xid))
        workers = open_workers(twin, 3)
        try:
            parallel = load_parallel(twin, workers, lambda xid: fast_corpus(twin, xid),
                                     max_workers=3, max_queue_bytes=1 << 16)
        finally:
            for worker in workers:
                worker.close()
        assert isinstance(parallel, ParallelLoadReport)
        assert parallel.generation == 1
        assert parallel.units == len(fast_corpus(twin, '0'))
        # Whole invented row sets match table by table across the two paths ...
        for table in WRITTEN_TABLES:
            assert normalized_rows(database, table) == normalized_rows(twin, table), table
        # ... including per-table COPY receipts: same rows, same framed byte counts.
        assert receipt_totals(single) == receipt_totals(parallel)
        assert counts_by_table(twin) == {table: single.receipts[table].rows
                                         for table in WRITTEN_TABLES}
        # Restoration ran on both sides: writing back off, guard loaded at gen 1.
        assert surface_shape(twin) == before
        assert surface_shape(database) == before
        assert twin.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
        guard = twin.execute(
            'SELECT state, generation, publishing_xid::text FROM truss.runtime_bulk_guard()'
        ).fetchone()
        assert guard[:2] == ('loaded', 1)
        items_xid = twin.execute(
            'SELECT DISTINCT xid::text FROM truss.graph_copy_item').fetchone()[0]
        assert guard[2] == items_xid == str(parallel.xid)
        assert parallel.peak_workers <= 3


def test_fast_respects_worker_bound_and_backpressure(database, loader_binary):
    """Bad bounds refuse before touching the store; tiny queues hold the producer down."""
    install_copy_store(database)
    rival = psycopg.connect(database.info.dsn)
    try:
        with pytest.raises(BulkLoadRefused, match='BULK_PARALLEL_BOUNDS'):
            load_parallel(database, [rival], lambda xid: [], max_workers=0)
        with pytest.raises(BulkLoadRefused, match='BULK_PARALLEL_BOUNDS'):
            load_parallel(database, [rival], lambda xid: [], max_queue_bytes=0)
        with pytest.raises(BulkLoadRefused, match='BULK_PARALLEL_BOUNDS'):
            load_parallel(database, [], lambda xid: [])
        # Nothing rendered and nothing recorded: refusals happen before the fence opens.
        assert catalog_counts_empty(database)
        assert database.execute('SELECT * FROM truss.runtime_bulk_guard()').fetchone() is None
        corpus_units = 34
        report = load_parallel(database, [rival],
                               lambda xid: fast_corpus(database, xid, objects=30),
                               max_workers=2, max_queue_bytes=220)
        assert report.peak_workers <= 2
        assert report.peak_queued_bytes <= 220
        assert report.peak_queued_bytes > 0
        assert report.units == corpus_units
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (30,)
    finally:
        rival.close()


def catalog_counts_empty(database):
    return all(count == 0 for count in counts_by_table(database).values())


def test_fast_failure_aborts(database, loader_binary):
    """First worker failure cancels peers, joins them, aborts, and still refuses closed."""
    install_copy_store(database)
    before = surface_shape(database)
    workers = open_workers(database, 2)
    try:
        def doomed(xid):
            yield ('object', [object_line(900001, 1, 1, 'doomed')])
            yield ('object', [POISON_ROW])
            yield ('edge', ['910001\t1\t900001\t1\t900002\t1\to-1\t1\n'])

        with pytest.raises(BulkLoadRefused) as caught:
            load_parallel(database, workers, doomed, max_workers=2, max_queue_bytes=1024)
        assert caught.value.reason == 'LOADER_NUL_REFUSED'
        # Everything this generation landed is truncated away: five tables empty again.
        assert catalog_counts_empty(database)
        state = database.execute(
            'SELECT state, generation FROM truss.graph_bulk_load WHERE singleton_id=1'
        ).fetchone()
        assert state == ('failed', 1)
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
        assert surface_shape(database) == before
        # Worker connections stay alive and usable: the driver never closes what the host gave it.
        for worker in workers:
            assert worker.closed is False
            assert worker.execute('SELECT 1').fetchone() == (1,)
        # The coordinator session returned to idle without holding any transaction.
        assert database.info.transaction_status is not psycopg.pq.TransactionStatus.INTRANS
    finally:
        for worker in workers:
            worker.close()


def test_fast_multiplicity_refusal_is_orientation_asymmetric(database, loader_binary):
    """The parallel path refuses fan-out under target max 1, as H1 does."""
    install_copy_store(database, _docs_model_with_target_multiplicity({'min': 0, 'max': 1}))
    workers = open_workers(database, 2)
    try:
        with pytest.raises(BulkLoadRefused) as caught:
            load_parallel(database, workers,
                          lambda xid: multiplicity_segments(database, xid, 'fan_out'),
                          max_workers=2)
        assert caught.value.reason == 'BULK_MULTIPLICITY'
        assert catalog_counts_empty(database)
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    finally:
        for worker in workers:
            worker.close()


def test_fast_second_worker_start_failure_joins_first(database, monkeypatch):
    install_copy_store(database)
    before = surface_shape(database)
    # The failure occurs before rendering any segments. Skip the loader preflight,
    # but run the generation begin, reservation and abort on PostgreSQL.
    monkeypatch.setattr(_bulk_load_parallel, 'preflight_installed_store', lambda *_: None)
    queue = _UnitQueue(1024)
    monkeypatch.setattr(_bulk_load_parallel, '_UnitQueue', lambda _: queue)
    started = []
    start = threading.Thread.start

    def fail_second_start(thread):
        if thread.name == 'truss-bulk-copy-worker-1':
            raise RuntimeError('injected worker start failure')
        start(thread)
        if thread.name == 'truss-bulk-copy-worker-0':
            started.append(thread)

    def no_segments(xid):
        pytest.fail('segments were requested after worker startup failed')

    monkeypatch.setattr(threading.Thread, 'start', fail_second_start)
    workers = open_workers(database, 2)
    try:
        with pytest.raises(RuntimeError, match='injected worker start failure'):
            load_parallel(database, workers, no_segments, max_workers=2, max_queue_bytes=1024)
        assert len(started) == 1
        assert not started[0].is_alive()
        assert database.execute(
            'SELECT state, generation FROM truss.graph_bulk_load').fetchone() == ('failed', 1)
        assert surface_shape(database) == before
        assert all(worker.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                   for worker in workers)
    finally:
        queue.fail()
        for thread in started:
            thread.join(timeout=5)
        for worker in workers:
            worker.close()


def test_fast_refuses_nonempty_or_reserved_store(database, loader_binary):
    """Non-empty and orphan-reserved stores refuse before a single segment renders."""
    install_copy_store(database)
    workers = open_workers(database, 1)
    try:
        first = load_parallel(database, workers,
                              lambda xid: fast_corpus(database, xid, objects=2))
        assert first.units == 6

        rendered = []

        def spy(xid):
            rendered.append(xid)
            raise AssertionError('segments must not render on a refused begin')

        # Non-empty store: the guard is already loaded at another generation.
        with pytest.raises(psycopg.Error, match='BULK_GRAPH_NOT_EMPTY'):
            load_parallel(database, workers, spy)
        assert not rendered
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)

        # Reserved store: stand in a loading generation whose owner holds no lock.
        database.execute(
            "UPDATE truss.graph_bulk_load SET state='loading', generation=7,"
            " owner_pid=424242, publishing_xid=NULL, finished_at=NULL"
            ' WHERE singleton_id=1')
        with pytest.raises(psycopg.Error, match='BULK_LOAD_ORPHAN'):
            load_parallel(database, workers, spy)
        assert not rendered
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)
        reserved = database.execute(
            "SELECT state, generation FROM truss.graph_bulk_load WHERE singleton_id=1"
        ).fetchone()
        assert reserved == ('loading', 7)
    finally:
        for worker in workers:
            worker.close()


def test_fast_non_autocommit_controller_commits_begin(database, loader_binary):
    """A psycopg-default controller commits begin itself; workers see the loading row.

    psycopg defaults to explicit transactions, so a bare execute opens an implicit
    transaction unless the module commits its own probe blocks. Without that,
    `begin` becomes a savepoint inside the controller's still-open transaction:
    workers refuse with BULK_NOT_LOADING and the session holds its locks until the
    caller rolls back.
    """
    install_copy_store(database)
    before = surface_shape(database)
    controller = psycopg.connect(database.info.dsn, options='-c statement_timeout=30000')
    try:
        assert controller.autocommit is False
        workers = open_workers(controller, 2)
        try:
            report = load_parallel(controller, workers,
                                   lambda xid: fast_corpus(controller, xid, objects=2))
            assert report.generation == 1
            assert report.units == 6
            # The session returned to idle holding no transaction or table locks.
            assert controller.info.transaction_status is psycopg.pq.TransactionStatus.IDLE
            observer = psycopg.connect(database.info.dsn, autocommit=True,
                                       options='-c statement_timeout=5000 -c lock_timeout=2000')
            try:
                state = observer.execute(
                    'SELECT state, generation FROM truss.graph_bulk_load WHERE singleton_id=1'
                ).fetchone()
                assert state == ('loaded', 1)
                assert observer.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)
                assert observer.execute(
                    'SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
            finally:
                observer.close()
            assert surface_shape(database) == before
        finally:
            for worker in workers:
                worker.close()
    finally:
        controller.close()


def test_fast_failed_publication_commit_aborts(database, loader_binary, monkeypatch):
    """A publication COMMIT that never lands still aborts, never stays loading.

    The review's scenario injects an OperationalError at the point the publication
    COMMIT would be sent: the command never reaches the server, so none of the
    publish transaction's work becomes durable and the server-side transaction stays
    open until settled. The owning session must still settle the dead transaction and
    abort the generation -- truncated tables, restored surface, inert store -- rather
    than mark the generation published before its commit landed and skip the abort,
    leaving it loading with the indexes dropped. A deferrable constraint trigger
    cannot model this: its event queues inside runtime_graph_bulk_end and surfaces
    during that statement, before the driver marks the publication landed.
    """
    install_copy_store(database)
    before = surface_shape(database)
    flags = {'armed': False, 'failures': 0}

    real_execute = psycopg.Connection.execute
    real_exec_command = psycopg.Connection._exec_command

    def fake_execute(self, query, params=None, **kwargs):
        result = real_execute(self, query, params, **kwargs)
        if 'runtime_graph_bulk_end' in str(query):
            # bulk_end has landed inside the open publish transaction; the
            # enclosing COMMIT is the next commit command and must fail.
            flags['armed'] = True
        return result

    def fake_exec_command(self, command, *args, **kwargs):
        if flags['armed'] and command == b'COMMIT':
            flags['armed'] = False
            flags['failures'] += 1
            # Fail before the COMMIT is sent, exactly like the review's injection.
            raise psycopg.OperationalError('injected publication commit failure')
        return real_exec_command(self, command, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, 'execute', fake_execute)
    monkeypatch.setattr(psycopg.Connection, '_exec_command', fake_exec_command)
    workers = open_workers(database, 1)
    try:
        with pytest.raises(psycopg.OperationalError,
                           match='injected publication commit failure'):
            load_parallel(database, workers,
                          lambda xid: fast_corpus(database, xid, objects=2))
        assert flags['failures'] == 1
        # The owning session settled the dead commit and aborted the generation in
        # its own committed transaction.
        state = database.execute(
            'SELECT state, generation FROM truss.graph_bulk_load WHERE singleton_id=1'
        ).fetchone()
        assert state == ('failed', 1)
        assert catalog_counts_empty(database)
        assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
        assert surface_shape(database) == before
        assert database.info.transaction_status is psycopg.pq.TransactionStatus.IDLE
        # No lingering locks: another session reads the store freely.
        observer = psycopg.connect(database.info.dsn, autocommit=True,
                                   options='-c statement_timeout=5000 -c lock_timeout=2000')
        try:
            assert observer.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)
            assert observer.execute(
                'SELECT state, generation FROM truss.graph_bulk_load WHERE singleton_id=1'
            ).fetchone() == ('failed', 1)
        finally:
            observer.close()
        for worker in workers:
            assert worker.closed is False
    finally:
        for worker in workers:
            worker.close()


def test_queue_empty_units_charge_against_bound():
    """Zero-length units still consume bound bytes; empty chunks cannot grow memory."""
    queue = _UnitQueue(max_bytes=4)
    for _ in range(4):
        assert queue.put(('object', [], 0)) is True
    blocked = threading.Thread(target=lambda: queue.put(('edge', [], 0)), daemon=True)
    blocked.start()
    blocked.join(timeout=0.5)
    assert blocked.is_alive(), 'an empty unit must hold the producer at the byte bound'
    assert queue.get()[0] == 'object'  # freeing one slot wakes the producer
    blocked.join(timeout=2.0)
    assert not blocked.is_alive()


def test_queue_strands_workers_after_failure():
    """A recorded failure strands waiting workers instead of handing them queued work."""
    queue = _UnitQueue(max_bytes=1024)
    assert queue.put(('object', [b'a'], 1)) is True
    assert queue.put(('edge', [b'b'], 1)) is True
    queue.fail()
    assert queue.get() is None
    assert queue.get() is None


def test_queue_failure_races_a_blocked_consumer():
    """A consumer parked in ``get`` on an empty queue must not take a unit enqueued
    moments before the failure: no worker may start a COPY after cancellation."""
    queue = _UnitQueue(max_bytes=1024)
    entering = threading.Event()
    handed: list = []

    def consume():
        entering.set()
        handed.append(queue.get())

    worker = threading.Thread(target=consume)
    worker.start()
    assert entering.wait(timeout=5)
    sleep(0.05)  # let the consumer park inside get's condition wait
    assert queue.put(('object', [b'x'], 1)) is True
    queue.fail()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert handed == [None]
