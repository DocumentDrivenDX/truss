# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice H2: crash and cleanup tests for the single-transaction load driver.

A failure injected right after each phase of ``load_single_transaction`` rolls
the whole load back to the empty graph with the write surface intact, and the
graph still accepts its next load. A writer whose connection is terminated from
another connection mid-COPY or mid-DDL leaves the same empty graph and intact
surface behind. A reader blocks on the dropped-object locks until commit and
then sees the whole graph, and a second writer is refused by the advisory lock
while a load holds it. Invented rows only."""
import re
import threading
import time
from hashlib import sha256

import psycopg
import pytest

from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_driver import WRITER_LOCK_KEY, load_single_transaction
from test_graph_copy_store_native import database, install_copy_store, postgres  # noqa: F401  (pytest fixtures)
from test_bulk_load_driver_native import (NS_BYTES, KEY_BYTES, _bytea,  # noqa: F401
                                          object_line, segments_for, surface_shape)
from test_bulk_load_process_native import loader_binary  # noqa: F401 -- builds the crate; skips without it

WRITTEN = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')


class CrashInjected(Exception):
    """Stands in for a process death right after one phase completed."""


class CrashingConnection:
    """Delegates to a real connection but raises once the chosen statement returns."""

    def __init__(self, inner, trigger):
        self._inner, self._trigger = inner, trigger

    def execute(self, query, *args, **kwargs):
        cursor = self._inner.execute(query, *args, **kwargs)
        if self._trigger(str(query)):
            raise CrashInjected(str(query)[:60])
        return cursor

    def __getattr__(self, name):
        return getattr(self._inner, name)


# One trigger per phase of load_single_transaction, fired after the phase ran.
# Matching is by substring because str() of a composed query is its repr.
PHASE_TRIGGERS = {
    'copy-begin': lambda text: 'runtime_graph_copy_begin' in text,
    'drop-surface': lambda text: 'DROP CONSTRAINT' in text or 'DROP INDEX' in text,
    'deferred-checks': lambda text: 'SET CONSTRAINTS ALL IMMEDIATE' in text,
    'index-build': lambda text: re.search(r'CREATE (UNIQUE )?INDEX', text) is not None,
    'constraint-readd': lambda text: 'ADD CONSTRAINT' in text,
    'analyze': lambda text: 'ANALYZE' in text,
    'copy-end': lambda text: 'runtime_graph_copy_end' in text,
}


def _written_counts(connection):
    return {table: connection.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0]
            for table in (*WRITTEN, 'object_key_reservation_bucket')}


def _writer_lock_held(connection):
    return connection.execute(
        'SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype=$$advisory$$ '
        'AND classid=%s AND objid=%s AND granted', WRITER_LOCK_KEY).fetchone() == (1,)


def _surface_locked(connection):
    """True once some backend holds ACCESS EXCLUSIVE on truss.object, the state
    in which a reader select on the graph blocks until that backend commits."""
    return connection.execute(
        'SELECT count(*) FROM pg_catalog.pg_locks WHERE locktype=$$relation$$ AND granted '
        'AND mode=$$AccessExclusiveLock$$ AND relation=$$truss.object$$::regclass '
        "AND pid=(SELECT pid FROM pg_catalog.pg_stat_activity WHERE application_name='h2-holder')"
    ).fetchone() == (1,)


def _wait_until(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _graph_facts(connection):
    """Catalog facts for the invented graph. Read before the load starts: dropping
    a foreign key into a catalog table locks that table ACCESS EXCLUSIVE until
    commit, so a separate connection cannot read the catalog mid-load (by design:
    readers block and see everything only at commit)."""
    type_id = connection.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    rev = connection.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    key_num = connection.execute('SELECT min(key_num) FROM truss.key_def WHERE type_id=%s',
                                 (type_id,)).fetchone()[0]
    rel_type_id = connection.execute("SELECT rel_type_id FROM truss.rel_def WHERE rel_id='links'").fetchone()[0]
    return type_id, rev, key_num, rel_type_id


def _rendered_segments(facts, xid):
    """The H1 segment shape rendered from facts read before the load locked the
    schema (a foreign key dropped into a catalog table locks that table ACCESS
    EXCLUSIVE until commit, so nothing may read the catalog mid-load)."""
    type_id, rev, key_num, rel_type_id = facts
    guard_ns, guard_key = sha256(NS_BYTES).hexdigest(), sha256(KEY_BYTES).hexdigest()
    return [
        ('object', [object_line(900001, type_id, rev, 'first'),
                    object_line(900002, type_id, rev, 'second')]),
        ('key_bucket_guard', [f'{_bytea(bytes.fromhex(guard_ns))}\t'
                              f'{_bytea(bytes.fromhex(guard_key))}\t0\n']),
        ('object_key_bucket', [f'920001\t{type_id}\t{key_num}\t900001\t{_bytea(NS_BYTES)}\t'
                               f'{_bytea(KEY_BYTES)}\t{_bytea(b"{\"project\": \"scope\"}")}\n']),
        ('graph_copy_item', [f'node\t{type_id}\t{_bytea(KEY_BYTES)}\tt\t900001\t\\N\t1\t{xid}\t'
                             '{"node": {"type": ["docs", "docs", "Document"], "key": ["d-1"]}}\n']),
        ('edge', [f'910001\t{rel_type_id}\t900001\t{type_id}\t900002\t{type_id}\to-1\t{rev}\n']),
    ]


def _paused_loader(proceed, facts):
    """The same segments, held until the test releases the loader."""

    def paused_loader(xid):
        assert proceed.wait(timeout=60)
        return _rendered_segments(facts, xid)
    return paused_loader


@pytest.mark.parametrize('phase', sorted(PHASE_TRIGGERS))
def test_a_failure_after_any_phase_leaves_the_empty_graph(database, phase, loader_binary):
    install_copy_store(database)
    before = surface_shape(database)
    crashing = CrashingConnection(database, PHASE_TRIGGERS[phase])
    with pytest.raises(CrashInjected):
        load_single_transaction(crashing, lambda xid: segments_for(database, xid))
    assert all(count == 0 for count in _written_counts(database).values())
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before  # every dropped index and constraint came back
    report = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert report.receipts['object'].rows == 2  # the graph still accepts its next load


def test_a_reader_blocks_until_commit_and_then_sees_the_whole_graph(database, loader_binary):
    install_copy_store(database)
    facts = _graph_facts(database)
    proceed = threading.Event()
    errors = []

    def run_load():
        try:
            load_single_transaction(psycopg.connect(database.info.dsn, application_name='h2-holder'),
                                    _paused_loader(proceed, facts))
        except BaseException as exc:  # surfaced on the main thread below
            errors.append(exc)

    holder = threading.Thread(target=run_load)
    holder.start()
    assert _wait_until(lambda: _writer_lock_held(database)), 'the load never took the writer lock'
    assert _wait_until(lambda: _surface_locked(database)), 'the load never locked the write surface'

    reader = psycopg.connect(database.info.dsn, application_name='h2-reader',
                             options='-c statement_timeout=30000')
    seen = {}

    def read():
        try:
            seen['rows'] = reader.execute(
                "SELECT props->>'title' FROM truss.object ORDER BY id").fetchall()
        except BaseException as exc:
            errors.append(exc)

    reading = threading.Thread(target=read)
    reading.start()
    blocked = _wait_until(lambda: database.execute(
        "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE application_name='h2-reader' "
        "AND wait_event_type='Lock'").fetchone() == (1,))
    proceed.set()
    holder.join(timeout=60)
    reading.join(timeout=60)
    reader.close()
    assert not errors and not holder.is_alive() and not reading.is_alive()
    assert blocked, 'the reader never blocked on the load locks'
    assert seen.get('rows') == [('first',), ('second',)]


def test_a_second_writer_is_refused_while_a_load_holds_the_lock(database, loader_binary):
    install_copy_store(database)
    facts = _graph_facts(database)
    proceed = threading.Event()
    errors = []
    holder_connection = psycopg.connect(database.info.dsn, application_name='h2-holder')

    def run_load():
        try:
            load_single_transaction(holder_connection, _paused_loader(proceed, facts))
        except BaseException as exc:
            errors.append(exc)

    holder = threading.Thread(target=run_load)
    holder.start()
    assert _wait_until(lambda: _writer_lock_held(database)), 'the load never took the writer lock'

    rival = psycopg.connect(database.info.dsn)
    try:
        with pytest.raises(BulkLoadRefused) as caught:
            load_single_transaction(rival, lambda xid: [])
        assert caught.value.reason == 'BULK_WRITER_BUSY'
        # The refusal fires at the lock gate before any statement touches a table,
        # so the committed load below is the only writer this database ever saw.
    finally:
        rival.close()
    proceed.set()
    holder.join(timeout=60)
    holder_connection.close()
    assert not errors and not holder.is_alive()
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)

WRITER_APP = 'h2-disconnected'


def _writer_activity(connection):
    """(pid, wait_event_type, query) of the load's writer backend, if registered."""
    return connection.execute(
        'SELECT pid, wait_event_type, query FROM pg_catalog.pg_stat_activity '
        'WHERE application_name=%s', (WRITER_APP,)).fetchone()


@pytest.mark.parametrize('phase', ('mid-copy', 'mid-ddl'))
def test_a_disconnected_writer_rolls_the_load_back_to_the_empty_graph(database, phase, loader_binary):
    """Real connection loss instead of an exception raised on a live connection:
    another connection terminates the writer while its COPY stream holds delivered
    rows (mid-copy) or while its DDL waits on a lock taken by that other
    connection (mid-ddl). The aborted transaction must leave the empty graph with
    the full write surface intact, and the graph must still accept its next load."""
    install_copy_store(database)
    before = surface_shape(database)
    facts = _graph_facts(database)
    arrived = threading.Event()   # set once the first COPY chunk reached the wire
    proceed = threading.Event()   # released after the kill so the client notices
    errors, completed = [], []

    def segments_loader(xid):
        return _rendered_segments(facts, xid)

    def stalled_loader(xid):
        segments = _rendered_segments(facts, xid)
        table, rows = segments[0]

        def stalled():
            yield rows[0]
            arrived.set()
            proceed.wait(timeout=60)  # held mid-COPY until the killer runs below
            yield from rows[1:]

        return [(table, stalled()), *segments[1:]]

    def run_load():
        connection = psycopg.connect(database.info.dsn, application_name=WRITER_APP)
        try:
            completed.append(load_single_transaction(connection,
                                                     stalled_loader if phase == 'mid-copy' else segments_loader))
        except BaseException as exc:  # surfaced on the main thread below
            errors.append(exc)
        finally:
            connection.close()

    blocker = None
    if phase == 'mid-ddl':
        # Hold a shared lock on truss.object first, so the load's first DROP of an
        # object constraint queues behind it: the writer sits mid-DDL, blocked.
        blocker = psycopg.connect(database.info.dsn)
        blocker.execute('LOCK TABLE truss.object IN ACCESS SHARE MODE')

    holder = threading.Thread(target=run_load)
    holder.start()
    if phase == 'mid-copy':
        assert _wait_until(arrived.is_set), 'the first COPY chunk never reached the wire'
        assert _wait_until(lambda: (_row := _writer_activity(database)) is not None
                           and str(_row[2]).startswith('COPY') and 'object' in str(_row[2])), \
            'the backend never showed an open COPY FROM STDIN'
    else:
        assert _wait_until(lambda: (_row := _writer_activity(database)) is not None
                           and _row[1] == 'Lock'), 'the load never blocked mid-DDL'

    row = _writer_activity(database)
    assert row is not None, 'the writer backend disappeared before the kill'
    assert database.execute('SELECT pg_catalog.pg_terminate_backend(%s)', (row[0],)).fetchone() == (True,)
    proceed.set()
    holder.join(timeout=60)
    if blocker is not None:
        blocker.close()
    assert not holder.is_alive()
    assert not completed, 'a terminated writer must not report a load'
    assert errors and all(isinstance(exc, psycopg.Error) for exc in errors), errors
    assert all(count == 0 for count in _written_counts(database).values())
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before  # every dropped index and constraint came back
    assert _writer_activity(database) is None  # the killed backend is gone
    report = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert report.receipts['object'].rows == 2  # the graph still accepts its next load
