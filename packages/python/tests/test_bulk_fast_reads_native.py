# SPDX-License-Identifier: MIT OR Apache-2.0
"""F3 reader-gate native coverage over a durable fast load.

The graph read surfaces that reach the fast-load write tables refuse a loading
generation through one named host refusal (``BULK_READ_BUSY`` / SQLSTATE 55P03,
which the psycopg host maps to an observation), while ordinary authorized reads
keep working before the load begins and again once the generation settles. The
gate is taken inside each entrypoint after authorization and before the
first write-surface scan, holding the worker barrier shared for the duration of
the reading transaction so no scan crosses into a post-admission generation and
no partial load row is ever observable. Person graph reads admit only read
committed, so the gate governs read committed readers: they are refused a fresh
scan while the generation loads and answer again once it settles. A repeatable
read transaction is fenced earlier still, by catalog admission requiring read
committed, so it can neither start a scan nor carry a snapshot across the load.
"""
import json

import psycopg
import pytest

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