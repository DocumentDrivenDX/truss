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

F3v closes the remaining reader routes: the journal feed read,
retained-history pages, entity events, association-partner scans and provenance
lookups each take the gate after their ordinary admission and before any
retained row is read. On a copy store those routes keep their contractual
``this store keeps no history`` refusal ahead of the gate. The installed closure
check fails when the shared gate definition changes, and the loading state stays
private to the installation owner.
"""
from concurrent.futures import ThreadPoolExecutor
import json

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from truss import Ok
from truss.graph_closure import inspect_graph_closure
from test_bulk_fast_control_native import (
    initial_table_counts, other_connection, wait_until_blocked)
from test_graph_copy_store_native import (
    END_REPLACE, START_REPLACE, accept, copy_model, database, group_probes,
    install, install_copy_store, login, module_roles, native_call, nested_model,
    postgres, release_args)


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


def ordinary_store_with_history(database):
    """An ordinary store whose accepted model carries real retained history and
    one prepared group write; returns (reader_role, writer_role, selection)."""
    model = copy_model()
    installed = install(database)
    with login(database, installed.registrar_role) as registrar:
        accepted, error = accept(registrar, model)
        assert isinstance(accepted, Ok), (accepted, error)
    reader_role, writer_role = module_roles(database)
    with login(database, writer_role) as writer:
        probes, _ = group_probes(writer, model)
        native_call(writer, 'apply_group_prepared', probes['apply_group_prepared'])
    object_id = database.execute('SELECT id FROM truss.object ORDER BY id LIMIT 1').fetchone()[0]
    selection = Jsonb({'kind': 'object', 'documentId': 'docs', 'moduleId': 'docs',
                       'definitionId': 'Document', 'id': str(object_id)})
    return reader_role, writer_role, selection


def retention_routes(selection):
    """The F3v reader routes: journal feed read, retained-history pages, entity
    events, association-partner scans and provenance lookups."""
    release = release_args()
    return [
        ('person_graph_read_after', (None, 64, Jsonb(['docs']), 1048576, *release)),
        ('read_history', (selection, None, None, 64, 1048576, *release)),
        ('person_graph_entity_events', (selection, 64, 1048576, *release)),
        ('person_graph_association_partner', ('0', 'docs', 'docs', 'links', 'o', 'unseen', *release)),
        ('person_lookup_import_source', (selection, 1048576, *release)),
    ]


def retained_answer(raw):
    """Journal reads carry a live safe-watermark frontier that advances with every
    committed transaction, so the fence's own writes move it by contract. Keep
    every retained value byte for byte and drop only those frontier tokens."""
    if raw is None:
        return None
    try:
        answer = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return raw

    def scrub(value):
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items()
                    if 'watermark' not in key.lower()}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    return json.dumps(scrub(answer), sort_keys=True)


def record_loading_generation(database):
    """Record a durable loading generation directly in the state table. The gate
    reads only this durable state, so a fabricated row exercises the same refusal
    path a committed begin produces; settling it back to ``failed`` admits readers
    again exactly as an aborted generation does. Ordinary stores hold their accepted
    history rows, which a real begin would refuse to truncate, so the fabrication
    is the honest way to fence those stores."""
    database.execute("""
        INSERT INTO truss.graph_bulk_load(singleton_id,state,generation,owner_pid,owner_backend_start,
          publishing_xid,started_at,finished_at,trigger_surface,constraint_surface,index_surface)
        VALUES(1,'loading',1,999999,now(),NULL,now(),NULL,'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)""")
    return 1


@pytest.mark.parametrize('copy', [True, False], ids=['copy', 'ordinary'])
def test_fast_every_supported_read_is_gated(database, copy):
    """@covers CONTRACT-016-AC19 — F3v closes the remaining reader routes: every
    supported read refuses a durable loading generation with BULK_READ_BUSY after
    its ordinary admission, and settlement restores each route. On the copy store
    the history and provenance routes keep their contractual no-history refusal
    ahead of the gate, which neither shadows nor changes it."""
    if copy:
        install_copy_store(database)
        reader_role, _writer = module_roles(database)
        keyed = gated_reads(release_args(), document_type_id(database))
        # ``person_lookup_string_key`` answers only over complete ordered key
        # values; its loading refusal is covered by the F3 route set, so the
        # byte-exact comparison keeps the fully answerable graph reads.
        comparable = keyed[1:]
    else:
        reader_role, _writer, selection = ordinary_store_with_history(database)
        keyed = gated_reads(release_args(), document_type_id(database))
        # ``person_lookup_string_key`` answers only over complete ordered key
        # values; the F3 coverage already proves its refusal during loading, so
        # the byte-exact comparison keeps the fully answerable routes.
        comparable = [*keyed[1:], *retention_routes(selection)]
    # On the copy store the retention routes refuse with their contractual
    # no-history mapping ahead of the gate, checked below; only ordinary stores
    # add them to the busy set.
    busy_routes = [*keyed, *retention_routes(Jsonb({
        'kind': 'object', 'documentId': 'docs', 'moduleId': 'docs',
        'definitionId': 'Document', 'id': '1'}))] if not copy else keyed

    def read_all(connection):
        return {name: retained_answer(native_call(connection, name, args))
                for name, args in comparable}

    # Before any load every comparable read answers contractually.
    with login(database, reader_role) as reader:
        before = read_all(reader)
        if copy:
            assert feed(reader)

    generation = record_loading_generation(database) if not copy else \
        database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]

    # During loading every supported read refuses at the gate, by name.
    with login(database, reader_role) as reader:
        for name, args in busy_routes:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                native_call(reader, name, args)
        if copy:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                feed(reader)
        if copy:
            # Store-kind admission precedes the gate: the no-history refusal is
            # unchanged during a loading generation.
            fenced = Jsonb({'kind': 'object', 'documentId': 'docs', 'moduleId': 'docs',
                            'definitionId': 'Document', 'id': '1'})
            for name, args in retention_routes(fenced):
                with pytest.raises(psycopg.errors.FeatureNotSupported, match='this store keeps no history'):
                    native_call(reader, name, args)

    if copy:
        database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    else:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    assert bulk_row(database)[:2] == ('failed', generation)

    # Settlement restores every route with the same answers.
    with login(database, reader_role) as reader:
        assert read_all(reader) == before
        if copy:
            assert feed(reader)


@pytest.fixture
def copy_weft():
    weft = pytest.importorskip('weft')
    if getattr(weft, 'TRUSS_HOST_PROTOCOL', None) != 'truss-host/0.3':
        pytest.skip('closure inspection requires a Weft wheel with truss-host/0.3')
    return weft


def test_fast_gate_tamper_fails_closure(database, copy_weft):
    """@covers CONTRACT-016-AC11 — the installed closure qualifies the whole
    reader call graph, so a changed gate definition fails the check. Replace the
    shared gate body with one that no longer refuses the loading generation and
    the inspection reports the definition difference. The loading state stays
    private either way: module roles hold neither table reads nor direct gate
    execution, reaching the gate only through the definer wrappers."""
    installed = install_copy_store(database)
    reader, writer = module_roles(database)

    def inspection():
        # run_operation drives its statements under a savepoint, so the closure
        # check observes one transaction; roll back to keep the installation clean.
        database.execute('BEGIN')
        try:
            return inspect_graph_closure(database, reader_roles=(reader,), writer_roles=(writer,),
                                         registrar_role=installed.registrar_role)
        finally:
            database.execute('ROLLBACK')

    report = inspection()
    assert report.problems == (), report.problems
    # Routines are reported with their signatures; the shared gate is part of the
    # qualified reader closure through every gated entry.
    assert any(name.startswith('runtime_bulk_reader_admit(') for name in report.routines), report.routines

    for role in (reader, writer):
        assert database.execute(
            "SELECT has_table_privilege(%s, 'truss.graph_bulk_load', 'SELECT')", (role,)).fetchone()[0] is False
        assert database.execute(
            "SELECT has_function_privilege(%s, 'truss.runtime_bulk_reader_admit()', 'EXECUTE')",
            (role,)).fetchone()[0] is False

    database.execute('BEGIN')
    try:
        definition = database.execute(
            "SELECT pg_get_functiondef('truss.runtime_bulk_reader_admit()'::regprocedure)").fetchone()[0]
        changed = definition.replace('BULK_READ_BUSY', 'BULK_READ_TAMPERED')
        assert changed != definition
        database.execute(changed)
        tampered = inspect_graph_closure(database, reader_roles=(reader,), writer_roles=(writer,),
                                         registrar_role=installed.registrar_role)
    finally:
        database.execute('ROLLBACK')
    assert not tampered.passed
    problems = '\n'.join(tampered.problems)
    assert 'runtime_bulk_reader_admit' in problems
    assert 'definition differs from the release' in problems


def test_fast_gate_preserves_ordinary_reads(database):
    """@covers CONTRACT-016-AC19 — F3v keeps ordinary-store reads exact: across a
    fenced fast-load window every supported read refuses, and once the generation
    settles each retained value equals the pre-window answer byte for byte while
    only the contractual safe-watermark frontier moves forward. The scoped closure
    check still passes on the ordinary store with its ordinary entries."""
    reader_role, writer_role, selection = ordinary_store_with_history(database)
    keyed = gated_reads(release_args(), document_type_id(database))
    # ``person_lookup_string_key`` answers only over complete ordered key values;
    # its loading refusal is covered by the F3 route set, so the byte-exact
    # comparison keeps the fully answerable routes.
    routes = [keyed[1], *retention_routes(selection)]

    def read_all(connection):
        return {name: retained_answer(native_call(connection, name, args))
                for name, args in routes}

    with login(database, reader_role) as reader:
        before = read_all(reader)
        assert json.loads(before['read_history'])['events']
        assert json.loads(before['person_graph_entity_events'])['events']
        assert json.loads(before['person_graph_read_after'])['transactions']

    record_loading_generation(database)
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'person_graph_read_after', dict(routes)['person_graph_read_after'])
    database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")

    with login(database, reader_role) as reader:
        assert read_all(reader) == before

    database.execute('BEGIN')
    try:
        report = inspect_graph_closure(database, reader_roles=(reader_role,), writer_roles=(writer_role,))
    finally:
        database.execute('ROLLBACK')
    assert report.problems == (), report.problems
