# SPDX-License-Identifier: MIT OR Apache-2.0
"""F3/F3f reader-gate native coverage over a durable fast load.

Keyed lookups, edge-by-key reads and incident-edge scans take the shared worker
barrier after authorization and hold it until the transaction ends. Begin
waits for admitted readers before entering loading. The gate checks durable
state after taking the barrier and refuses a loading generation with
``BULK_READ_BUSY`` (SQLSTATE 55P03). Reads resume after settlement. Person
entrypoints require READ COMMITTED before reaching the gate.

F3f extends the same gate to the streaming copy feed: ``person_graph_changes``
and the directly granted ``graph_changes`` check module membership before the
gate. Authorized calls refuse a loading generation before any part row or final
position, while ``graph_changes_answer`` still runs as one statement so
authorization, visibility, rows and positions share one snapshot. An aborted
generation leaves no partial publication observable and keeps previously issued
positions contractually valid.
"""
from concurrent.futures import ThreadPoolExecutor
import json

import psycopg
import pytest
from psycopg import sql

from test_bulk_fast_control_native import (
    initial_table_counts, other_connection, wait_until_blocked)
from test_graph_copy_store_native import (
    END_REPLACE, START_REPLACE, database, install_copy_store, login, module_roles,
    native_call, nested_model, postgres, release_args)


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


def feed(connection, after=None):
    """The streaming copy feed through the public person entrypoint."""
    rows = connection.execute('SELECT * FROM truss.person_graph_changes(%s,%s,%s)',
                              (after, *release_args()))
    return [json.loads(row) for row, in rows]


def direct_feed(connection, after=None):
    """The same feed through the directly granted routine (no person wrapper)."""
    rows = connection.execute('SELECT * FROM truss.graph_changes(%s,%s,%s)',
                              (after, *release_args()))
    return [json.loads(row) for row, in rows]


def copy_item(connection, xid_text, key, item):
    connection.execute("""
        INSERT INTO truss.graph_copy_item(kind,type_id,key_bytes,live,version,xid,item)
        VALUES('node',1,%s,true,1,%s::xid8,%s)""", (key.encode(), xid_text, json.dumps(item)))


def publish_generation(database, generation, item):
    """Reserve the publishing xid, commit one worker COPY item under it and end
    inside the same still-open transaction; the caller's COMMIT is publication."""
    with database.transaction():
        reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
        with other_connection(database) as worker:
            with worker.transaction():
                assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)',
                                      (generation,)).fetchone() == (generation,)
                copy_item(worker, str(reserved), 'f3f-' + str(generation), item)
        assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)',
                                (generation,)).fetchone() == (reserved,)
    return reserved


@pytest.mark.parametrize(('call', 'cross_module'), [
    pytest.param(feed, True, id='person-cross-module'),
    pytest.param(direct_feed, True, id='direct-cross-module'),
    pytest.param(direct_feed, False, id='direct-non-member'),
])
def test_fast_changes_refuses_unauthorized_reader(database, call, cross_module):
    """@covers CONTRACT-006-change-feed — refusal does not disclose load state."""
    install_copy_store(database, nested_model())
    module_roles(database)
    items_reader, _writer = module_roles(database, 'items')
    with login(database, *((items_reader,) if cross_module else ())) as reader:
        # Give the login EXECUTE directly, without conferring module membership.
        grant = sql.SQL('GRANT EXECUTE ON FUNCTION truss.graph_changes(text,text,text) TO {}')
        revoke = sql.SQL('REVOKE EXECUTE ON FUNCTION truss.graph_changes(text,text,text) FROM {}')
        role = sql.Identifier(reader.info.user)
        if not cross_module:
            database.execute(grant.format(role))
        try:
            denied = [{'outcome': 'refused', 'reason': 'authorization_denied'}]
            assert call(reader) == denied
            assert call(reader, 'truss-graph-copy/0.1:not-an-epoch') == denied

            generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
            assert bulk_row(database)[:2] == ('loading', generation)
            assert call(reader) == denied
            assert call(reader, 'truss-graph-copy/0.1:not-an-epoch') == denied
            database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
        finally:
            if not cross_module:
                database.execute(revoke.format(role))


def test_fast_changes_refuses_before_first_row(database):
    """@covers CONTRACT-006-change-feed — F3f gates the copy feed itself. With a
    committed worker COPY item staged under an open publishing xid, both entry
    paths refuse with BULK_READ_BUSY before any part row or final position can
    be streamed: not even a resume request reaches position validation. An
    aborted generation leaves the feed not_ready again."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)

    # Baseline on the empty store: the feed answers its ordinary not_ready refusal.
    with login(database, reader_role) as reader:
        assert feed(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    assert bulk_row(database)[:2] == ('loading', generation)
    with login(database, reader_role) as reader:
        with database.transaction():
            reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
            with other_connection(database) as worker:
                with worker.transaction():
                    assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)',
                                          (generation,)).fetchone() == (generation,)
                    copy_item(worker, str(reserved), 'f3f-first-row', {'node': 'streamed'})
            # The item is committed while the publishing xid is still open: the
            # generation stays loading and the feed must refuse the whole window.
            state, gen, owner_pid, publishing_xid = bulk_row(database)
            assert (state, gen, publishing_xid) == ('loading', generation, reserved)
            with reader.transaction():
                for call in (feed, direct_feed):
                    for after in (None, 'truss-graph-copy/0.1:not-an-epoch'):
                        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'), reader.transaction():
                            call(reader, after)
                # A refused statement leaves no barrier in the open transaction.
                assert database.execute("""
                    SELECT EXISTS (SELECT FROM pg_locks WHERE pid=%s AND locktype='advisory'
                        AND classid=1953658227 AND objid=1735549298 AND objsubid=2 AND granted)
                    """, (reader.info.backend_pid,)).fetchone() == (False,)

    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    assert bulk_row(database)[0] == 'failed'
    # Nothing was published by the refused load: the feed returns to its
    # ordinary pre-load contract instead of exposing the aborted items.
    with login(database, reader_role) as reader:
        assert feed(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]
        assert direct_feed(reader) == [{'outcome': 'refused', 'reason': 'not_ready'}]


def test_fast_resume_live_xid_boundary(database):
    """@covers CONTRACT-006-change-feed — retry across the live-xid boundary.
    While the publishing xid of a staged fast load is open the feed refuses;
    once that transaction commits as publication, the retried full feed streams
    every committed item plus exactly one final position, and resuming from
    that opaque position yields nothing new until a later write advances it."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    with login(database, reader_role) as reader:
        with database.transaction():
            reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
            with other_connection(database) as worker:
                with worker.transaction():
                    assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)',
                                          (generation,)).fetchone() == (generation,)
                    copy_item(worker, str(reserved), 'f3f-boundary', {'node': 'live-item'})
            # The gate holds through the open publishing xid: the live feed refuses.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                feed(reader)
            assert database.execute('SELECT truss.runtime_graph_bulk_end(%s)',
                                    (generation,)).fetchone() == (reserved,)
    assert bulk_row(database)[:2] == ('loaded', generation)

    # Retry after publication: one complete part carrying the committed item,
    # then exactly one final position closing the feed.
    with login(database, reader_role) as reader:
        answer = feed(reader)
        assert len(answer) == 2 and answer[0]['part'] == '1'
        assert answer[0]['items'] == [{'node': 'live-item'}]
        position = answer[1]['position']
        assert answer[1]['parts'] == '1' and answer[1]['items'] == '1'
        prefix = 'truss-graph-copy/0.1:'
        assert position.startswith(prefix)
        installation, epoch = database.execute(
            'SELECT i.installation_id::text, s.epoch::text FROM truss.graph_copy_state s'
            ' CROSS JOIN truss.catalog_runtime_installation i').fetchone()
        assert position == f'{prefix}{installation}:{epoch}:{int(reserved) + 1}'
        # The opaque position resumes cleanly: nothing newer was committed.
        assert feed(reader, position) == [{'position': position, 'parts': '0', 'items': '0'}]
        assert direct_feed(reader, position) == [{'position': position, 'parts': '0', 'items': '0'}]

        # A later guarded write advances the boundary past the resumed position.
        with database.transaction():
            database.execute(START_REPLACE)
            copy_item(database, database.execute('SELECT pg_current_xact_id()::text').fetchone()[0],
                      'f3f-after', {'node': 'next-write'})
            database.execute(END_REPLACE)
        newer = feed(reader, position)
        assert newer[0]['items'] == [{'node': 'next-write'}]
        assert newer[-1]['parts'] == '1'


def test_fast_changes_abort_returns_no_partial_graph(database):
    """@covers CONTRACT-006-change-feed — an aborted fast load exposes no partial
    publication. After a first generation published through the feed, a second
    generation with a committed worker item aborts mid-flight: the truncated
    surface leaves no partial publication observable, the frontier stays at the
    position issued just before the aborted load, and the old position keeps its
    contractual behavior (same prefix and epoch, valid resume token, no replay
    of aborted items)."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)

    first = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    reserved_first = publish_generation(database, first, {'node': 'first-generation'})
    with login(database, reader_role) as reader:
        answer = feed(reader)
        assert answer[0]['items'] == [{'node': 'first-generation'}]
        position = answer[1]['position']
        assert position.endswith(':' + str(int(reserved_first) + 1))
        assert feed(reader, position) == [{'position': position, 'parts': '0', 'items': '0'}]

    # Production consumes the copy surface between generations (the measure
    # scripts swap it away); drain the items under a guarded writer so the
    # next generation may begin. That write legitimately advances the feed
    # frontier; the previously issued position stays a valid resume token.
    with database.transaction():
        database.execute(START_REPLACE)
        database.execute('DELETE FROM truss.graph_copy_item')
        database.execute(END_REPLACE)
    with login(database, reader_role) as reader:
        drained = feed(reader)
        assert drained[0]['parts'] == '0' and drained[0]['items'] == '0'
        drained_position = drained[0]['position']
        assert drained_position.startswith(position.rsplit(':', 1)[0])
    second = database.execute('SELECT truss.runtime_graph_bulk_begin(%s)', (first,)).fetchone()[0]
    assert second == first + 1
    with login(database, reader_role) as reader:
        with database.transaction():
            reserved = database.execute('SELECT truss.runtime_bulk_reserve_publishing()').fetchone()[0]
            with other_connection(database) as worker:
                with worker.transaction():
                    assert worker.execute('SELECT truss.runtime_bulk_worker_admit(%s)',
                                          (second,)).fetchone() == (second,)
                    copy_item(worker, str(reserved), 'f3f-partial', {'node': 'partial-generation'})
            # Still loading with the publishing xid open: the feed refuses.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                feed(reader)
    database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (second,))
    assert bulk_row(database)[:2] == ('failed', second)

    # No partial publication is observable: the committed staged item of the
    # aborted generation is gone and no object data survived the truncation.
    assert initial_table_counts(database) == (0, 0, 0, 0, 0)
    with login(database, reader_role) as reader:
        answer = feed(reader)
        # Abort leaves the feed state untouched: the frontier keeps the position
        # issued just before the aborted load over an empty graph.
        assert answer[0]['position'] == drained_position
        assert answer[0]['parts'] == '0' and answer[0]['items'] == '0'
        # The old position keeps its contractual behavior: still a valid token
        # of the same epoch/prefix, resuming without replay or start_over.
        assert feed(reader, position) == [
            {'position': drained_position, 'parts': '0', 'items': '0'}]
        assert feed(reader, drained_position) == [
            {'position': drained_position, 'parts': '0', 'items': '0'}]
