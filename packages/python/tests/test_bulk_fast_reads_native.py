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
retained row is read. The closure then widens to every supported reader of the
COPY surface: keyed object and edge point reads, both page routes, neighborhood
traversal and the query family share the gate behind their admission choke
points, ``graph_read_after`` authorizes every declared module of each selected
document from its original source before the gate -- including a selected
document that declares no modules, which authorizes nobody and can never skip
admission -- and provenance checks its output bound before the gate. The
condition preview takes one gate behind its per-condition inventory
authorization, so all five condition kinds answer the same refusal;
``acknowledge_feed`` takes it after consumer admission and the custody
assertion; and the mutation-group audit page takes it after store-kind history
admission and auditor enrollment, before any candidate transition journal is
materialized; and the object page validates its full cursor seal before the gate,
so a malformed or stale-context cursor still refuses by its own contract error.
On a copy store those routes keep their
contractual ``this store keeps no history`` refusal ahead of the gate. The
installed closure check fails when the shared gate definition changes, and the
loading state stays private to the installation owner.
"""
from concurrent.futures import ThreadPoolExecutor
import base64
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
    END_REPLACE, START_REPLACE, accept, adopted, copy_model, database, group_probes,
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


def extended_reads(database, rel, doc_type_id):
    """The surfaces gated beyond the F3/F3v routes: keyed object and edge point
    reads and both page routes, each carrying its exact qualified identity from
    the installed catalog."""
    type_pin = database.execute(
        "SELECT definition_pin FROM truss.runtime_owned_definition_metadata('type',%s)",
        (doc_type_id,)).fetchone()[0]
    rel_type_id = database.execute(
        "SELECT rel_type_id FROM truss.rel_def WHERE document_id='docs' AND rel_id='links'"
        " AND retired_rev IS NULL ORDER BY rel_type_id LIMIT 1").fetchone()[0]
    rel_pin = database.execute('SELECT truss.runtime_relationship_pin(%s)', (rel_type_id,)).fetchone()[0]
    identity = Jsonb({'id': '1', 'typeId': str(doc_type_id), 'definitionPin': type_pin,
                      'owner': {'documentId': 'docs', 'moduleId': 'docs'}})
    return [
        ('person_get_object', ('docs', 'docs', 'Document', 1, 1048576, *rel)),
        ('person_page_objects', ('docs', 'docs', 'Document', 64, 1048576, None, *rel)),
        ('person_get_edge', ('docs', 'docs', 'links', 1, 1048576, *rel)),
        ('person_page_edges', ('docs', 'docs', 'links', identity, 'outgoing', 64, 1048576, None, *rel)),
        # The association-partner scan now gates before its future-xid early
        # return: a loading generation refuses here instead of answering NULL.
        ('person_graph_association_partner', ('100', 'docs', 'docs', 'links', 'o', 'document-key', *rel)),
    ]


def traversal_model():
    """The copy model plus one plain directed relationship: neighborhood
    traversal admits independent, directed, non-association relationships only,
    and the shipped fixture carries a single association."""
    model = copy_model()
    source = model['modules'][0]['relationships'][0]
    plain = {key: value for key, value in source.items() if key != 'associationRecord'}
    plain['id'] = plain['name'] = 'refs'
    model['modules'][0]['relationships'].append(plain)
    return model


def test_fast_temporal_query_profiles_are_gated(database):
    """@covers CONTRACT-016-AC19 — every temporal profile route shares one
    choke point: ``query_temporal_objects``/``query_temporal_page_objects``
    call ``query_temporal_scope`` before any retained row, so each refuses a
    durable loading generation with BULK_READ_BUSY after its ordinary admission.
    One PERFORM covers the whole family; removing it fails here."""
    reader_role, _writer, _selection = ordinary_store_with_history(database)
    release = release_args()
    doc_type_id = document_type_id(database)
    with login(database, reader_role) as reader:
        raw = native_call(reader, 'person_query_temporal_binding',
                          (Jsonb(['docs']), 1000, 1000, 1048576, *release))
        bundle = json.loads(bytes(raw))
        binding = Jsonb(json.loads(bundle['bindingJson']))
        record = next(r for r in bundle['binding']['records'] if r['typeId'] == str(doc_type_id))
        requirements = Jsonb({'version': 'truss.temporal-source-guard/0.2',
                              'record': record['identity'], 'fields': []})
        routes = [
            ('person_query_temporal_objects', (binding, doc_type_id, requirements)),
            ('person_query_temporal_page_objects', (binding, doc_type_id, 'a-primary', requirements)),
        ]
        idle = {name: call_outcome(reader, name, args) for name, args in routes}

    generation = record_loading_generation(database)
    try:
        with login(database, reader_role) as reader:
            for name, args in routes:
                with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                    native_call(reader, name, args)
    finally:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    assert bulk_row(database)[:2] == ('failed', generation)
    with login(database, reader_role) as reader:
        assert {name: call_outcome(reader, name, args) for name, args in routes} == idle


def test_fast_traversal_is_gated(database):
    """@covers CONTRACT-016-AC19 — neighborhood traversal takes the gate after
    hop admission and full expansion-scope authorization and before any retained
    edge or object row is observed: over a plain directed relationship a durable
    loading generation refuses the read by name, and settlement restores the
    same answer."""
    installed = install(database)
    with login(database, installed.registrar_role) as registrar:
        accepted, error = accept(registrar, traversal_model())
        assert isinstance(accepted, Ok), (accepted, error)
    reader_role, _writer = module_roles(database)
    rel = release_args()
    doc_type_id = document_type_id(database)
    type_pin = database.execute(
        "SELECT definition_pin FROM truss.runtime_owned_definition_metadata('type',%s)",
        (doc_type_id,)).fetchone()[0]
    rel_type_id = database.execute(
        "SELECT rel_type_id FROM truss.rel_def WHERE document_id='docs' AND rel_id='refs'"
        " AND retired_rev IS NULL ORDER BY rel_type_id LIMIT 1").fetchone()[0]
    rel_pin = database.execute('SELECT truss.runtime_relationship_pin(%s)', (rel_type_id,)).fetchone()[0]
    identity = Jsonb({'id': '1', 'typeId': str(doc_type_id), 'definitionPin': type_pin,
                      'owner': {'documentId': 'docs', 'moduleId': 'docs'}})
    hop = Jsonb([{'direction': 'outgoing', 'relationship': {
        'kind': 'relationship', 'definitionPin': rel_pin,
        'owner': {'documentId': 'docs', 'moduleId': 'docs'},
        'authoredIdentity': 'refs', 'relationshipId': str(rel_type_id)}}])
    args = (identity, hop, 64, 10000, 1048576, *rel)

    def read(connection):
        return retained_answer(native_call(connection, 'person_traverse_objects', args))

    with login(database, reader_role) as reader:
        before = read(reader)

    record_loading_generation(database)
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'person_traverse_objects', args)
    database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")

    with login(database, reader_role) as reader:
        assert read(reader) == before


def build_query_binding(connection):
    """A current binding for the ``docs`` document, built through the reader's
    own admitted wrapper; binding creation observes catalog definitions only."""
    raw = connection.execute(
        'SELECT truss.person_query_binding(%s::jsonb,10000,10000,16777216,%s,%s)',
        (json.dumps(['docs']), *release_args())).fetchone()[0]
    return Jsonb(json.loads(bytes(raw))['binding'])


def query_route_ids(database):
    doc_type_id = database.execute(
        "SELECT type_id FROM truss.type_def WHERE document_id='docs' AND element='Document'"
        " AND kind='record' AND retired_rev IS NULL ORDER BY type_id LIMIT 1").fetchone()[0]
    rel_type_id = database.execute(
        "SELECT rel_type_id FROM truss.rel_def WHERE document_id='docs' AND rel_id='links'"
        " AND retired_rev IS NULL ORDER BY rel_type_id LIMIT 1").fetchone()[0]
    return (('person_query_objects', doc_type_id), ('person_query_edges', rel_type_id))


def call_outcome(connection, name, args):
    """The contractual outcome of one extended surface: either its scrubbed
    answer or the exact refusal it raises when idle. The shipped fixture's only
    relationship is an association, which the binding deliberately omits, so
    ``person_query_edges`` idles on its own selection refusal; what matters is
    that loading replaces every such outcome with the gate and settlement
    restores the original one."""
    try:
        return ('answer', retained_answer(native_call(connection, name, args)))
    except psycopg.Error as raised:
        return ('refusal', raised.sqlstate, str(raised).splitlines()[0])


@pytest.mark.parametrize('copy', [True, False], ids=['copy', 'ordinary'])
def test_fast_extended_surfaces_are_gated(database, copy):
    """@covers CONTRACT-016-AC19 — the object/edge point reads, page routes,
    neighborhood traversal and the query family's scope choke point refuse a
    durable loading generation by name after their ordinary admission, and
    settlement restores every route with identical answers."""
    if copy:
        install_copy_store(database)
        reader_role, _writer = module_roles(database)
    else:
        reader_role, _writer, _selection = ordinary_store_with_history(database)
    routes = extended_reads(database, release_args(), document_type_id(database))
    query_routes = query_route_ids(database)

    def read_all(connection):
        answers = {name: call_outcome(connection, name, args) for name, args in routes}
        binding = build_query_binding(connection)
        for name, selected in query_routes:
            try:
                answers[name] = ('answer', connection.execute(
                    sql.SQL('SELECT count(*) FROM truss.{}(%s,%s)').format(sql.Identifier(name)),
                    (binding, selected)).fetchone()[0])
            except psycopg.Error as raised:
                answers[name] = ('refusal', raised.sqlstate, str(raised).splitlines()[0])
        return answers

    # Before any load every extended surface answers contractually.
    with login(database, reader_role) as reader:
        before = read_all(reader)

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0] if copy \
        else record_loading_generation(database)

    # During loading every extended surface refuses at the gate, by name; an
    # unauthorized caller would never reach it, but the authorized reader does.
    with login(database, reader_role) as reader:
        binding = build_query_binding(reader)
        for name, args in routes:
            if copy and name == 'person_graph_association_partner':
                # A history-backed route on a copy store keeps its contractual
                # no-history refusal ahead of the gate, as for the retention
                # routes; only an ordinary store reaches BULK_READ_BUSY here.
                with pytest.raises(psycopg.errors.FeatureNotSupported,
                                   match='this store keeps no history'):
                    native_call(reader, name, args)
                continue
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                native_call(reader, name, args)
        for name, selected in query_routes:
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                reader.execute(sql.SQL('SELECT count(*) FROM truss.{}(%s,%s)').format(sql.Identifier(name)),
                               (binding, selected)).fetchone()

    if copy:
        database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    else:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    assert bulk_row(database)[:2] == ('failed', generation)

    # Settlement restores every extended surface with the same answers.
    with login(database, reader_role) as reader:
        assert read_all(reader) == before


def test_fast_feed_reads_are_gated(database):
    """@covers CONTRACT-016-AC19 — the journal feed read and its reproduction
    take the gate after consumer admission: an authorized consumer refuses a
    durable loading generation before any retained journal row is read, while a
    caller outside the consumer's membership fails closed with P1403 before and
    during the generation, so it never learns that one exists."""
    reader_role, writer_role, _selection = ordinary_store_with_history(database)
    release = release_args()
    # Register both consumers through the host API exactly as a deployment
    # does: it seeds each cursor through the store itself, binds the consumer
    # to one role, and grants that role the feed routines. The admitted reader
    # therefore reaches admission by membership alone; the outsider role holds
    # no membership in either consumer.
    with adopted(database) as (assembly, tx):
        for consumer, member in (('f3v-feed', reader_role), ('f3v-outsider', writer_role)):
            registered = assembly.register_feed_consumer_in_transaction(
                tx, consumer_id=consumer, reader_role=member)
            assert isinstance(registered, Ok), registered

    def feed_pair(connection):
        raw = native_call(connection, 'read_feed', ('f3v-feed', 65536, 16777216, *release))
        envelope = json.loads(raw)
        reproduced = native_call(connection, 'reread_feed', (
            'f3v-feed', base64.b64decode(envelope['priorBase64']), base64.b64decode(envelope['nextBase64']),
            envelope['sha256'], 65536, 16777216, *release))
        return retained_answer(raw), retained_answer(reproduced)

    with login(database, reader_role) as reader:
        before = feed_pair(reader)
        assert json.loads(before[0])['outcome'] == 'transaction'
        # The outsider role holds no membership in the consumer's reader role.
        with pytest.raises(psycopg.errors.ProgrammingError,
                           match='authorized feed consumer required'):
            native_call(reader, 'read_feed', ('f3v-outsider', 65536, 16777216, *release))

    envelope_before = json.loads(before[0])
    reread_args = ('f3v-feed', base64.b64decode(envelope_before['priorBase64']),
                   base64.b64decode(envelope_before['nextBase64']), envelope_before['sha256'],
                   65536, 16777216, *release)
    record_loading_generation(database)
    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'read_feed', ('f3v-feed', 65536, 16777216, *release))
        # Consumer admission precedes the gate, and the gate precedes the
        # reproduction's own bound checks: the refused call still refuses by name.
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            native_call(reader, 'reread_feed', reread_args)
        # Consumer admission precedes the gate: the outsider still fails closed.
        with pytest.raises(psycopg.errors.ProgrammingError,
                           match='authorized feed consumer required'):
            native_call(reader, 'read_feed', ('f3v-outsider', 65536, 16777216, *release))
    database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")

    with login(database, reader_role) as reader:
        assert feed_pair(reader) == before


@pytest.mark.parametrize('copy', [True, False], ids=['copy', 'ordinary'])
def test_fast_read_after_authorizes_before_gate(database, copy):
    """@covers CONTRACT-016-AC19 — graph_read_after authorizes every declared
    module of each selected document from its original source before the gate:
    an EXECUTE-only login and a selection matching no source document both fail
    closed with P1403 before and during a loading generation, so neither learns
    that a generation exists. On a copy store the no-history refusal keeps its
    precedence over both."""
    if copy:
        install_copy_store(database)
        reader_role, _writer = module_roles(database)
    else:
        reader_role, _writer, _selection = ordinary_store_with_history(database)
    release = release_args()
    from uuid import uuid4
    from truss.catalog_runtime import _release
    _, digest, _ = _release()
    outsider = 'person_' + uuid4().hex[:16]
    database.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(outsider)))
    database.execute(sql.SQL(
        'GRANT EXECUTE ON FUNCTION truss.graph_read_after(text,int,jsonb,int,text,text) TO {}'
    ).format(sql.Identifier(outsider)))
    try:
        with psycopg.connect(database.info.dsn, user=outsider, autocommit=True,
                             options=f'-c statement_timeout=10000 -c truss.runtime_digest={digest}') as peer:
            def call():
                return peer.execute(
                    'SELECT truss.graph_read_after(%s,64,%s,1048576,%s,%s)',
                    (None, Jsonb(['docs']), *release)).fetchone()[0]

            if copy:
                with pytest.raises(psycopg.errors.FeatureNotSupported, match='this store keeps no history'):
                    call()
            else:
                with pytest.raises(psycopg.errors.ProgrammingError,
                                   match='current feed module reader required'):
                    call()

            generation = record_loading_generation(database)

            if copy:
                # Store-kind admission stays ahead of the gate and the document loop.
                with pytest.raises(psycopg.errors.FeatureNotSupported, match='this store keeps no history'):
                    call()
                database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
            else:
                # The EXECUTE-only login never reaches the gate: the same
                # authorization failure answers before and during the generation.
                with pytest.raises(psycopg.errors.ProgrammingError,
                                   match='current feed module reader required'):
                    call()
                # A selection matching no source document fails closed too.
                with login(database, reader_role) as reader:
                    with pytest.raises(psycopg.errors.ProgrammingError,
                                       match='authorized feed document required'):
                        reader.execute(
                            'SELECT truss.graph_read_after(%s,64,%s,1048576,%s,%s)',
                            (None, Jsonb(['no-such-document']), *release)).fetchone()
                database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
                with pytest.raises(psycopg.errors.ProgrammingError,
                                   match='current feed module reader required'):
                    call()
    finally:
        database.execute(sql.SQL(
            'REVOKE EXECUTE ON FUNCTION truss.graph_read_after(text,int,jsonb,int,text,text) FROM {}'
        ).format(sql.Identifier(outsider)))
        database.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(outsider)))


def test_fast_provenance_present_ledger_is_gated(database):
    """@covers CONTRACT-016-AC19 — the provenance lookup takes its gate before
    the source-ledger branch: with a ledger row present for the entity, the call
    refuses a loading generation by name where an ungated route would answer
    through the legacy-import branch, and the output bound is validated ahead of
    the gate. Settlement restores the same contract answer."""
    reader_role, writer_role, selection = ordinary_store_with_history(database)
    release = release_args()
    object_id = database.execute('SELECT id FROM truss.object ORDER BY id LIMIT 1').fetchone()[0]
    actor_oid = database.execute('SELECT oid FROM pg_roles WHERE rolname=%s', (writer_role,)).fetchone()[0]
    # An attempt carrier plus a ledger row referencing it: the honest fabrication
    # of the present-ledger branch without running the owned import pipeline.
    with database.transaction():
        attempt_id = database.execute("""
            INSERT INTO truss.runtime_object_attempt(writer_xid,actor_oid,input_bytes,documents_bytes,request_bytes,context)
            VALUES(pg_current_xact_id(),%s,decode('7b7d','hex'),decode('7b7d','hex'),decode('7b7d','hex'),'{}')
            RETURNING id""", (actor_oid,)).fetchone()[0]
        database.execute("""
            INSERT INTO truss.runtime_import_source(entity_kind,entity_id,group_attempt_id,writer_xid,original_record,expected_source)
            VALUES('o',%s,%s,pg_current_xact_id(),decode('7b7d','hex'),'{}')""", (object_id, attempt_id))

    def call(connection, maximum_bytes=1048576):
        return native_call(connection, 'person_lookup_import_source', (selection, maximum_bytes, *release))

    with login(database, reader_role) as reader:
        # Present ledger, fabricated carrier: the legacy-import branch rejects
        # the unqualified creation deterministically.
        with pytest.raises(psycopg.Error, match='legacy singleton import creation required'):
            call(reader)

    record_loading_generation(database)
    with login(database, reader_role) as reader:
        # The gate fires before the ledger branch is ever read.
        with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
            call(reader)
        # The output bound is admission: it stays ahead of the gate.
        with pytest.raises(psycopg.errors.InvalidParameterValue, match='bounded provenance output required'):
            call(reader, 0)
    database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")

    with login(database, reader_role) as reader:
        with pytest.raises(psycopg.Error, match='legacy singleton import creation required'):
            call(reader)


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
    # The fixed host-side pin fails independently of the regenerable baseline.
    assert 'reader gate body differs from release pin' in problems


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


def preview_pins(database):
    """The catalog coordinates one condition-preview batch pins: the Document
    record type, its owned definition pin and the links relationship pin."""
    doc_type_id = document_type_id(database)
    type_pin = database.execute(
        'SELECT definition_pin FROM truss.runtime_owned_definition_metadata(%s,%s)',
        ('type', doc_type_id)).fetchone()[0]
    rel_pin, rel_type_id = database.execute("""
        SELECT d.definition_pin,r.rel_type_id FROM truss.rel_def r
        JOIN truss.runtime_definition_source d
          ON d.rev=r.definition_rev AND d.ord=r.definition_doc_ord
         AND d.doc_id=r.definition_document_id AND d.module_id=r.module AND d.element_id=r.rel_id
        WHERE r.module='docs' AND r.rel_id='links' AND r.retired_rev IS NULL
          AND d.kind='relationship' AND d.key_id=''""").fetchone()
    return doc_type_id, type_pin, rel_pin, rel_type_id


def plant_loading_sentinels(database, doc_type_id, rel_type_id):
    """Owner-inserted witnesses on the COPY surface: object 424242 keeps a
    retained sentinel property, 424245 stays its unlinked peer, and edge 424243
    links 424242 to itself, so every condition kind has something to reveal. The
    insert runs inside one guarded replace window, the only honest way to write
    the copy surface outside the bulk pipeline."""
    head = database.execute('SELECT rev FROM truss.schema_head WHERE id=1').fetchone()[0]
    with database.transaction():
        database.execute(START_REPLACE)
        database.execute("""
            INSERT INTO truss.object(id,type_id,props,retained,rev) VALUES
             (424242,%s,'{}',jsonb_build_object('sentinel-prop',
               truss.canonical_flat_cell('{"kind":"string","text":"sentinel"}'::jsonb)),%s),
             (424245,%s,'{}',NULL,%s)""", (doc_type_id, head, doc_type_id, head))
        database.execute("""
            INSERT INTO truss.edge(id,rel_type_id,source_id,source_type,target_id,target_type,rev)
            VALUES(424243,%s,424242,%s,424242,%s,%s)""", (rel_type_id, doc_type_id, doc_type_id, head))
        database.execute(END_REPLACE)


def gate_preview_conditions(doc_type_id, type_pin, rel_pin):
    """One condition of every supported kind, each with a witness among the
    planted sentinels: none may be evaluated while a generation loads."""
    from truss.contracts import QualifiedOwner, TextValue, TypedIdentity
    from truss.groups import (KeyAbsent, ObjectExists, PropertyEquals,
                              RelationshipAbsent, RelationshipCount)
    owner = QualifiedOwner(document_id='docs', module_id='docs')
    sentinel = TypedIdentity(id='424242', type_id=str(doc_type_id), definition_pin=type_pin, owner=owner)
    peer = TypedIdentity(id='424245', type_id=str(doc_type_id), definition_pin=type_pin, owner=owner)
    return (
        ObjectExists(id='f3v-exists', reason='the planted object remains present', target=sentinel),
        KeyAbsent(id='f3v-key-free', reason='the planted key remains unallocated',
                  type_definition_pin=type_pin, key_id='document-key',
                  values=(TextValue(kind='string', text='f3v-gate-project'),
                          TextValue(kind='string', text='f3v-gate-id'))),
        PropertyEquals(id='f3v-property', reason='the retained sentinel remains', target=sentinel,
                       name='sentinel-prop', value=TextValue(kind='string', text='sentinel')),
        RelationshipAbsent(id='f3v-unlinked', reason='the planted pair remains unlinked',
                           relationship_definition_pin=rel_pin, source=sentinel, target=peer),
        RelationshipCount(id='f3v-counted', reason='the planted edge remains counted',
                          relationship_definition_pin=rel_pin, anchor=sentinel,
                          direction='outgoing', minimum='1', maximum='1'),
    )


def condition_preview_arguments(database, conditions, source_text):
    """The exact native preview arguments the shipped adapter sends."""
    from truss._preview_runtime import _json_bytes, _wire
    from truss.contracts import ProfilePin
    from truss.groups import CurrentCatalog
    from truss.preview import GroupConditionPreviewInput

    layout, mutation, value = database.execute("""
        SELECT layout_profile::text,(truss.runtime_group_profiles()->'mutationProfile')::text,
               (truss.runtime_group_profiles()->'valueProfile')::text
        FROM truss.catalog_runtime_installation WHERE singleton""").fetchone()
    preview_input = GroupConditionPreviewInput(
        layout_profile=ProfilePin(**json.loads(layout)),
        mutation_profile=ProfilePin(**json.loads(mutation)),
        value_profile=ProfilePin(**json.loads(value)),
        catalog=CurrentCatalog(),
        preconditions=tuple(conditions))
    return (_json_bytes(_wire(preview_input)),
            _json_bytes([{'documentId': 'docs', 'sourceText': source_text}]))


WITNESSES = (('f3v-exists', 'object_exists', True), ('f3v-key-free', 'key_absent', True),
             ('f3v-property', 'property_equals', True), ('f3v-unlinked', 'relationship_absent', True),
             ('f3v-counted', 'relationship_count', True))


def test_fast_condition_preview_is_gated(database):
    """@covers CONTRACT-016-AC19 — the condition preview takes the gate behind
    its per-condition inventory authorization: over a durable loading generation
    one refusal answers for all five condition kinds instead of evaluating the
    planted sentinels one at a time, while a non-member still fails closed with
    P1403 before the gate and settlement restores every witness."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    release = release_args()
    doc_type_id, type_pin, rel_pin, rel_type_id = preview_pins(database)
    plant_loading_sentinels(database, doc_type_id, rel_type_id)
    source_text = database.execute(
        "SELECT document FROM truss.schema_doc WHERE doc_id='docs' ORDER BY rev DESC LIMIT 1").fetchone()[0]
    original_input, original_documents = condition_preview_arguments(
        database, gate_preview_conditions(doc_type_id, type_pin, rel_pin), source_text)
    statement = 'SELECT truss.person_preview_group_conditions(%s,%s,%s,%s)'
    params = (original_input, original_documents, *release)

    def observed_conditions(connection):
        raw = connection.execute(statement, params, prepare=False).fetchone()[0]
        observed = json.loads(raw)
        assert observed['outcome'] == 'observed', observed
        return [(item['conditionId'], item['rule'], item['passed']) for item in observed['conditions']]

    with login(database, reader_role) as reader:
        assert observed_conditions(reader) == list(WITNESSES)

    # A real begin refuses a nonempty graph, so the durable loading generation is
    # fabricated directly in the state table: the gate reads only that state and
    # takes the same refusal path a committed begin produces.
    generation = record_loading_generation(database)
    try:
        with login(database, reader_role) as reader:
            # The whole preview refuses by name: no condition kind reports its
            # witness, so no sentinel value leaks out one at a time.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                reader.execute(statement, params, prepare=False).fetchone()
        # Inventory authorization precedes the gate: the non-member still fails
        # closed with P1403 and never learns that a generation exists.
        with login(database) as outsider:
            with pytest.raises(psycopg.errors.ProgrammingError,
                               match='current person invocation admission required'):
                outsider.execute(statement, params, prepare=False).fetchone()
    finally:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    with login(database, reader_role) as reader:
        assert observed_conditions(reader) == list(WITNESSES)


def test_fast_page_objects_validates_cursor_before_gate(database):
    """@covers CONTRACT-016-AC19 — the object page validates its full cursor
    seal before the gate: over a durable loading generation a malformed or
    stale-context cursor still refuses by its own contract error, so the cursor
    shape never reveals the generation, while a valid selection refuses with
    BULK_READ_BUSY ahead of any object row and settlement restores the page."""
    install_copy_store(database)
    reader_role, _writer = module_roles(database)
    release = release_args()
    doc_type_id = document_type_id(database)
    type_pin = database.execute(
        'SELECT definition_pin FROM truss.runtime_owned_definition_metadata(%s,%s)',
        ('type', doc_type_id)).fetchone()[0]
    installation_id, source_epoch, release_sha256, revision = database.execute("""
        SELECT installation_id::text,source_epoch::text,release_sha256,
               (SELECT rev FROM truss.schema_head WHERE id=1)
        FROM truss.catalog_runtime_installation WHERE singleton""").fetchone()

    def cursor(after_id='424242', **overrides):
        value = {'profile': 'truss-python-object-page/0.1', 'installationId': installation_id,
                 'sourceEpoch': source_epoch, 'releaseSha256': release_sha256,
                 'documentId': 'docs', 'moduleId': 'docs', 'recordId': 'Document',
                 'typeId': str(doc_type_id), 'definitionPin': type_pin,
                 'catalogRevision': str(revision), 'afterId': after_id}
        value.update(overrides)
        return json.dumps(value, sort_keys=True).encode('utf8')

    statement = 'SELECT truss.person_page_objects(%s,%s,%s,%s,%s,%s,%s,%s)'
    args = ('docs', 'docs', 'Document', 128, 1048576)

    def page(connection, sealed):
        raw = connection.execute(statement, (*args, sealed, *release), prepare=False).fetchone()[0]
        return json.loads(raw)

    with login(database, reader_role) as reader:
        assert page(reader, cursor())['objects'] == []

    generation = database.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()[0]
    try:
        with login(database, reader_role) as reader:
            # A malformed or stale-context cursor refuses by its own contract
            # error: the gate never runs, so the cursor shape cannot reveal a
            # loading generation to an authorized caller.
            for bad, message in ((cursor(after_id='0'), 'exact page cursor selection required'),
                                 (cursor(after_id='not-a-number'), 'exact page cursor selection required'),
                                 (cursor(documentId='other-doc'), 'exact page cursor selection required'),
                                 (cursor(catalogRevision=str(int(revision) + 1)), 'current page cursor context required')):
                with pytest.raises(psycopg.Error, match=message):
                    page(reader, bad)
            # A valid selection still refuses by name before any object row.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                page(reader, cursor())
    finally:
        database.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))
    with login(database, reader_role) as reader:
        assert page(reader, cursor())['objects'] == []


def test_fast_acknowledge_feed_is_gated(database):
    """@covers CONTRACT-016-AC19 — the feed acknowledgement takes the gate after
    consumer admission and the custody assertion, before the delivered interval
    is reproduced through the journal page routine: over a durable loading
    generation the acknowledgement refuses with BULK_READ_BUSY, an unauthorized
    consumer still fails closed with P1403 before the gate, and settlement
    advances the checkpoint again."""
    reader_role, writer_role, _selection = ordinary_store_with_history(database)
    release = release_args()
    with adopted(database) as (assembly, tx):
        registered = assembly.register_feed_consumer_in_transaction(
            tx, consumer_id='f3v-ack', reader_role=reader_role)
        assert isinstance(registered, Ok), registered

    with login(database, reader_role) as reader:
        envelope = json.loads(native_call(reader, 'read_feed', ('f3v-ack', 65536, 16777216, *release)))
        assert envelope['outcome'] == 'transaction', envelope
        prior = base64.b64decode(envelope['priorBase64'])
        target = base64.b64decode(envelope['nextBase64'])
        sha = envelope['sha256']
        acknowledged = json.loads(native_call(reader, 'acknowledge_feed', ('f3v-ack', prior, target, sha, *release)))
        assert acknowledged['outcome'] in ('advanced', 'equal'), acknowledged

    generation = record_loading_generation(database)
    try:
        with login(database, reader_role) as reader:
            # Consumer admission and the custody assertion precede the gate: over
            # a durable loading generation the acknowledgement refuses by name
            # instead of reproducing the delivered interval through truss.journal.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                native_call(reader, 'acknowledge_feed', ('f3v-ack', prior, target, sha, *release))
            # An unauthorized consumer still fails closed with P1403 before the gate.
            with pytest.raises(psycopg.errors.ProgrammingError,
                               match='authorized feed consumer required'):
                native_call(reader, 'acknowledge_feed', ('f3v-outsider', prior, target, sha, *release))
    finally:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    with login(database, reader_role) as reader:
        settled = json.loads(native_call(reader, 'acknowledge_feed', ('f3v-ack', prior, target, sha, *release)))
        assert settled['outcome'] in ('advanced', 'equal'), settled


def test_fast_mutation_group_audit_is_gated(database):
    """@covers CONTRACT-016-AC19 — the mutation-group audit page takes the gate
    after store-kind history admission, person invocation and enrolled module
    auditor membership, before any candidate transition journal is materialized:
    over a durable loading generation the enrolled auditor refuses with
    BULK_READ_BUSY instead of receiving committed mutation metadata, while a
    module member without audit membership and an EXECUTE-only caller keep their
    P1403 refusal ahead of the gate without learning of the generation, and
    settlement restores the page."""
    from truss import ModuleAuditGrant

    reader_role, _writer, _selection = ordinary_store_with_history(database)
    release = release_args()
    audit_role = database.info.dbname + '_audit'
    outsider_role = database.info.dbname + '_exec_only'
    for role in (audit_role, outsider_role):
        database.execute(sql.SQL('CREATE ROLE {} NOLOGIN NOINHERIT').format(sql.Identifier(role)))
    with adopted(database) as (assembly, tx):
        audit = assembly.grant_module_audit_access_in_transaction(
            tx, ModuleAuditGrant(document_id='docs', module_id='docs', auditor_role=audit_role))
        assert isinstance(audit, Ok) and not hasattr(audit.value, 'reason'), audit
    # EXECUTE only: the wrapper is callable, but the role holds no enrolled
    # auditor membership.
    database.execute(sql.SQL('GRANT EXECUTE ON FUNCTION truss.person_page_mutation_group_audit(jsonb,integer,bytea,text,text) TO {}')
                     .format(sql.Identifier(outsider_role)))
    # Fabricate the accepted write's stored transition journals as compact native
    # references so the materialize path behind the gate selects truss.journal.
    database.execute('ALTER TABLE truss.runtime_object_transition DISABLE TRIGGER runtime_object_transition_immutable')
    try:
        updated = database.execute("""
            UPDATE truss.runtime_object_transition t
               SET journal=(SELECT coalesce(jsonb_agg(truss.runtime_owned_journal_reference(j)
                                                ORDER BY j.seq), '[]')
                              FROM truss.journal j
                             WHERE EXISTS(SELECT 1 FROM jsonb_array_elements(t.journal) e(value)
                                          WHERE (e.value->>'seq')::bigint=j.seq
                                            AND (e.value->>'at')::timestamptz=j.at))
             WHERE EXISTS(SELECT 1 FROM jsonb_array_elements(t.journal) e(value)
                           WHERE NOT (e.value ? 'referenceProfile')) RETURNING 1""").fetchall()
    finally:
        database.execute('ALTER TABLE truss.runtime_object_transition ENABLE TRIGGER runtime_object_transition_immutable')
    assert updated, updated
    assert database.execute("""SELECT count(*) FROM truss.runtime_object_transition t
        CROSS JOIN LATERAL jsonb_array_elements(t.journal) j(value)
        WHERE j.value->>'referenceProfile'='truss-native-journal-reference/0.1'""").fetchone()[0] > 0

    statement = 'SELECT truss.person_page_mutation_group_audit(%s,%s,%s,%s,%s)'
    params = (Jsonb({}), 64, None, *release)

    def page(connection):
        raw = connection.execute(statement, params, prepare=False).fetchone()[0]
        return json.loads(raw)

    with login(database, audit_role) as auditor:
        observed = page(auditor)
        assert observed['outcome'] == 'page' and observed['entries'], observed

    generation = record_loading_generation(database)
    try:
        with login(database, audit_role) as auditor:
            # The whole audit page refuses by name: no committed mutation
            # metadata escapes the loading window.
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                page(auditor)
        # Auditor enrollment precedes the gate: the module member without audit
        # membership and the EXECUTE-only caller both fail closed with P1403 and
        # never learn that a generation exists.
        for membership in (reader_role, outsider_role):
            with login(database, membership) as refused:
                with pytest.raises(psycopg.errors.ProgrammingError,
                                   match='current person invocation admission required'):
                    page(refused)
    finally:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    with login(database, audit_role) as auditor:
        settled = page(auditor)
        assert settled['outcome'] == 'page' and settled['entries'], settled


def test_feed_selection_without_modules_authorizes_nobody(database):
    """@covers CONTRACT-016-AC19 — graph_read_after authorizes every declared
    module of each selected document from its original source, and a selected
    document that declares no modules authorizes nobody: its empty modules array
    cannot skip admission, so the same P1403 answers before and during a loading
    generation instead of falling through to the gate that would reveal it."""
    reader_role, _writer, _selection = ordinary_store_with_history(database)
    release = release_args()
    # Fabricate an accepted document whose UMF source declares no modules: the
    # honest way to reach a selected document that authorizes nobody.
    head = database.execute('SELECT rev FROM truss.schema_head WHERE id=1').fetchone()[0]
    source = '{"umf":"0.10.0","modules":[]}'
    database.execute("""
        INSERT INTO truss.schema_doc(rev,ord,doc_id,doc_revision,umf_version,content_sha256,document,validation)
        SELECT %s,coalesce(max(ord),-1)+1,'empty-modules','r1','0.10.0',
               encode(pg_catalog.sha256(convert_to(%s,'UTF8')),'hex'),%s,'{}'::jsonb
        FROM truss.schema_doc WHERE rev=%s""", (head, source, source, head))

    def select_documents(connection, doc_ids):
        return connection.execute('SELECT truss.graph_read_after(%s,64,%s,1048576,%s,%s)',
                                  (None, Jsonb(doc_ids), *release)).fetchone()[0]

    with login(database, reader_role) as reader:
        # Control: the accepted docs document authorizes the module reader.
        assert select_documents(reader, ['docs']) is not None
        # A selected document that declares no modules authorizes nobody, alone
        # and mixed into a selection that also carries an authorized document.
        for selection in (['empty-modules'], ['docs', 'empty-modules']):
            with pytest.raises(psycopg.errors.ProgrammingError,
                               match='current feed module reader required'):
                select_documents(reader, selection)

    generation = record_loading_generation(database)
    try:
        with login(database, reader_role) as reader:
            # The same authorization failure answers before and during the
            # generation: the empty-modules document never reaches the gate, so
            # it never learns that a generation exists, while an all-authorized
            # selection still refuses by name.
            for selection in (['empty-modules'], ['docs', 'empty-modules']):
                with pytest.raises(psycopg.errors.ProgrammingError,
                                   match='current feed module reader required'):
                    select_documents(reader, selection)
            with pytest.raises(psycopg.errors.LockNotAvailable, match='BULK_READ_BUSY'):
                select_documents(reader, ['docs'])
    finally:
        database.execute("UPDATE truss.graph_bulk_load SET state='failed', finished_at=now() WHERE singleton_id=1")
    with login(database, reader_role) as reader:
        assert select_documents(reader, ['docs']) is not None
        with pytest.raises(psycopg.errors.ProgrammingError,
                           match='current feed module reader required'):
            select_documents(reader, ['empty-modules'])

def withheld_journal_row(database):
    """Retain one edge transition so the association-partner scan has a real
    answer to withhold, and return its committed writer position."""
    relation = database.execute(
        "SELECT rel_type_id FROM truss.rel_def WHERE document_id='docs' AND rel_id='links'").fetchone()[0]
    event = json.dumps({'operation': 'create', 'after': {'orderKey': {'text': 'probe-key'}}})
    payload = {'interfaceVersion': 'truss-journal-exact-bytes/0.2.0-proposal', 'component': 'event',
               'bytesBase64': base64.b64encode(event.encode()).decode()}
    origin = {'interfaceVersion': 'truss-journal-exact-bytes/0.2.0-proposal', 'component': 'origin'}
    with database.transaction():
        database.execute("""
            INSERT INTO truss.journal(entity_kind,entity_id,entity_type,ver,rev,op,new_value,origin)
            VALUES('e',731,%s,1,1,'create',%s,%s)""", (relation, Jsonb(payload), Jsonb(origin)))
        return database.execute('SELECT pg_current_xact_id()::text').fetchone()[0]


def revoked_midflight_read(database, reader_role, name, args, message, table='truss.journal',
                           answer_expected=True):
    """Read as a module member whose membership is revoked while the read runs:
    the route must refuse rather than publish an answer admitted earlier."""
    import threading
    from uuid import uuid4
    from truss.catalog_runtime import _release

    role = 'person_' + uuid4().hex[:16]
    _, digest, _ = _release()
    database.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(role)))
    database.execute(sql.SQL('GRANT {} TO {} WITH SET FALSE').format(
        sql.Identifier(reader_role), sql.Identifier(role)))
    errors = []
    try:
        with psycopg.connect(database.info.dsn, user=role, autocommit=True,
                             options='-c statement_timeout=60000 -c truss.runtime_digest=' + digest) as reader:
            assert (native_call(reader, name, args) is not None) is answer_expected
            finished = threading.Event()

            def read():
                try:
                    native_call(reader, name, args)
                except BaseException as error:  # reported on the main thread
                    errors.append(error)
                finally:
                    finished.set()

            with other_connection(database) as blocker:
                with blocker.transaction():
                    # Hold the scan open past admission, so the revocation lands
                    # between the read's authorization and its publication.
                    blocker.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(
                        sql.Identifier(*table.split('.'))))
                    worker = threading.Thread(target=read)
                    worker.start()
                    wait_until_blocked(database, reader.info.backend_pid, blocker.info.backend_pid)
                    database.execute(sql.SQL('REVOKE {} FROM {}').format(
                        sql.Identifier(reader_role), sql.Identifier(role)))
            assert finished.wait(timeout=30), 'the retained read never answered'
            worker.join(timeout=30)
            assert len(errors) == 1, errors
            assert isinstance(errors[0], psycopg.errors.ProgrammingError), errors[0]
            assert message in str(errors[0]), errors[0]
    finally:
        database.execute(sql.SQL('DROP ROLE IF EXISTS {}').format(sql.Identifier(role)))


def test_retained_reads_refuse_membership_revoked_during_the_read(database):
    """@covers CONTRACT-016-AC19 — the journal feed read and the
    association-partner scan re-check module readership against live membership
    before they publish. Both routes answer while the caller is a module reader;
    once the membership is revoked while the read runs, the feed read refuses
    ``P1403`` 'current feed module reader required' and the partner scan refuses
    ``P1403`` 'current graph reader required' instead of returning rows or a
    partner id authorized only by the earlier membership."""
    reader_role, _writer, _selection = ordinary_store_with_history(database)
    release = release_args()
    writer_xid = withheld_journal_row(database)
    revoked_midflight_read(database, reader_role, 'person_graph_read_after',
                           (None, 64, Jsonb(['docs']), 1048576, *release),
                           'current feed module reader required')
    revoked_midflight_read(database, reader_role, 'person_graph_association_partner',
                           (writer_xid, 'docs', 'docs', 'links', 'e', 'probe-key', *release),
                           'current graph reader required')
    # "No partner" is an answer too: it is withheld the same way.
    revoked_midflight_read(database, reader_role, 'person_graph_association_partner',
                           (writer_xid, 'docs', 'docs', 'links', 'e', 'absent-key', *release),
                           'current graph reader required', answer_expected=False)


def test_graph_reads_refuse_membership_revoked_before_they_publish(database):
    """@covers CONTRACT-016-AC19 — the edge point read, the neighborhood scan and
    the entity-events route re-check module readership against live membership
    before they publish. All three answer while the caller is a module reader;
    once the membership is revoked while the read runs, the point read refuses
    ``P1403`` 'current graph reader required' instead of reporting an absent key,
    the neighborhood scan refuses the same refusal instead of returning its page,
    and the events route refuses ``P1403`` 'current historical property/item reader
    required' instead of publishing a group admitted earlier."""
    reader_role, _writer, selection = ordinary_store_with_history(database)
    release = release_args()
    doc_type_id = document_type_id(database)
    revoked_midflight_read(database, reader_role, 'person_graph_edge_by_key',
                           ('docs', 'docs', 'links', 'absent-order-key', *release),
                           'current graph reader required', table='truss.edge', answer_expected=False)
    revoked_midflight_read(database, reader_role, 'person_graph_incident_edges',
                           (doc_type_id, doc_type_id, 'both', None, None, 100, 1048576, *release),
                           'current graph reader required', table='truss.edge')
    revoked_midflight_read(database, reader_role, 'person_graph_entity_events',
                           (selection, 64, 1048576, *release),
                           'current historical property/item reader required')
