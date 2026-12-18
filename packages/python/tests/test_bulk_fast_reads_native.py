# SPDX-License-Identifier: MIT OR Apache-2.0
"""F3 reader-gate native coverage over a durable fast load.

Keyed lookups, edge-by-key reads and incident-edge scans take the shared worker
barrier after authorization and hold it until the transaction ends. Begin
waits for admitted readers before entering loading. The gate checks durable
state after taking the barrier and refuses a loading generation with
``BULK_READ_BUSY`` (SQLSTATE 55P03). Reads resume after settlement. Person
entrypoints require READ COMMITTED before reaching the gate.
"""
from concurrent.futures import ThreadPoolExecutor
import json

import psycopg
import pytest

from test_bulk_fast_control_native import other_connection, wait_until_blocked
from test_graph_copy_store_native import (
    database, install_copy_store, login, module_roles, native_call, postgres, release_args)


def bulk_row(connection):
    return connection.execute("""
        SELECT state, generation, owner_pid, publishing_xid
        FROM truss.graph_bulk_load WHERE singleton_id=1""").fetchone()


def document_type_id(database):
    row = database.execute(
        "SELECT type_id FROM truss.type_def WHERE document_id='docs' AND element='Document'"
        " AND kind='record' AND retired_rev IS NULL ORDER BY type_id LIMIT 1").fetchone()
    assert row, 'the installed copy store exposes no Document record type'
    return row[0]


def gated_reads(rel, doc_type_id):
    """The three authorized graph reads that reach the fast-load write surface:
    a keyed string lookup, an edge-by-key point read, and a neighborhood scan."""
    return [
        ('person_lookup_string_key',
         ('docs', 'docs', 'Document', 'document-key', None, None, None, 1048576, *rel)),
        ('person_graph_edge_by_key', ('docs', 'docs', 'links', 'absent-order-key', *rel)),
        ('person_graph_incident_edges',
         (doc_type_id, doc_type_id, 'both', None, None, 100, 1048576, *rel)),
    ]


def test_fast_begin_waits_for_admitted_reader(database):
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    _, edge_args = gated_reads(release_args(), document_type_id(database))[1]

    with ThreadPoolExecutor(max_workers=1) as pool, other_connection(database) as owner:
        with database.transaction():
            # Pause just after admission, before a scan can take a relation lock
            # that would independently block begin's DDL.
            assert database.execute('SELECT truss.runtime_bulk_reader_admit()').fetchone() == (None,)
            begin = pool.submit(owner.execute, 'SELECT truss.runtime_graph_bulk_begin(0)')
            wait_until_blocked(database, owner.info.backend_pid, database.info.backend_pid)
            assert bulk_row(database) is None
        assert begin.result().fetchone() == (1,)
        assert bulk_row(owner)[:2] == ('loading', 1)

        with login(database, reader_role) as reader:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                native_call(reader, 'person_graph_edge_by_key', edge_args)

        owner.execute('SELECT truss.runtime_graph_bulk_abort(1)')


def test_fast_read_key_and_neighbors_busy(database):
    """While a generation loads, every gated graph read refuses with the named
    busy mapping before touching a write-surface table; once the generation is
    aborted the same authorized reads resume over the settled (old) graph."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    rel = release_args()
    doc_type_id = document_type_id(database)
    reads = gated_reads(rel, doc_type_id)

    # Baseline: the reads are admitted and answer over the empty pre-load graph.
    with login(database, reader_role) as reader:
        assert native_call(reader, 'person_graph_edge_by_key', reads[1][1]) is None
        assert json.loads(native_call(reader, 'person_graph_incident_edges', reads[2][1])) == {
            'more': False, 'edges': []}

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    assert bulk_row(database)[:2] == ('loading', generation)

    # Every gated surface refuses the loading generation by the same named code.
    with login(database, reader_role) as reader:
        for name, args in reads:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                native_call(reader, name, args)

    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    assert bulk_row(database)[0] == 'failed'

    # After settlement the reads are admitted again and see only the old graph.
    with login(database, reader_role) as reader:
        assert native_call(reader, 'person_graph_edge_by_key', reads[1][1]) is None
        assert json.loads(native_call(reader, 'person_graph_incident_edges', reads[2][1])) == {
            'more': False, 'edges': []}


def test_fast_preexisting_snapshot(database):
    """Read committed and repeatable read are both refused a fresh scan into a
    loading generation, so no snapshot can observe a partial load; the pre-load
    read still answers and the post-settlement read resumes over the old graph."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    rel = release_args()
    doc_type_id = document_type_id(database)
    _, incident_args = gated_reads(rel, doc_type_id)[2]

    # A read committed session reads the empty graph before any load begins.
    with login(database, reader_role) as reader:
        assert json.loads(native_call(reader, 'person_graph_incident_edges', incident_args)) == {
            'more': False, 'edges': []}

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]

    # Read committed: a new scan into the loading generation refuses by name.
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'person_graph_incident_edges', incident_args)

    # Repeatable read: the same read is fenced earlier by catalog admission,
    # which requires read committed, so an RR transaction cannot start a scan
    # nor hold a snapshot across a loading generation.
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.FeatureNotSupported, match='READ COMMITTED'):
            with reader.transaction():
                reader.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                native_call(reader, 'person_graph_incident_edges', incident_args)

    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))

    # Once the generation settles the old empty graph is readable again; nothing
    # partial was ever exposed across the loading window.
    with login(database, reader_role) as reader:
        assert json.loads(native_call(reader, 'person_graph_incident_edges', incident_args)) == {
            'more': False, 'edges': []}


def test_fast_reader_after_abort_and_publish(database):
    """Readers are fenced out while a generation loads and are fully admitted
    again after either an abort or a committed publication, which leaves the
    store queryable and able to accept the next generation."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    rel = release_args()
    doc_type_id = document_type_id(database)
    _, edge_args = gated_reads(rel, doc_type_id)[1]
    _, incident_args = gated_reads(rel, doc_type_id)[2]

    # Abort path: fence during load, recover after settlement.
    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'person_graph_incident_edges', incident_args)
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    assert bulk_row(database)[:2] == ('failed', generation)
    with login(database, reader_role) as reader:
        assert native_call(reader, 'person_graph_edge_by_key', edge_args) is None
        assert json.loads(native_call(reader, 'person_graph_incident_edges', incident_args)) == {
            'more': False, 'edges': []}

    # Publication path: begin the next generation from the failed state, publish
    # inside a read committed transaction, then confirm readers are admitted.
    published = database.execute('SELECT truss.runtime_graph_bulk_begin(%s)', (generation,)).fetchone()[0]
    assert published == generation + 1
    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)', (published,)).fetchone() == (reserved,)
    assert bulk_row(database)[:2] == ('loaded', published)

    with login(database, reader_role) as reader:
        assert native_call(reader, 'person_graph_edge_by_key', edge_args) is None
        assert json.loads(native_call(reader, 'person_graph_incident_edges', incident_args)) == {
            'more': False, 'edges': []}
