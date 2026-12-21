# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 graph interface over UMF records: key-addressed writes, reads and history."""
import json
import os
from datetime import datetime

from truss import Ok
from truss.contracts import TextValue
from truss.graph import (DeleteEdge, DeleteObject, EdgePageResult, EdgeType, ExpectAbsent, ExpectAny, ExpectVersion, FeedPage, GraphApplied, GraphEdge,
                         GraphInterface, GraphNotFound, GraphObject, GraphRefused, HistoryNotAvailable, NodeRef, NodeType, PutEdge, PutObject, RevisionPage)
import test_object_mutations_native as object_tests

NODE = NodeType('adoc', 'm', 'N')
LINK = EdgeType('adoc', 'm', 'L')


def add_node(source):
    module = source['modules'][0]
    module['elements'] += [
        {'id': 'N', 'name': 'N', 'kind': 'record', 'members': [{'module': 'm', 'element': 'N-id'}, {'module': 'm', 'element': 'N-name'},
                                                                {'module': 'm', 'element': 'N-size'}],
         'keys': [{'id': 'n-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'N-id'}]}], 'extensions': {}},
        {'id': 'N-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
        {'id': 'N-name', 'name': 'name', 'kind': 'field', 'scalarType': 'string', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
        {'id': 'N-size', 'name': 'size', 'kind': 'field', 'scalarType': 'integer', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
    ]


def add_graph(source):
    """Node record N keyed id and association relationship L (N -> N) whose edges are records E keyed id."""
    add_node(source)
    module = source['modules'][0]
    module['elements'] += [
        {'id': 'E', 'name': 'E', 'kind': 'record', 'members': [{'module': 'm', 'element': 'E-id'}, {'module': 'm', 'element': 'E-weight'}],
         'keys': [{'id': 'e-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'E-id'}]}], 'extensions': {}},
        {'id': 'E-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
        {'id': 'E-weight', 'name': 'weight', 'kind': 'field', 'scalarType': 'integer', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
    ]
    module['relationships'].append({'id': 'L', 'name': 'links', 'source': [{'module': 'm', 'element': 'N'}],
        'target': [{'module': 'm', 'element': 'N', 'key': 'n-primary'}], 'sourceMultiplicity': {'min': 0, 'max': '*'},
        'targetMultiplicity': {'min': 0, 'max': '*'}, 'targetLifecycle': 'independent', 'directed': True,
        'associationRecord': {'module': 'm', 'element': 'E'}})


def add_two_modules(source):
    """add_graph plus module m2, which owns relationship L (N -> N, both in m) and its association record E2."""
    add_graph(source)
    source['modules'].append({
        'id': 'm2', 'namespace': 'm2', 'extensions': {},
        'elements': [
            {'id': 'E2', 'name': 'E2', 'kind': 'record', 'members': [{'module': 'm2', 'element': 'E2-id'}],
             'keys': [{'id': 'e2-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm2', 'element': 'E2-id'}]}], 'extensions': {}},
            {'id': 'E2-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
        ],
        'relationships': [{
            'id': 'L', 'name': 'links-m2', 'source': [{'module': 'm', 'element': 'N'}],
            'target': [{'module': 'm', 'element': 'N', 'key': 'n-primary'}],
            'sourceMultiplicity': {'min': 0, 'max': '*'}, 'targetMultiplicity': {'min': 0, 'max': '*'},
            'targetLifecycle': 'independent', 'directed': True,
            'associationRecord': {'module': 'm2', 'element': 'E2'},
        }],
    })


LINK_M2 = EdgeType('adoc', 'm2', 'L')


class GraphInterfaceTests(object_tests.ObjectMutationTests):
    for _name in tuple(n for n in dir(object_tests.ObjectMutationTests) if n.startswith('test_')):
        locals()[_name] = None

    def graph(self, assembly):
        return GraphInterface(assembly, documents=self.documents, bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))

    def apply(self, graph, tx, *operations, request_id=None, actor='alice'):
        result = graph.apply(tx, operations, request_id=request_id, actor=actor, now='2026-12-08T00:00:00Z')
        self.assertIsInstance(result, Ok, repr(result))
        return result.value

    def put(self, node_id, expected=ExpectAny(), **values):
        return PutObject(type=NODE, key=(node_id,), values=(('id', node_id),) + tuple(values.items()), expected=expected)

    def committed(self, host, connection):
        host.detach(); connection.commit()
        connection, host, assembly, tx = self.consumer()
        return connection, host, assembly, tx, self.graph(assembly)

    def test_put_read_replace_delete_by_key(self):
        """@covers CONTRACT-016-AC2 CONTRACT-016-AC3"""
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('n1', ExpectAbsent(), name='first', size=TextValue(kind='integer', text='9007199254740993')))
        self.assertIsInstance(created, GraphApplied)
        self.assertEqual([(r.outcome, r.version) for r in created.results], [('created', 1)])
        read = graph.read_object_by_key(tx, node_type=NODE, key=('n1',)).value
        self.assertIsInstance(read, GraphObject)
        self.assertEqual(read.version, 1)
        self.assertEqual(dict(read.values)['size'], TextValue(kind='integer', text='9007199254740993'))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        replaced = self.apply(graph, tx, self.put('n1', ExpectVersion(1), name='second'))
        self.assertEqual([(r.outcome, r.version) for r in replaced.results], [('changed', 2)])
        read = graph.read_object_by_key(tx, node_type=NODE, key=('n1',)).value
        self.assertEqual(dict(read.values).get('name'), TextValue(kind='string', text='second'))
        self.assertNotIn('size', dict(read.values))
        unchanged = self.apply(graph, tx, self.put('n1', ExpectAny(), name='second'))
        self.assertEqual([(r.outcome, r.version) for r in unchanged.results], [('unchanged', 2)])
        conflict = self.apply(graph, tx, self.put('n1', ExpectAbsent()))
        self.assertEqual((conflict.kind, conflict.index), ('key_conflict', 0))
        stale = self.apply(graph, tx, self.put('n1', ExpectVersion(1)))
        self.assertEqual((stale.kind, stale.index), ('version_conflict', 0))
        missing = self.apply(graph, tx, self.put('n9', ExpectVersion(1)))
        self.assertEqual((missing.kind, missing.index), ('not_found', 0))
        deleted = self.apply(graph, tx, DeleteObject(type=NODE, key=('n1',), expected=ExpectVersion(2)))
        self.assertEqual([(r.outcome, r.version) for r in deleted.results], [('deleted', 3)])
        self.assertIsInstance(graph.read_object_by_key(tx, node_type=NODE, key=('n1',)).value, GraphNotFound)
        again = self.apply(graph, tx, DeleteObject(type=NODE, key=('n1',)))
        self.assertEqual((again.kind, again.index), ('not_found', 0))
        host.detach(); connection.rollback()

    def test_group_is_atomic_and_later_operations_see_earlier_ones(self):
        """@covers CONTRACT-016-AC4 CONTRACT-016-AC9"""
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        before = self.group_effect_counts()
        chained = self.apply(graph, tx, self.put('a', ExpectAbsent(), name='one'), self.put('a', ExpectVersion(1), name='two'),
                             self.put('b', ExpectAbsent()))
        self.assertEqual([(r.outcome, r.version) for r in chained.results], [('created', 1), ('changed', 2), ('created', 1)])
        failed = self.apply(graph, tx, self.put('c', ExpectAbsent()), self.put('d', ExpectAbsent()), self.put('a', ExpectVersion(7)))
        self.assertEqual((failed.kind, failed.index), ('version_conflict', 2))
        self.assertIsInstance(graph.read_object_by_key(tx, node_type=NODE, key=('c',)).value, GraphNotFound)
        engine_failed = self.apply(graph, tx, self.put('e', ExpectAbsent()), self.put('f', ExpectAbsent()),
                                   PutObject(type=NODE, key=('g',), values=(('id', 'g'), ('size', 'not-an-integer'))))
        self.assertEqual((engine_failed.kind, engine_failed.index), ('invalid', 2))
        self.assertIsInstance(graph.read_object_by_key(tx, node_type=NODE, key=('e',)).value, GraphNotFound)
        host.detach(); connection.rollback()
        self.assertEqual(self.group_effect_counts(), before)

    def test_request_replay_returns_original_result(self):
        """@covers CONTRACT-016-AC5"""
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        first = self.apply(graph, tx, self.put('r', ExpectAny(), name='one'), request_id='req-1')
        self.assertFalse(first.replayed)
        self.assertEqual(first.revision, connection.execute('SELECT pg_current_xact_id()::text').fetchone()[0])
        same_tx = self.apply(graph, tx, self.put('r', ExpectAny(), name='one'), request_id='req-1')
        self.assertTrue(same_tx.replayed)
        self.assertEqual(same_tx.revision, first.revision)
        connection, host, assembly, tx, graph = self.committed(host, connection)
        replay = self.apply(graph, tx, self.put('r', ExpectAny(), name='one'), request_id='req-1')
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.revision, first.revision)
        self.assertEqual([(r.outcome, r.version, r.identity) for r in replay.results], [(r.outcome, r.version, r.identity) for r in first.results])
        self.assertEqual(graph.read_object_by_key(tx, node_type=NODE, key=('r',)).value.version, 1)
        changed = self.apply(graph, tx, self.put('r', ExpectAny(), name='other'), request_id='req-1')
        self.assertIsInstance(changed, GraphRefused)
        self.assertEqual(changed.kind, 'request_conflict')
        baseline = graph.read_feed_after(tx).value.next
        noop = self.apply(graph, tx, self.put('r', ExpectVersion(1), name='one'), request_id='req-noop')
        self.assertEqual((noop.revision, noop.results[0].outcome, noop.results[0].version), ('', 'unchanged', 1))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        noop_replay = self.apply(graph, tx, self.put('r', ExpectVersion(1), name='one'), request_id='req-noop')
        self.assertTrue(noop_replay.replayed)
        self.assertEqual((noop_replay.revision, noop_replay.results), ('', noop.results))
        self.assertEqual(graph.read_feed_after(tx, after=baseline).value.transactions, ())
        host.detach(); connection.rollback()

    def test_revisions_newest_first_with_actor_and_delete(self):
        """@covers CONTRACT-016-AC7 CONTRACT-016-AC10"""
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('h', ExpectAbsent(), name='one', size=TextValue(kind='integer', text='-9007199254740993')), actor='alice')
        identity = created.results[0].identity
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, self.put('h', ExpectVersion(1), name='two'), actor='bob')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        deleted = self.apply(graph, tx, DeleteObject(type=NODE, key=('h',)), actor='carol')
        before_commit = connection.execute('SELECT clock_timestamp()').fetchone()[0]
        connection, host, assembly, tx, graph = self.committed(host, connection)
        page = graph.entity_revisions(tx, node_type=NODE, identity=identity).value
        self.assertIsInstance(page, RevisionPage)
        self.assertEqual([(r.version, r.operation) for r in page.revisions], [(3, 'delete'), (2, 'update'), (1, 'create')])
        self.assertEqual([dict(r.actor)['actor'].text for r in page.revisions], ['carol', 'bob', 'alice'])
        self.assertEqual(dict(page.revisions[2].values)['size'], TextValue(kind='integer', text='-9007199254740993'))
        self.assertEqual(dict(page.revisions[1].values)['name'], TextValue(kind='string', text='two'))
        self.assertNotIn('size', dict(page.revisions[1].values))
        self.assertTrue(all(r.database_role for r in page.revisions))
        deletion, update, creation = page.revisions
        journal_at = self.admin.execute(
            "SELECT at FROM truss.journal WHERE entity_kind='o' AND entity_id=%s AND op='delete'",
            (int(identity.id),),
        ).fetchone()[0]
        self.assertEqual(deletion.revision, deleted.revision)
        self.assertEqual(creation.revision, created.revision)
        self.assertEqual(datetime.fromisoformat(deletion.changed_at), journal_at)
        self.assertLess(journal_at, before_commit)
        from truss.history import HistoryEntity
        entity = HistoryEntity(kind='object', document_id='adoc', module_id='m', definition_id='N', id=int(identity.id))
        originals = {event['operation']: event for item in self.paged_events(assembly, tx, entity)
                     if (event := json.loads(item.content))['operation'] in ('create', 'metadata', 'delete')}
        self.assertEqual(creation.changed_at, originals['create']['after']['updatedAt'])
        self.assertEqual(update.changed_at, originals['metadata']['after']['updatedAt'])
        self.assertEqual(originals['delete']['before']['updatedAt'], update.changed_at)
        self.assertLess(datetime.fromisoformat(update.changed_at), journal_at)
        self.assertEqual(deletion.committed_at, deletion.changed_at)
        feed = graph.read_feed_after(tx).value
        change = next(c for t in feed.transactions for c in t.changes if c.operation == 'delete')
        self.assertEqual(change.changed_at, deletion.changed_at)
        self.assertEqual(change.at, change.changed_at)
        first = graph.entity_revisions(tx, node_type=NODE, identity=identity, limit=2).value
        self.assertEqual([r.version for r in first.revisions], [3, 2])
        rest = graph.entity_revisions(tx, node_type=NODE, identity=identity, limit=2, continuation=first.continuation).value
        self.assertEqual([r.version for r in rest.revisions], [1])
        self.assertIsNone(rest.continuation)
        host.detach(); connection.rollback()

    def entity_events(self, assembly, tx, entity, maximum_events=4096, maximum_bytes=8388608):
        """Call truss.person_graph_entity_events directly; returns the decoded JSON, or the SQLSTATE of the refusal."""
        import base64
        import json
        from truss import Error
        from truss.catalog_runtime import _pin_cursor, _release
        manifest, digest, _ = _release()
        selection = json.dumps({'kind': entity.kind, 'documentId': entity.document_id, 'moduleId': entity.module_id,
                                'definitionId': entity.definition_id, 'id': str(entity.id)})
        def read(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_entity_events(%s::jsonb,%s,%s,%s,%s)',
                           (selection, maximum_events, maximum_bytes, manifest['releaseId'], digest), prepare=False)
            return json.loads(bytes(cursor.fetchone()[0]))
        result = assembly._host._run_operation(tx, read, function_call=True)
        if isinstance(result, Error):
            return result.error.sql_state
        return result.value

    def paged_events(self, assembly, tx, entity):
        events, cursor = [], None
        while True:
            page = assembly.page_history_in_transaction(tx, entity=entity, cursor=cursor).value
            events += list(page.events)
            if not page.events or page.continuation is None:
                return events
            cursor = page.continuation

    def test_entity_events_routine_matches_history_paging_and_is_bounded(self):
        """@covers CONTRACT-020-OQ-2"""
        import base64
        from hashlib import sha256
        from truss.history import HistoryEntity
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('h', ExpectAbsent(), name='one'), self.put('k', ExpectAbsent()),
                             self.link('e1', 'h', 'k'))
        node_id, edge_id = created.results[0].identity.id, created.results[2].identity.id
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, self.put('h', ExpectVersion(1), name='two'))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, self.put('h', ExpectVersion(2), name='three'), self.link('e1', 'h', 'k', weight=2))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        for kind, definition, entity_id in (('object', 'N', node_id), ('edge', 'L', edge_id)):
            entity = HistoryEntity(kind=kind, document_id='adoc', module_id='m', definition_id=definition, id=int(entity_id))
            expected = self.paged_events(assembly, tx, entity)
            self.assertGreaterEqual(len(expected), 3 if kind == 'object' else 1)
            batch = self.entity_events(assembly, tx, entity)
            self.assertEqual(batch['outcome'], 'events', batch)
            self.assertEqual([(e['writerXid'], e['seq'], e['version'], e['sha256'], base64.b64decode(e['contentBase64'], validate=True))
                              for e in batch['events']],
                             [(e.writer_xid, e.seq, str(e.version), e.sha256, e.content) for e in expected])
            order = [(int(e['writerXid']), int(e['seq'])) for e in batch['events']]
            self.assertEqual(order, sorted(order))
            self.assertTrue(all(sha256(base64.b64decode(e['contentBase64'])).hexdigest() == e['sha256'] for e in batch['events']))
            self.assertRegex(batch['safeWatermarkXid'], r'^[0-9]+$')
            # Refuses past either bound; never truncates.
            if len(expected) > 1:
                self.assertEqual(self.entity_events(assembly, tx, entity, maximum_events=len(expected) - 1), '54000')
            self.assertEqual(self.entity_events(assembly, tx, entity, maximum_events=len(expected))['events'], batch['events'])
            self.assertEqual(self.entity_events(assembly, tx, entity, maximum_bytes=64), '54000')
            self.assertEqual(self.entity_events(assembly, tx, entity, maximum_events=0), '22023')
            self.assertEqual(self.entity_events(assembly, tx, entity, maximum_bytes=16777217), '22023')
        # An entity with no retained events is an empty array.
        empty = self.entity_events(assembly, tx, HistoryEntity(kind='object', document_id='adoc', module_id='m', definition_id='N', id=987654321))
        self.assertEqual(empty['events'], [])
        host.detach(); connection.rollback()

    def test_entity_events_routine_refuses_an_unauthorized_reader(self):
        """@covers CONTRACT-020-OQ-2"""
        from truss.history import HistoryEntity
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('h', ExpectAbsent(), name='one'))
        entity = HistoryEntity(kind='object', document_id='adoc', module_id='m', definition_id='N', id=int(created.results[0].identity.id))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.assertEqual(self.entity_events(assembly, tx, entity)['outcome'], 'events')
        host.detach(); connection.rollback()
        self.admin.execute('REVOKE group_writer FROM consumer')
        connection, host, assembly, tx = self.consumer()
        self.assertEqual(self.entity_events(assembly, tx, entity), 'P1403')
        host.detach(); connection.rollback()

    def test_feed_after_returns_whole_transactions_and_never_skips_a_late_commit(self):
        """@covers CONTRACT-016-AC8"""
        from truss.graph import FeedPage
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        self.apply(graph, tx, self.put('f1', ExpectAbsent(), name='one'), self.put('f2', ExpectAbsent()), actor='alice')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        start = graph.read_feed_after(tx, after=None).value
        self.assertIsInstance(start, FeedPage)
        self.assertEqual(len(start.transactions), 1)
        self.assertEqual([(c.key, c.operation, c.version) for c in start.transactions[0].changes],
                         [((TextValue(kind='string', text='f1'),), 'create', 1), ((TextValue(kind='string', text='f2'),), 'create', 1)])
        self.assertEqual(dict(start.transactions[0].changes[0].actor)['actor'].text, 'alice')
        host.detach(); connection.rollback()
        # A transaction that takes its xid first but commits last.
        # Group writers are serialized, so the late transaction takes its xid first and writes last.
        slow_connection, slow_host, _, _ = self.consumer()
        slow_host.detach()
        slow_connection.execute('SELECT pg_current_xact_id()')
        fast_connection, fast_host, fast_assembly, fast_tx = self.consumer()
        early = self.apply(self.graph(fast_assembly), fast_tx, self.put('early', ExpectAbsent()))
        self.assertIsInstance(early, GraphApplied, repr(early))
        fast_host.detach(); fast_connection.commit()
        from truss import adopt_psycopg_host, create_reference_assembly, CatalogRuntimeConfiguration
        slow_host = adopt_psycopg_host(slow_connection, statement_timeout_ms=10000, operation_timeout_ms=30000); self.addCleanup(slow_host.detach)
        slow_assembly = create_reference_assembly(CatalogRuntimeConfiguration(), slow_host).value
        late = self.apply(self.graph(slow_assembly), slow_host.adopt_transaction().value, self.put('late', ExpectAbsent()))
        self.assertIsInstance(late, GraphApplied, repr(late))
        self.assertNotEqual(late.revision, early.revision)
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        middle = graph.read_feed_after(tx, after=start.next).value
        self.assertEqual(middle.transactions, ())
        host.detach(); connection.rollback()
        slow_host.detach(); slow_connection.commit()
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        rest = graph.read_feed_after(tx, after=middle.next).value
        self.assertEqual([[c.key[0].text for c in t.changes] for t in rest.transactions], [['late'], ['early']])
        self.assertGreater(rest.transactions[0].changes[0].changed_at, rest.transactions[1].changes[0].changed_at)
        by_position = graph.read_feed_after(tx, after=rest.transactions[0].position).value
        self.assertEqual(by_position.transactions, rest.transactions[1:])
        self.assertEqual(graph.read_feed_after(tx, after=late.revision).value.kind, 'invalid')
        one = graph.read_feed_after(tx, after=middle.next, limit=1).value
        self.assertEqual(len(one.transactions), 1)
        tail = graph.read_feed_after(tx, after=one.next).value
        self.assertEqual([[c.key[0].text for c in t.changes] for t in tail.transactions], [['early']])
        self.assertEqual(graph.read_feed_after(tx, after=tail.next).value.transactions, ())
        refused = graph.read_feed_after(tx, after='not-a-position').value
        self.assertEqual(refused.kind, 'invalid')
        host.detach(); connection.rollback()

    def test_association_relationship_is_accepted(self):
        """@covers CONTRACT-016-AC1"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        host.detach(); connection.rollback()
        rows = self.admin.execute("SELECT r.rel_id,t.element FROM truss.rel_def r LEFT JOIN truss.type_def t ON t.type_id=r.assoc_type_id ORDER BY r.rel_id").fetchall()
        self.assertEqual(rows, [('A-B', None), ('L', 'E')])

    def link(self, key, source, target, expected=ExpectAny(), **values):
        return PutEdge(type=LINK, key=(key,), source=NodeRef(NODE, (source,)), target=NodeRef(NODE, (target,)),
                       values=tuple(values.items()), expected=expected)

    def test_edges_put_read_move_and_delete_by_key(self):
        """@covers CONTRACT-016-AC3 CONTRACT-016-AC4"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('a', ExpectAbsent()), self.put('b', ExpectAbsent()),
                             self.link('e1', 'a', 'b', ExpectAbsent(), weight=TextValue(kind='integer', text='3')))
        self.assertIsInstance(created, GraphApplied, repr(created))
        self.assertEqual([(r.outcome, r.version) for r in created.results], [('created', 1)] * 3)
        edge = graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)).value
        self.assertIsInstance(edge, GraphEdge, repr(edge))
        self.assertEqual(created.results[2].identity, edge.identity)
        self.assertEqual((edge.source, edge.target, edge.version), (NodeRef(NODE, (TextValue(kind='string', text='a'),)),
                                                                    NodeRef(NODE, (TextValue(kind='string', text='b'),)), 1))
        self.assertEqual(dict(edge.values), {'id': TextValue(kind='string', text='e1'), 'weight': TextValue(kind='integer', text='3')})
        connection, host, assembly, tx, graph = self.committed(host, connection)
        unchanged = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(1), weight=TextValue(kind='integer', text='3')))
        self.assertEqual([(r.outcome, r.version) for r in unchanged.results], [('unchanged', 1)])
        moved = self.apply(graph, tx, self.put('c', ExpectAbsent()), self.link('e1', 'a', 'c', ExpectVersion(1)))
        self.assertEqual([(r.outcome, r.version) for r in moved.results], [('created', 1), ('changed', 3)])
        edge = graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)).value
        self.assertEqual((edge.target.key, edge.version, dict(edge.values).get('weight')), ((TextValue(kind='string', text='c'),), 3, None))
        self.assertEqual(self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectAbsent())).kind, 'key_conflict')
        stale = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(1)))
        self.assertEqual((stale.kind, stale.index), ('version_conflict', 0))
        dangling = self.apply(graph, tx, self.put('d', ExpectAbsent()), self.link('e2', 'd', 'zz'))
        self.assertEqual((dangling.kind, dangling.index), ('endpoint_violation', 1))
        blocked = self.apply(graph, tx, DeleteObject(type=NODE, key=('c',)))
        self.assertEqual((blocked.kind, blocked.index), ('has_edges', 0), repr(blocked))
        deleted = self.apply(graph, tx, DeleteEdge(type=LINK, key=('e1',), expected=ExpectVersion(3)))
        self.assertEqual([r.outcome for r in deleted.results], ['deleted'])
        self.assertEqual(deleted.results[0].identity, edge.identity)
        self.assertIsInstance(graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)).value, GraphNotFound)
        self.assertIsInstance(graph.read_object_by_key(tx, node_type=NodeType('adoc', 'm', 'E'), key=('e1',)).value, GraphNotFound)
        freed = self.apply(graph, tx, DeleteObject(type=NODE, key=('c',)))
        self.assertEqual([r.outcome for r in freed.results], ['deleted'])
        missing = self.apply(graph, tx, DeleteEdge(type=LINK, key=('e1',)))
        self.assertEqual((missing.kind, missing.index), ('not_found', 0))
        host.detach(); connection.rollback()

    def test_incident_edges_by_direction_in_key_order_with_continuation(self):
        """@covers CONTRACT-016-AC6"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a'), self.put('b'), self.put('c'),
                             self.link('k3', 'a', 'b'), self.link('k1', 'a', 'c'), self.link('k2', 'b', 'a'), self.link('k0', 'a', 'a'))
        self.assertIsInstance(applied, GraphApplied, repr(applied))

        def keys(direction, limit=100, continuation=None):
            page = graph.list_incident_edges(tx, node_type=NODE, key=('a',), direction=direction, edge_type=LINK, limit=limit,
                                             continuation=continuation).value
            self.assertIsInstance(page, EdgePageResult, repr(page))
            return [e.key[0].text for e in page.edges], page.continuation
        self.assertEqual(keys('out'), (['k0', 'k1', 'k3'], None))
        self.assertEqual(keys('in'), (['k0', 'k2'], None))
        self.assertEqual(keys('both'), (['k0', 'k1', 'k2', 'k3'], None))
        first, token = keys('both', limit=3)
        self.assertEqual(first, ['k0', 'k1', 'k2'])
        self.assertEqual(keys('both', limit=3, continuation=token), (['k3'], None))
        everything = graph.list_incident_edges(tx, node_type=NODE, key=('a',)).value
        self.assertEqual([e.key[0].text for e in everything.edges], ['k0', 'k1', 'k2', 'k3'])
        self.assertIsInstance(graph.list_incident_edges(tx, node_type=NODE, key=('zz',)).value, GraphNotFound)
        self.assertEqual(graph.list_incident_edges(tx, node_type=NODE, key=('a',), continuation='%%').value.kind, 'invalid')
        host.detach(); connection.rollback()

    def test_edge_request_replay(self):
        """@covers CONTRACT-016-AC9"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        operations = (self.put('a'), self.put('b'), self.link('e1', 'a', 'b'))
        first = self.apply(graph, tx, *operations, request_id='r-edge')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        again = self.apply(graph, tx, *operations, request_id='r-edge')
        self.assertTrue(again.replayed)
        self.assertEqual([(r.index, r.outcome, r.version) for r in again.results], [(r.index, r.outcome, r.version) for r in first.results])
        host.detach(); connection.rollback()
    def test_edge_has_one_history_and_appears_in_the_feed_as_an_edge(self):
        """@covers CONTRACT-016-AC3 CONTRACT-016-AC7 CONTRACT-016-AC8"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        a, b, c = (NodeRef(NODE, (TextValue(kind='string', text=n),)) for n in 'abc')
        start = graph.read_feed_after(tx).value.next
        created = self.apply(graph, tx, self.put('a'), self.put('b'), self.put('c'),
                             self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='1')), actor='alice')
        edge = created.results[3]
        self.assertEqual((edge.identity.type_id, edge.record_identity.type_id != edge.identity.type_id), (edge.identity.type_id, True))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='2')), actor='bob')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, self.link('e1', 'a', 'c', weight=TextValue(kind='integer', text='2')), actor='carol')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        by_key = graph.entity_revisions(tx, edge_type=LINK, key=('e1',)).value
        self.assertIsInstance(by_key, RevisionPage, repr(by_key))
        self.assertEqual([(r.version, r.operation, dict(r.actor)['actor'].text, r.target) for r in by_key.revisions],
                         [(3, 'update', 'carol', c), (2, 'update', 'bob', b), (1, 'create', 'alice', b)])
        self.assertEqual([dict(r.values)['weight'].text for r in by_key.revisions], ['2', '2', '1'])
        self.assertTrue(all(r.source == a for r in by_key.revisions))
        deleted = self.apply(graph, tx, DeleteEdge(type=LINK, key=('e1',)), actor='dave')
        before_commit = connection.execute('SELECT clock_timestamp()').fetchone()[0]
        self.assertEqual((deleted.results[0].identity, deleted.results[0].version), (edge.identity, 5))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.assertIsInstance(graph.entity_revisions(tx, edge_type=LINK, key=('e1',)).value, GraphNotFound)
        for record_identity in (None, edge.record_identity):
            gone = graph.entity_revisions(tx, edge_type=LINK, identity=edge.identity, record_identity=record_identity).value
            self.assertEqual([(r.version, r.operation) for r in gone.revisions], [(5, 'delete'), (3, 'update'), (2, 'update'), (1, 'create')])
            self.assertEqual(dict(gone.revisions[0].values)['weight'].text, '2')
        delete_times = self.admin.execute(
            "SELECT at FROM truss.journal WHERE entity_id IN (%s, %s) AND op='delete'",
            (int(edge.identity.id), int(edge.record_identity.id)),
        ).fetchall()
        self.assertEqual(len(delete_times), 2)
        delete_time = max(at for at, in delete_times)
        self.assertEqual(datetime.fromisoformat(gone.revisions[0].changed_at), delete_time)
        self.assertLess(delete_time, before_commit)
        feed = graph.read_feed_after(tx, after=start).value
        edges = [change for t in feed.transactions for change in t.changes if type(change.type) is EdgeType]
        self.assertEqual([(e.key[0].text, e.operation, e.version, e.target, e.id) for e in edges],
                         [('e1', 'create', 1, b, edge.identity.id), ('e1', 'update', 2, b, edge.identity.id),
                          ('e1', 'update', 3, c, edge.identity.id), ('e1', 'delete', 5, c, edge.identity.id)])
        self.assertEqual([e.changed_at for e in edges], [r.changed_at for r in reversed(gone.revisions)])
        nodes = [change for t in feed.transactions for change in t.changes if type(change.type) is NodeType]
        self.assertEqual(sorted(n.key[0].text for n in nodes), ['a', 'b', 'c'])
        host.detach(); connection.rollback()

    def test_invalid_request_id_and_put_object_key_checks(self):
        """@covers CONTRACT-016-AC2 CONTRACT-016-AC5"""
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        bad_id = self.apply(graph, tx, self.put('n1'), request_id='')
        self.assertIsInstance(bad_id, GraphRefused)
        self.assertEqual(bad_id.kind, 'invalid')
        nul_id = self.apply(graph, tx, self.put('n1'), request_id='a\0b')
        self.assertEqual(nul_id.kind, 'invalid')
        # Omitting primary key from values auto-injects it from key.
        auto = self.apply(graph, tx, PutObject(type=NODE, key=('auto-1',), values=(('name', 'injected'),)))
        self.assertIsInstance(auto, GraphApplied, repr(auto))
        read = graph.read_object_by_key(tx, node_type=NODE, key=('auto-1',)).value
        self.assertEqual(dict(read.values)['id'], TextValue(kind='string', text='auto-1'))
        self.assertEqual(dict(read.values)['name'], TextValue(kind='string', text='injected'))
        # Mismatched primary key in values is refused instead of mutating the key.
        mismatch = self.apply(graph, tx, PutObject(type=NODE, key=('auto-1',), values=(('id', 'other'), ('name', 'bad'))))
        self.assertEqual((mismatch.kind, mismatch.index), ('invalid', 0))
        host.detach(); connection.rollback()

    def test_chained_same_entity_operations_and_endpoint_pair_validation(self):
        """@covers CONTRACT-016-AC2 CONTRACT-016-AC3 CONTRACT-016-AC4"""
        def add_graph_with_other(source):
            add_graph(source)
            source['modules'][0]['elements'] += [
                {'id': 'Other', 'name': 'Other', 'kind': 'record', 'members': [{'module': 'm', 'element': 'Other-id'}],
                 'keys': [{'id': 'o-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'Other-id'}]}], 'extensions': {}},
                {'id': 'Other-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
            ]
        OTHER = NodeType('adoc', 'm', 'Other')
        connection, host, assembly, tx = self.ready(add_graph_with_other, document_ids=('adoc',))
        graph = self.graph(assembly)
        self.apply(graph, tx, self.put('a', ExpectAbsent(), name='one'), self.put('b', ExpectAbsent()),
                   PutObject(type=OTHER, key=('o1',), values=()), self.link('e1', 'a', 'b', ExpectAbsent(), weight=TextValue(kind='integer', text='5')))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Valid record type not admitted as endpoint of LINK -> endpoint_violation (not invalid).
        bad_pair = self.apply(graph, tx, PutEdge(type=LINK, key=('e-bad',), source=NodeRef(NODE, ('a',)), target=NodeRef(OTHER, ('o1',))))
        self.assertEqual((bad_pair.kind, bad_pair.index), ('endpoint_violation', 0), repr(bad_pair))
        # Unchanged PutObject followed by ExpectVersion(1) update on same node in one group.
        chained_obj = self.apply(graph, tx, self.put('a', ExpectAny(), name='one'), self.put('a', ExpectVersion(1), name='two'),
                                 self.put('a', ExpectAny(), name='three'))
        self.assertIsInstance(chained_obj, GraphApplied, repr(chained_obj))
        self.assertEqual([(r.outcome, r.version) for r in chained_obj.results], [('unchanged', 1), ('changed', 2), ('changed', 3)])
        # PutEdge(ExpectVersion(1)) followed by PutEdge(ExpectAbsent) must refuse key_conflict.
        conflict = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(1), weight=TextValue(kind='integer', text='9')),
                              self.link('e1', 'a', 'b', ExpectAbsent()))
        self.assertEqual((conflict.kind, conflict.index), ('key_conflict', 1), repr(conflict))
        # PutEdge(ExpectVersion(1)) followed by DeleteEdge(ExpectAny) on the same edge succeeds.
        updated_then_deleted = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(1), weight=TextValue(kind='integer', text='9')),
                                          DeleteEdge(type=LINK, key=('e1',), expected=ExpectAny()))
        self.assertIsInstance(updated_then_deleted, GraphApplied, repr(updated_then_deleted))
        self.assertEqual([(r.outcome, r.version) for r in updated_then_deleted.results], [('changed', 2), ('deleted', 4)])
        # Alias-endpoint create followed by property-only update does not emit spurious EndpointChange.
        alias_edge = self.apply(graph, tx, self.put('x', ExpectAbsent()), self.put('y', ExpectAbsent()),
                                self.link('e-alias', 'x', 'y', ExpectAbsent(), weight=TextValue(kind='integer', text='1')),
                                self.link('e-alias', 'x', 'y', ExpectVersion(1), weight=TextValue(kind='integer', text='2')))
        self.assertIsInstance(alias_edge, GraphApplied, repr(alias_edge))
        self.assertEqual([(r.outcome, r.version) for r in alias_edge.results[2:]], [('created', 1), ('changed', 2)])
        host.detach(); connection.rollback()

    def test_association_pairing_blocks_orphans_on_direct_group_mutations(self):
        """@covers CONTRACT-016-AC3"""
        from truss.groups import AuthoredValue, CreateEdge, CreateObject, Delete, GroupFailed, RootlessOwnership, StoredObjectReference, TextOrderKey, UpdateObject
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('a'), self.put('b'), self.link('e1', 'a', 'b'))
        self.assertIsInstance(created, GraphApplied)
        edge_id = created.results[2].identity
        obj_id = graph.read_object_by_key(tx, node_type=NodeType('adoc', 'm', 'E'), key=('e1',)).value.identity
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Deleting only the edge row without its association object must be refused.
        orphan_obj, _, _ = self.run_group(assembly, tx, (Delete(operation='delete_edge', target=StoredObjectReference(identity=edge_id)),))
        self.assertIsInstance(orphan_obj, GroupFailed, repr(orphan_obj))
        # Renaming the association object's primary key without moving its edge must be refused.
        rename_key, _, _ = self.run_group(assembly, tx, (
            UpdateObject(target=StoredObjectReference(identity=obj_id),
                         set=(AuthoredValue(name='id', value=TextValue(kind='string', text='e2')),), unset=()),
            CreateEdge(relationship_definition_pin=edge_id.definition_pin,
                       source=StoredObjectReference(identity=created.results[0].identity),
                       target=StoredObjectReference(identity=created.results[1].identity),
                       values=(), order_key=TextOrderKey(text='e2')),
        ))
        self.assertIsInstance(rename_key, GroupFailed, repr(rename_key))
        # Creating a lone association object without an edge must be refused.
        lone_obj, _, _ = self.run_group(assembly, tx, (
            CreateObject(type_definition_pin=obj_id.definition_pin,
                         values=(AuthoredValue(name='id', value=TextValue(kind='string', text='lone')),),
                         ownership=RootlessOwnership()),
        ))
        self.assertIsInstance(lone_obj, GroupFailed, repr(lone_obj))
        host.detach(); connection.rollback()

    def test_catalog_evolution_remaps_association_record_type_id(self):
        """@covers CONTRACT-016-AC1"""
        import copy, json, psycopg
        from truss import CatalogDocument, CatalogRegistration
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        host.detach(); connection.rollback()
        self.admin.execute(psycopg.sql.SQL('GRANT {} TO consumer WITH SET FALSE').format(psycopg.sql.Identifier(self.installation.registrar_role)))
        # Revision 2: add association record E and association relationship L to existing document.
        rev2_source = copy.deepcopy(json.loads(self.documents[0].content.decode('utf8')))
        module = rev2_source['modules'][0]
        module['elements'] += [
            {'id': 'E', 'name': 'E', 'kind': 'record', 'members': [{'module': 'm', 'element': 'E-id'}, {'module': 'm', 'element': 'E-weight'}],
             'keys': [{'id': 'e-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'E-id'}]}], 'extensions': {}},
            {'id': 'E-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
            {'id': 'E-weight', 'name': 'weight', 'kind': 'field', 'scalarType': 'integer', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
        ]
        module['relationships'].append({'id': 'L', 'name': 'links', 'source': [{'module': 'm', 'element': 'N'}],
            'target': [{'module': 'm', 'element': 'N', 'key': 'n-primary'}], 'sourceMultiplicity': {'min': 0, 'max': '*'},
            'targetMultiplicity': {'min': 0, 'max': '*'}, 'targetLifecycle': 'independent', 'directed': True,
            'associationRecord': {'module': 'm', 'element': 'E'}})
        rev2_docs = (CatalogDocument('adoc', 'r2', json.dumps(rev2_source, indent=2, ensure_ascii=False).encode()),)
        reg_conn, reg_host, reg_assembly, reg_tx = self.consumer()
        prepared2 = reg_assembly.prepare_catalog(rev2_docs, source_version='0.10.0', bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
        reg2 = reg_assembly.accept_in_transaction(reg_tx, prepared2, request_key='rev2').value
        self.assertIsInstance(reg2, CatalogRegistration, repr(reg2))
        reg_host.detach(); reg_conn.commit()
        self.documents = tuple(d.document for d in prepared2.documents)
        rows = self.admin.execute("SELECT r.rel_id,t.element FROM truss.rel_def r LEFT JOIN truss.type_def t ON t.type_id=r.assoc_type_id WHERE r.rel_id='L'").fetchall()
        self.assertEqual(rows, [('L', 'E')])
        # Revision 3: evolve the association relationship's name (must not fail on assoc_type_id mismatch).
        rev3_source = copy.deepcopy(rev2_source)
        next(r for r in rev3_source['modules'][0]['relationships'] if r['id'] == 'L')['name'] = 'renamed-links'
        rev3_docs = (CatalogDocument('adoc', 'r3', json.dumps(rev3_source, indent=2, ensure_ascii=False).encode()),)
        reg_conn, reg_host, reg_assembly, reg_tx = self.consumer()
        prepared3 = reg_assembly.prepare_catalog(rev3_docs, source_version='0.10.0', bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
        reg3 = reg_assembly.accept_in_transaction(reg_tx, prepared3, request_key='rev3').value
        self.assertIsInstance(reg3, CatalogRegistration, repr(reg3))
        reg_host.detach(); reg_conn.commit()
        self.documents = tuple(d.document for d in prepared3.documents)
        self.admin.execute(psycopg.sql.SQL('REVOKE {} FROM consumer').format(psycopg.sql.Identifier(self.installation.registrar_role)))
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a'), self.put('b'), self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='7')))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        edge = graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)).value
        self.assertEqual(dict(edge.values)['weight'], TextValue(kind='integer', text='7'))
        host.detach(); connection.rollback()

    def test_catalog_evolution_refuses_an_existing_record_as_a_new_association_record(self):
        """@covers CONTRACT-016-AC1"""
        import copy, json, psycopg
        from truss import CatalogDocument, CatalogRegistration
        def add_node_and_record(source):
            add_graph(source)
            source['modules'][0]['relationships'] = [r for r in source['modules'][0]['relationships'] if r['id'] != 'L']
        connection, host, assembly, tx = self.ready(add_node_and_record, document_ids=('adoc',))
        host.detach(); connection.rollback()
        self.admin.execute(psycopg.sql.SQL('GRANT {} TO consumer WITH SET FALSE').format(psycopg.sql.Identifier(self.installation.registrar_role)))
        # Revision 2 makes the existing record E the association record of a new relationship L.
        rev2_source = copy.deepcopy(json.loads(self.documents[0].content.decode('utf8')))
        rev2_source['modules'][0]['relationships'].append({'id': 'L', 'name': 'links', 'source': [{'module': 'm', 'element': 'N'}],
            'target': [{'module': 'm', 'element': 'N', 'key': 'n-primary'}], 'sourceMultiplicity': {'min': 0, 'max': '*'},
            'targetMultiplicity': {'min': 0, 'max': '*'}, 'targetLifecycle': 'independent', 'directed': True,
            'associationRecord': {'module': 'm', 'element': 'E'}})
        rev2_docs = (CatalogDocument('adoc', 'r2', json.dumps(rev2_source, indent=2, ensure_ascii=False).encode()),)
        reg_conn, reg_host, reg_assembly, reg_tx = self.consumer()
        prepared2 = reg_assembly.prepare_catalog(rev2_docs, source_version='0.10.0', bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
        accepted = reg_assembly.accept_in_transaction(reg_tx, prepared2, request_key='rev2')
        self.assertFalse(isinstance(accepted, Ok) and type(accepted.value) is CatalogRegistration, repr(accepted))
        reg_host.detach(); reg_conn.rollback()
        self.admin.execute(psycopg.sql.SQL('REVOKE {} FROM consumer').format(psycopg.sql.Identifier(self.installation.registrar_role)))
        self.assertEqual(self.admin.execute("SELECT count(*) FROM truss.rel_def WHERE rel_id='L'").fetchone()[0], 0)

    def test_group_over_1024_engine_operations_is_refused_before_it_runs(self):
        """@covers CONTRACT-016-AC2"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        self.apply(graph, tx, self.put('a'), self.put('b'))
        # Each new edge is two engine operations: 513 edges plan 1026.
        refused = self.apply(graph, tx, *(self.link(f'e{i}', 'a', 'b') for i in range(513)))
        self.assertIsInstance(refused, GraphRefused, repr(refused))
        self.assertEqual(refused.kind, 'invalid')
        self.assertIn('1024', refused.detail)
        host.detach(); connection.rollback()

    def test_neighborhood_pages_stop_at_the_byte_limit(self):
        """@covers CONTRACT-016-AC6"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        self.apply(graph, tx, self.put('a'), self.put('b'), *(self.link(f'e{i}', 'a', 'b') for i in range(5)))
        whole = graph.list_incident_edges(tx, node_type=NODE, key=('a',), direction='out').value
        self.assertIsInstance(whole, EdgePageResult, repr(whole))
        self.assertEqual(len(whole.edges), 5)
        # A budget below the whole page returns a shorter page with a continuation, then the rest.
        keys, after, pages = [], None, 0
        while True:
            page = graph.list_incident_edges(tx, node_type=NODE, key=('a',), direction='out', continuation=after, maximum_bytes=1200).value
            self.assertIsInstance(page, EdgePageResult, repr(page))
            self.assertGreater(len(page.edges), 0)
            keys += [e.key[0].text for e in page.edges]
            pages += 1
            after = page.continuation
            if after is None:
                break
        self.assertGreater(pages, 1)
        self.assertEqual(keys, [e.key[0].text for e in whole.edges])
        # A budget too small for one edge is refused, never an empty page.
        tiny = graph.list_incident_edges(tx, node_type=NODE, key=('a',), direction='out', maximum_bytes=10).value
        self.assertIsInstance(tiny, GraphRefused, repr(tiny))
        self.assertEqual(tiny.kind, 'invalid')
        host.detach(); connection.rollback()

    def grant_two_modules(self):
        """Give modules m and m2 their own reader and writer roles; consumer writes both."""
        import psycopg
        from truss import CatalogRuntimeConfiguration, ModuleAccessGrant, adopt_psycopg_host, create_reference_assembly
        for role in ('m2_reader', 'm2_writer'):
            self.admin.execute(psycopg.sql.SQL('CREATE ROLE {} NOLOGIN').format(psycopg.sql.Identifier(role)))
            self.addCleanup(self.admin.execute, psycopg.sql.SQL('DROP ROLE {}').format(psycopg.sql.Identifier(role)))
        self.admin.execute('BEGIN')
        owner_host = adopt_psycopg_host(self.admin)
        owner_tx = owner_host.adopt_transaction().value
        owner_assembly = create_reference_assembly(CatalogRuntimeConfiguration(), owner_host).value
        configured = owner_assembly.configure_module_access_in_transaction(owner_tx, (
            ModuleAccessGrant(document_id='adoc', module_id='m', reader_role='group_reader', writer_role='group_writer'),
            ModuleAccessGrant(document_id='adoc', module_id='m2', reader_role='m2_reader', writer_role='m2_writer'),
        ))
        self.assertIsInstance(configured, Ok, repr(configured))
        owner_host.detach(); self.admin.commit()
        self.admin.execute('GRANT m2_writer TO consumer WITH SET FALSE')

    def grant_module(self, module):
        """Give one more module its own reader and writer roles; consumer writes it."""
        import psycopg
        from truss import CatalogRuntimeConfiguration, ModuleAccessGrant, adopt_psycopg_host, create_reference_assembly
        reader, writer = f'{module}_reader', f'{module}_writer'
        for role in (reader, writer):
            self.admin.execute(psycopg.sql.SQL('CREATE ROLE {} NOLOGIN').format(psycopg.sql.Identifier(role)))
            self.addCleanup(self.admin.execute, psycopg.sql.SQL('DROP ROLE {}').format(psycopg.sql.Identifier(role)))
        self.admin.execute('BEGIN')
        owner_host = adopt_psycopg_host(self.admin)
        owner_assembly = create_reference_assembly(CatalogRuntimeConfiguration(), owner_host).value
        configured = owner_assembly.configure_module_access_in_transaction(owner_host.adopt_transaction().value, (
            ModuleAccessGrant(document_id='adoc', module_id=module, reader_role=reader, writer_role=writer),))
        self.assertIsInstance(configured, Ok, repr(configured))
        owner_host.detach(); self.admin.commit()
        self.admin.execute(psycopg.sql.SQL('GRANT {} TO consumer WITH SET FALSE').format(psycopg.sql.Identifier(writer)))

    def test_cross_module_reads_refuse_membership_revoked_before_they_publish(self):
        """@covers CONTRACT-016-AC19 — nodes live in module m, the relationship and its
        association record in m2. Each case revokes one of the two reader memberships
        while the read is held after admission, so only the publication-time check of
        that route can notice: the point read's found edge, the neighborhood page's
        collected edges (m2, under a readable node in m) and the entity events'
        collected groups (endpoints in m, under a readable relationship in m2),
        including a revocation that lands while the events answer is being built. A
        non-key property of the association record is declared in a third module m3:
        revoking it after an edge row is built must withhold the value too."""
        import threading
        import uuid
        import psycopg
        from truss.catalog_runtime import _release
        from test_bulk_fast_control_native import wait_until_blocked

        def add_third_module(source):
            add_two_modules(source)
            source['modules'][-1]['elements'][0]['members'].append({'module': 'm3', 'element': 'note'})
            source['modules'].append({'id': 'm3', 'namespace': 'm3', 'extensions': {}, 'relationships': [], 'elements': [
                {'id': 'note', 'name': 'note', 'kind': 'field', 'scalarType': 'string', 'nullability': 'absent-allowed',
                 'cardinality': 'one', 'extensions': {}}]})

        connection, host, assembly, tx = self.ready(add_third_module, document_ids=('adoc',))
        host.detach(); connection.rollback()
        self.grant_two_modules()
        self.grant_module('m3')
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a'), self.put('b'),
                             PutEdge(type=LINK_M2, key=('k1',), source=NodeRef(NODE, ('a',)), target=NodeRef(NODE, ('b',)),
                                     values=(('note', TextValue(kind='string', text='third-module')),)))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        host.detach(); connection.commit()

        node_id, node_type = self.admin.execute('SELECT source_id,source_type FROM truss.edge').fetchone()
        edge_id = self.admin.execute('SELECT id FROM truss.edge').fetchone()[0]
        selection = json.dumps({'kind': 'edge', 'documentId': 'adoc', 'moduleId': 'm2', 'definitionId': 'L', 'id': str(edge_id)})
        manifest, digest, _ = _release()
        release = (manifest['releaseId'], digest)

        role = 'person_' + uuid.uuid4().hex[:16]
        name = psycopg.sql.Identifier(role)
        self.admin.execute(psycopg.sql.SQL('CREATE ROLE {} LOGIN').format(name))
        self.addCleanup(self.admin.execute, psycopg.sql.SQL('DROP ROLE {}').format(name))
        for membership in ('group_reader', 'm2_reader', 'm3_reader'):
            self.admin.execute(psycopg.sql.SQL('GRANT {} TO {} WITH SET FALSE').format(psycopg.sql.Identifier(membership), name))
        params = psycopg.conninfo.conninfo_to_dict(self.info.connection_uri)
        reader = psycopg.connect(**{**params, 'user': role}, autocommit=True,
                                 options='-c statement_timeout=60000 -c truss.runtime_digest=' + digest)
        self.addCleanup(reader.close)
        blocker = psycopg.connect(**params, autocommit=True, options='-c statement_timeout=60000')
        self.addCleanup(blocker.close)

        def refused_after_revoking(membership, function, args, hold, message):
            placeholders = ','.join(['%s'] * len(args))
            answers, errors = [], []

            def read():
                try:
                    answers.append(reader.execute(f'SELECT truss.{function}({placeholders})', args, prepare=False).fetchone()[0])
                except BaseException as error:  # reported on the main thread
                    errors.append(error)

            worker = threading.Thread(target=read)
            with blocker.transaction():
                blocker.execute(hold)
                worker.start()
                wait_until_blocked(self.admin, reader.info.backend_pid, blocker.info.backend_pid)
                self.admin.execute(psycopg.sql.SQL('REVOKE {} FROM {}').format(psycopg.sql.Identifier(membership), name))
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive(), function)
            self.assertEqual(answers, [], function)
            self.assertIsInstance(errors[0], psycopg.errors.ProgrammingError, repr(errors))
            self.assertIn(message, str(errors[0]))
            self.admin.execute(psycopg.sql.SQL('GRANT {} TO {} WITH SET FALSE').format(psycopg.sql.Identifier(membership), name))

        def answers(function, args):
            placeholders = ','.join(['%s'] * len(args))
            return bytes(reader.execute(f'SELECT truss.{function}({placeholders})', args, prepare=False).fetchone()[0])

        by_key = ('person_graph_edge_by_key', ('adoc', 'm2', 'L', 'k1', *release))
        incident = ('person_graph_incident_edges', (node_id, node_type, 'both', None, None, 100, 1048576, *release))
        events = ('person_graph_entity_events', (selection, 64, 1048576, *release))
        for function, args in (by_key, incident, events):
            self.assertIn(b'k1' if function != events[0] else b'contentBase64', answers(function, args))

        # Both edge reads block on the object table while they build the edge row.
        for function, args in (by_key, incident):
            refused_after_revoking('m2_reader', function, args, 'LOCK TABLE truss.object IN ACCESS EXCLUSIVE MODE',
                                   'current graph reader required')

        # These reads touch no new table after they collect their answer, so
        # hold them with a test-only wrapper that waits after one chosen call.
        def gated(function, signature, arguments, call, membership='group_reader', read=events):
            self.admin.execute('DROP SEQUENCE IF EXISTS public.read_gate_calls')
            self.admin.execute('CREATE SEQUENCE public.read_gate_calls')
            self.admin.execute('GRANT USAGE ON SEQUENCE public.read_gate_calls TO PUBLIC')
            self.admin.execute(f'ALTER FUNCTION truss.{function}({signature}) RENAME TO read_gate_original')
            owner = self.admin.execute("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE proname='read_gate_original'").fetchone()[0]
            positional = ','.join(f'${n}' for n in range(1, arguments + 1))
            self.admin.execute(f"""CREATE FUNCTION truss.{function}({signature}) RETURNS jsonb LANGUAGE plpgsql VOLATILE AS $gate$
                DECLARE answer jsonb;
                BEGIN
                 answer:=truss.read_gate_original({positional});
                 IF pg_catalog.nextval('public.read_gate_calls')={call} THEN PERFORM pg_catalog.pg_advisory_xact_lock_shared(1601); END IF;
                 RETURN answer;
                END $gate$""")
            self.admin.execute(psycopg.sql.SQL('ALTER FUNCTION truss.{}({}) OWNER TO {}').format(
                psycopg.sql.Identifier(function), psycopg.sql.SQL(signature), psycopg.sql.Identifier(owner)))
            try:
                refused_after_revoking(membership, *read, 'SELECT pg_advisory_xact_lock(1601)', 'reader required')
            finally:
                self.admin.execute(f'DROP FUNCTION truss.{function}({signature})')
                self.admin.execute(f'ALTER FUNCTION truss.read_gate_original({signature}) RENAME TO {function}')
                self.admin.execute('DROP SEQUENCE public.read_gate_calls')

        # Revoked after the only group was collected.
        gated('runtime_history_group_qualified', 'jsonb,xid8,bigint,int,int,oid', 6, 1)
        # Revoked after the answer was built, at the closing entity re-admission.
        gated('runtime_history_entity', 'jsonb,text,text', 3, 2)
        # Revoked after an edge row already carries the third module's value.
        for read in (by_key, incident):
            self.assertIn(b'third-module', answers(*read))
            gated('runtime_graph_edge_row', 'truss.edge', 1, 1, 'm3_reader', read)

    def test_incident_edges_multi_module_isolation_and_unauthorized_omission(self):
        """@covers CONTRACT-016-AC6"""
        import psycopg
        from truss import CatalogRuntimeConfiguration, ModuleAccessGrant, adopt_psycopg_host, create_reference_assembly
        connection, host, assembly, tx = self.ready(add_two_modules, document_ids=('adoc',))
        host.detach(); connection.rollback()
        self.grant_two_modules()
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a'), self.put('b'),
                             self.link('k1', 'a', 'b'),
                             self.link('k1-del', 'a', 'b'),
                             PutEdge(type=LINK_M2, key=('k1',), source=NodeRef(NODE, ('a',)), target=NodeRef(NODE, ('b',))))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        k1_del_id = applied.results[3].identity
        deleted_k1 = self.apply(graph, tx, DeleteEdge(type=LINK, key=('k1-del',)))
        self.assertIsInstance(deleted_k1, GraphApplied, repr(deleted_k1))
        # Filtering by EdgeType('adoc', 'm', 'L') returns ONLY m's edge, not m2's edge with same rel_id.
        only_m = graph.list_incident_edges(tx, node_type=NODE, key=('a',), edge_type=LINK).value
        self.assertEqual([(e.type, e.key[0].text) for e in only_m.edges], [(LINK, 'k1')])
        # Paging across both modules with limit=1 visits both identical (rel_id, key) edges cleanly.
        p1 = graph.list_incident_edges(tx, node_type=NODE, key=('a',), limit=1).value
        self.assertEqual(len(p1.edges), 1)
        self.assertIsNotNone(p1.continuation)
        p2 = graph.list_incident_edges(tx, node_type=NODE, key=('a',), limit=1, continuation=p1.continuation).value
        self.assertEqual([(e.type, e.key[0].text) for e in p1.edges + p2.edges], [(LINK, 'k1'), (LINK_M2, 'k1')])
        self.assertIsNone(p2.continuation)
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Revoke m2 access from consumer: list_incident_edges omits m2's edge rather than failing P1403.
        self.admin.execute('REVOKE m2_writer FROM consumer')
        visible = graph.list_incident_edges(tx, node_type=NODE, key=('a',)).value
        self.assertIsInstance(visible, EdgePageResult, repr(visible))
        self.assertEqual([(e.type, e.key[0].text) for e in visible.edges], [(LINK, 'k1')])
        # Partner lookup for deleted LINK edge still works with partial module access (cannot read m2).
        deleted_hist = graph.entity_revisions(tx, edge_type=LINK, identity=k1_del_id).value
        self.assertIsInstance(deleted_hist, RevisionPage, repr(deleted_hist))
        self.assertEqual([(r.version, r.operation) for r in deleted_hist.revisions], [(3, 'delete'), (1, 'create')])
        host.detach(); connection.rollback()

    def test_feed_includes_association_edges_exact_values_and_byte_paging(self):
        """@covers CONTRACT-016-AC8 CONTRACT-016-AC10"""
        from truss.catalog_runtime import _release
        from truss.graph import FeedPage
        def add_exact_graph(source):
            add_graph(source)
            module = source['modules'][0]
            module['elements'] += [
                {'id': 'N-amount', 'name': 'amount', 'kind': 'field', 'scalarType': 'decimal', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
                {'id': 'N-when', 'name': 'when', 'kind': 'field', 'scalarType': 'timestamp', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
            ]
            node_rec = next(e for e in module['elements'] if e['id'] == 'N')
            node_rec['members'] += [{'module': 'm', 'element': 'N-amount'}, {'module': 'm', 'element': 'N-when'}]
        connection, host, assembly, tx = self.ready(add_exact_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        dec = TextValue(kind='decimal', text='12345678901234567890.0050')
        ts = TextValue(kind='timestamp', text='2026-12-08T12:34:56.123456+02:00')
        self.apply(graph, tx, self.put('a', ExpectAbsent(), amount=dec, when=ts), self.put('b', ExpectAbsent()), self.put('c', ExpectAbsent()),
                   self.link('e1', 'a', 'b', ExpectAbsent(), weight=TextValue(kind='integer', text='4')))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Endpoint-only move (unchanged weight=4) must still appear in feed as an EdgeType update.
        self.apply(graph, tx, self.link('e1', 'a', 'c', ExpectVersion(1), weight=TextValue(kind='integer', text='4')))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, DeleteEdge(type=LINK, key=('e1',)))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Exact values round-trip through read, history and feed.
        read_a = graph.read_object_by_key(tx, node_type=NODE, key=('a',)).value
        self.assertEqual((dict(read_a.values)['amount'], dict(read_a.values)['when']), (dec, ts))
        hist_a = graph.entity_revisions(tx, node_type=NODE, key=('a',)).value
        self.assertEqual((dict(hist_a.revisions[0].values)['amount'], dict(hist_a.revisions[0].values)['when']), (dec, ts))
        page = graph.read_feed_after(tx, after=None).value
        self.assertIsInstance(page, FeedPage, repr(page))
        self.assertEqual(len(page.transactions), 3)
        # Tx 1: 3 nodes + 1 merged LINK edge (no raw NodeType 'E').
        tx1 = page.transactions[0].changes
        self.assertEqual([(c.type, c.key[0].text, c.operation) for c in tx1],
                         [(NODE, 'a', 'create'), (NODE, 'b', 'create'), (NODE, 'c', 'create'), (LINK, 'e1', 'create')])
        self.assertEqual((dict(tx1[0].values)['amount'], dict(tx1[0].values)['when']), (dec, ts))
        self.assertEqual(dict(tx1[3].values)['weight'], TextValue(kind='integer', text='4'))
        # Tx 2: endpoint-only move appears as LINK update (not empty).
        tx2 = page.transactions[1].changes
        self.assertEqual([(c.type, c.key[0].text, c.operation) for c in tx2], [(LINK, 'e1', 'update')])
        # Tx 3: merged LINK delete.
        tx3 = page.transactions[2].changes
        self.assertEqual([(c.type, c.key[0].text, c.operation) for c in tx3], [(LINK, 'e1', 'delete')])
        # Byte-bounded feed paging stops cleanly before exceeding maximum_bytes instead of raising 54000.
        manifest, digest, _ = _release()
        tx1_bytes = connection.execute(
            'SELECT octet_length(truss.person_graph_read_after(NULL,1,%s::jsonb,16777216,%s,%s))',
            ('["adoc"]', manifest['releaseId'], digest)).fetchone()[0]
        one_tx = graph.read_feed_after(tx, after=None, limit=10, maximum_bytes=tx1_bytes + 64).value
        self.assertIsInstance(one_tx, FeedPage, repr(one_tx))
        self.assertEqual(len(one_tx.transactions), 1)
        rest = graph.read_feed_after(tx, after=one_tx.next, limit=10).value
        self.assertEqual(len(rest.transactions), 2)
        host.detach(); connection.rollback()

    def test_concurrent_identical_request_replays_after_interleaved_commit(self):
        """@covers CONTRACT-016-AC5

        Two connections race one request id (CONTRACT-020 OQ-4). Writer A applies it and holds its transaction open,
        so Writer B's original-request read finds no receipt. Writer A commits between Writer B's rounds, as soon as
        B's original-request read has run; B's native apply then reports a request conflict, the retried
        original-request read finds A's receipt and B replays A's result.
        """
        connection, host, assembly, tx = self.ready(add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        ops = (self.put('race-1', ExpectAny(), name='first'),)
        other_connection, other_host, other_assembly, other_tx = self.consumer()
        other_graph = self.graph(other_assembly)
        first = self.apply(graph, tx, *ops, request_id='req-race')
        self.assertFalse(first.replayed)
        rounds = []
        run_round = other_host._run_operation

        def between_rounds(transaction, work, **options):
            result = run_round(transaction, work, **options)
            rounds.append(None)
            if len(rounds) == 1:  # Writer B's original-request read has seen no receipt: Writer A commits now
                host.detach(); connection.commit()
            return result
        other_host._run_operation = between_rounds
        replayed = self.apply(other_graph, other_tx, *ops, request_id='req-race')
        self.assertIsInstance(replayed, GraphApplied, repr(replayed))
        self.assertTrue(replayed.replayed)
        self.assertGreater(len(rounds), 3)
        self.assertEqual([(r.outcome, r.version, r.identity) for r in replayed.results],
                         [(r.outcome, r.version, r.identity) for r in first.results])
        other_host.detach(); other_connection.rollback()

    def test_edge_partner_with_property_events_and_same_tx_edge_revisions(self):
        """@covers CONTRACT-016-AC7 CONTRACT-016-AC8"""
        from truss.graph import FeedPage
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        start = graph.read_feed_after(tx).value.next
        self.apply(graph, tx, self.put('a'), self.put('b'), self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='1')))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Tx 2 updates e1 (emitting 'property' journal rows before e2) AND creates e2 in the same tx.
        tx2 = self.apply(graph, tx, self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='2')),
                         self.link('e2', 'a', 'b', weight=TextValue(kind='integer', text='10')))
        e2_id = tx2.results[1].identity
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.apply(graph, tx, DeleteEdge(type=LINK, key=('e2',)))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # Partner lookup for deleted e2 must skip e1's 'property' events instead of crashing with KeyError.
        e2_hist = graph.entity_revisions(tx, edge_type=LINK, identity=e2_id).value
        self.assertIsInstance(e2_hist, RevisionPage, repr(e2_hist))
        self.assertEqual([(r.version, r.operation) for r in e2_hist.revisions], [(3, 'delete'), (1, 'create')])
        # Same-transaction create -> update -> delete on one edge preserves every revision in history and feed.
        same_tx = self.apply(graph, tx, self.link('e3', 'a', 'b', ExpectAbsent(), weight=TextValue(kind='integer', text='5')),
                             self.link('e3', 'a', 'b', ExpectVersion(1), weight=TextValue(kind='integer', text='6')),
                             DeleteEdge(type=LINK, key=('e3',)))
        e3_id = same_tx.results[0].identity
        connection, host, assembly, tx, graph = self.committed(host, connection)
        e3_hist = graph.entity_revisions(tx, edge_type=LINK, identity=e3_id).value
        self.assertIsInstance(e3_hist, RevisionPage, repr(e3_hist))
        self.assertEqual([(r.version, r.operation) for r in e3_hist.revisions], [(4, 'delete'), (2, 'update'), (1, 'create')])
        feed = graph.read_feed_after(tx, after=start).value
        self.assertIsInstance(feed, FeedPage, repr(feed))
        e3_feed = [(c.version, c.operation) for t in feed.transactions for c in t.changes if c.type == LINK and c.key[0].text == 'e3']
        self.assertEqual(e3_feed, [(1, 'create'), (2, 'update'), (4, 'delete')])
        host.detach(); connection.rollback()

    def test_updates_to_one_edge_in_one_transaction_merge_into_one_revision(self):
        """@covers CONTRACT-016-AC7 CONTRACT-016-AC8"""
        from truss.graph import FeedPage
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        self.apply(graph, tx, self.put('a'), self.put('b'), self.put('c'), self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='1')))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        start = graph.read_feed_after(tx).value.next
        # Values only, then endpoints only: two journal events of different halves. Adjacency alone would
        # pair the second operation's edge-row event with the first operation's object event.
        applied = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(1), weight=TextValue(kind='integer', text='2')),
                             self.link('e1', 'a', 'c', ExpectVersion(2), weight=TextValue(kind='integer', text='2')))
        self.assertEqual([(r.outcome, r.version) for r in applied.results], [('changed', 2), ('changed', 3)])
        # Endpoints only, then values only: the edge-row event precedes the object event.
        applied = self.apply(graph, tx, self.link('e1', 'a', 'b', ExpectVersion(3), weight=TextValue(kind='integer', text='2')),
                             self.link('e1', 'a', 'b', ExpectVersion(4), weight=TextValue(kind='integer', text='3')))
        self.assertEqual([(r.outcome, r.version) for r in applied.results], [('changed', 4), ('changed', 5)])
        connection, host, assembly, tx, graph = self.committed(host, connection)
        history = graph.entity_revisions(tx, edge_type=LINK, key=('e1',)).value
        self.assertIsInstance(history, RevisionPage, repr(history))
        self.assertEqual([(r.version, r.operation, dict(r.values)['weight'].text, r.target.key[0].text) for r in history.revisions],
                         [(5, 'update', '3', 'b'), (1, 'create', '1', 'b')])
        feed = graph.read_feed_after(tx, after=start).value
        self.assertIsInstance(feed, FeedPage, repr(feed))
        self.assertEqual([(c.version, c.operation) for t in feed.transactions for c in t.changes if c.type == LINK], [(5, 'update')])
        host.detach(); connection.rollback()

    def test_page_byte_limit_is_the_returned_page(self):
        """A page budget is the returned JSON's UTF-8 length.

        One byte under the two-item candidate returns the first item: edges set more, and the feed resumes
        at the second transaction. That candidate counts UTF-8 bytes and the separator between items. A
        refusal there fails. One byte under a page that cannot shrink, and a budget too small for one item,
        raise 54000.
        """
        import base64
        import json
        import psycopg
        from truss.catalog_runtime import _release
        from truss.history import HistoryEntity
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        created = self.apply(graph, tx, self.put('a', ExpectAbsent(), name='名'), self.put('b', ExpectAbsent()),
                             self.link('a', 'a', 'b'), self.link('é', 'a', 'b'))
        node_id = int(created.results[0].identity.id)
        connection, host, assembly, tx, graph = self.committed(host, connection)
        updated = self.apply(graph, tx, self.put('a', ExpectVersion(1), name='名-2'))
        self.assertIsInstance(updated, GraphApplied, repr(updated))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        manifest, digest, _ = _release()
        release = manifest['releaseId']
        type_id = self.admin.execute(
            "SELECT type_id FROM truss.type_def WHERE document_id='adoc' AND module='m' AND element='N' AND retired_rev IS NULL"
        ).fetchone()[0]

        def canonical(raw):
            rendered = connection.execute("SELECT convert_to(convert_from(%s,'UTF8')::jsonb::text,'UTF8')", (raw,)).fetchone()[0]
            self.assertEqual(bytes(rendered), raw)

        def assert_refused(sql, params):
            connection.execute('SAVEPOINT page_bytes')
            try:
                connection.execute(sql, params)
            except psycopg.Error as error:
                connection.execute('ROLLBACK TO SAVEPOINT page_bytes')
                self.assertEqual(error.sqlstate, '54000')
                return
            self.fail('page fit in a budget that cannot hold it')

        def edges(maximum_bytes, maximum_edges=1000):
            return bytes(connection.execute(
                'SELECT truss.person_graph_incident_edges(%s,%s,%s,NULL,NULL,%s,%s,%s,%s)',
                (node_id, type_id, 'out', maximum_edges, maximum_bytes, release, digest)).fetchone()[0])

        whole = edges(16777216)
        canonical(whole)
        page = json.loads(whole)
        self.assertEqual([edge['key'] for edge in page['edges']], ['a', 'é'])
        self.assertIs(page['more'], False)
        self.assertIn('é'.encode(), whole)
        self.assertEqual(edges(len(whole)), whole)
        one = edges(16777216, maximum_edges=1)
        canonical(one)
        one_page = json.loads(one)
        self.assertEqual([edge['key'] for edge in one_page['edges']], ['a'])
        self.assertIs(one_page['more'], True)
        self.assertEqual(edges(len(one)), one)
        # One byte under the more=true two-edge candidate. The serialized page's 54000 is a different
        # check: an undercount still refuses there, and this call must return the first edge instead.
        edge_two = connection.execute(
            "SELECT octet_length(convert_to(jsonb_build_object('edges','[]'::jsonb,'more',true)::text,'UTF8'))"
            "+octet_length(convert_to((page->'edges'->0)::text,'UTF8'))+2"
            "+octet_length(convert_to((page->'edges'->1)::text,'UTF8'))"
            " FROM (SELECT convert_from(%s,'UTF8')::jsonb AS page) measured",
            (whole,)).fetchone()[0]
        self.assertEqual(edge_two, len(whole) - 1)
        first = edges(edge_two - 1)
        canonical(first)
        first_page = json.loads(first)
        self.assertEqual([edge['key'] for edge in first_page['edges']], ['a'])
        self.assertIs(first_page['more'], True)
        self.assertEqual(first, one)
        assert_refused(
            'SELECT truss.person_graph_incident_edges(%s,%s,%s,NULL,NULL,1000,%s,%s,%s)',
            (node_id, type_id, 'out', len(one) - 1, release, digest))
        assert_refused(
            'SELECT truss.person_graph_incident_edges(%s,%s,%s,NULL,NULL,1000,10,%s,%s)',
            (node_id, type_id, 'out', release, digest))

        def feed(maximum_bytes, limit=1000):
            return bytes(connection.execute(
                "SELECT truss.person_graph_read_after(NULL,%s,'[\"adoc\"]'::jsonb,%s,%s,%s)",
                (limit, maximum_bytes, release, digest)).fetchone()[0])

        full = feed(16777216)
        canonical(full)
        feed_page = json.loads(full)
        self.assertEqual(len(feed_page['transactions']), 2)
        payloads = [base64.b64decode(fact['eventBase64']) for txn in feed_page['transactions'] for fact in txn['facts']]
        self.assertTrue(any('名'.encode() in payload for payload in payloads))
        self.assertEqual(feed(len(full)), full)
        counted = feed(16777216, limit=1)
        canonical(counted)
        counted_page = json.loads(counted)
        self.assertEqual(counted_page['transactions'], feed_page['transactions'][:1])
        self.assertEqual(counted_page['next'], 'truss-graph-feed/0.1:' + feed_page['transactions'][1]['writerXid'])
        # The second transaction is checked at its own position, with the separator included.
        # One byte under that candidate must keep the first transaction. A refusal fails.
        feed_two = connection.execute(
            "SELECT octet_length(convert_to(jsonb_build_object('transactions','[]'::jsonb,'next',page->'transactions'->1->>'position')::text,'UTF8'))"
            "+octet_length(convert_to((page->'transactions'->0)::text,'UTF8'))+2"
            "+octet_length(convert_to((page->'transactions'->1)::text,'UTF8'))"
            " FROM (SELECT convert_from(%s,'UTF8')::jsonb AS page) measured",
            (full,)).fetchone()[0]
        opened = feed(feed_two - 1)
        canonical(opened)
        opened_page = json.loads(opened)
        self.assertEqual(opened_page['transactions'], feed_page['transactions'][:1])
        self.assertEqual(opened_page['next'], 'truss-graph-feed/0.1:' + feed_page['transactions'][1]['writerXid'])
        self.assertEqual(opened, counted)
        assert_refused(
            "SELECT truss.person_graph_read_after(NULL,1000,'[\"adoc\"]'::jsonb,%s,%s,%s)",
            (len(counted) - 1, release, digest))
        assert_refused(
            "SELECT truss.person_graph_read_after(NULL,1000,'[\"adoc\"]'::jsonb,1,%s,%s)",
            (release, digest))
        selection = json.dumps({'kind': 'object', 'documentId': 'adoc', 'moduleId': 'm', 'definitionId': 'N', 'id': str(node_id)})
        events = bytes(connection.execute(
            'SELECT truss.person_graph_entity_events(%s::jsonb,65536,16777216,%s,%s)',
            (selection, release, digest)).fetchone()[0])
        canonical(events)
        # The history group measures its own text, which can be larger than the final page, so the
        # returned length is not a budget that reads the same page again. One byte under it still refuses.
        assert_refused(
            'SELECT truss.person_graph_entity_events(%s::jsonb,65536,%s,%s,%s)',
            (selection, len(events) - 1, release, digest))
        decoded = json.loads(events)
        entity = HistoryEntity(kind='object', document_id='adoc', module_id='m', definition_id='N', id=node_id)
        expected = self.paged_events(assembly, tx, entity)
        self.assertGreaterEqual(len(expected), 2)
        self.assertEqual([(event['writerXid'], event['seq'], event['sha256']) for event in decoded['events']],
                         [(event.writer_xid, event.seq, event.sha256) for event in expected])
        self.assertEqual(self.entity_events(assembly, tx, entity, maximum_bytes=64), '54000')
        host.detach(); connection.rollback()

    def open_read_only(self):
        import psycopg
        from truss import CatalogRuntimeConfiguration, adopt_psycopg_host, create_reference_assembly
        params = psycopg.conninfo.conninfo_to_dict(self.info.connection_uri)
        params['user'] = 'consumer'
        connection = psycopg.connect(**params, autocommit=True, options='-c statement_timeout=10000')
        self.addCleanup(connection.close)
        connection.execute('BEGIN READ ONLY')
        host = adopt_psycopg_host(connection, statement_timeout_ms=10000, operation_timeout_ms=30000)
        self.addCleanup(host.detach)
        self.consumer_connections.append((connection, host))
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        adopted = host.adopt_transaction(access_mode='read_only')
        self.assertIsInstance(adopted, Ok, repr(adopted))
        return connection, host, assembly, adopted.value, self.graph(assembly)

    def test_graph_reads_in_a_read_only_transaction(self):
        """@covers CONTRACT-016-AC12"""
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a', name='n'), self.put('b'), self.link('e1', 'a', 'b'))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        host.detach(); connection.commit()
        connection, host, assembly, tx, graph = self.open_read_only()
        reads = (
            ('object', lambda: graph.read_object_by_key(tx, node_type=NODE, key=('a',)), GraphObject),
            ('edge', lambda: graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)), GraphEdge),
            ('neighbour', lambda: graph.list_incident_edges(tx, node_type=NODE, key=('a',), edge_type=LINK), EdgePageResult),
            ('history', lambda: graph.entity_revisions(tx, node_type=NODE, key=('a',)), RevisionPage),
            ('feed', lambda: graph.read_feed_after(tx), FeedPage),
        )
        checks = {
            'object': lambda value: self.assertEqual(dict(value.values)['name'].text, 'n'),
            'edge': lambda value: self.assertEqual(value.key[0].text, 'e1'),
            'neighbour': lambda value: self.assertEqual([edge.key[0].text for edge in value.edges], ['e1']),
            'history': lambda value: self.assertGreaterEqual(len(value.revisions), 1),
            'feed': lambda value: self.assertEqual(
                [('EdgeType', change.type.relationship_id, change.key[0].text) if isinstance(change.type, EdgeType)
                 else ('NodeType', change.type.record_id, change.key[0].text)
                 for item in value.transactions for change in item.changes],
                [('NodeType', 'N', 'a'), ('NodeType', 'N', 'b'), ('EdgeType', 'L', 'e1')]),
        }
        for name, call, kind in reads:
            with self.subTest(read=name):
                result = call()
                self.assertIsInstance(result, Ok, repr(result))
                self.assertIsInstance(result.value, kind, repr(result.value))
                checks[name](result.value)
        host.detach(); connection.rollback()

    def test_one_connection_keeps_working_after_a_read_only_graph_read(self):
        """A read-only graph read must leave the connection usable.

        @covers CONTRACT-016-AC12
        """
        import psycopg
        from truss import CatalogRuntimeConfiguration, adopt_psycopg_host, create_reference_assembly
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a', name='n'), self.put('b'), self.link('e1', 'a', 'b'))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        host.detach(); connection.commit()
        params = psycopg.conninfo.conninfo_to_dict(self.info.connection_uri)
        params['user'] = 'consumer'
        held = psycopg.connect(**params, autocommit=True, options='-c statement_timeout=10000')
        self.addCleanup(held.close)

        def open_tx(read_only):
            held.execute('BEGIN READ ONLY' if read_only else 'BEGIN')
            adopted_host = adopt_psycopg_host(held, statement_timeout_ms=10000, operation_timeout_ms=30000)
            self.addCleanup(adopted_host.detach)
            adopted_assembly = create_reference_assembly(CatalogRuntimeConfiguration(), adopted_host).value
            adopted = adopted_host.adopt_transaction(access_mode='read_only' if read_only else 'read_write')
            self.assertIsInstance(adopted, Ok, repr(adopted))
            return adopted_host, self.graph(adopted_assembly), adopted.value

        try:
            host, graph, tx = open_tx(True)
            read = graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',))
            self.assertIsInstance(read, Ok, repr(read))
            self.assertIsInstance(read.value, GraphEdge, repr(read.value))
            host.detach(); held.rollback()

            host, graph, tx = open_tx(False)
            read = graph.read_object_by_key(tx, node_type=NODE, key=('a',))
            self.assertIsInstance(read, Ok, repr(read))
            self.assertIsInstance(read.value, GraphObject, repr(read.value))
            written = self.apply(graph, tx, self.put('a', name='n2'))
            self.assertIsInstance(written, GraphApplied, repr(written))
            host.detach(); held.commit()

            host, graph, tx = open_tx(True)
            read = graph.read_object_by_key(tx, node_type=NODE, key=('a',))
            self.assertIsInstance(read, Ok, repr(read))
            self.assertIsInstance(read.value, GraphObject, repr(read.value))
            self.assertEqual(dict(read.value.values)['name'].text, 'n2')
            host.detach(); held.rollback()
        finally:
            if not held.closed:
                held.rollback()

    def _replace_edge_after_catalog_field(self, generation):
        """Accept one new edge field and one new node field, then replace e1 and a."""
        import copy, json, psycopg
        from truss import CatalogDocument, CatalogRegistration
        source = copy.deepcopy(json.loads(self.documents[0].content))
        module = source['modules'][0]
        edge_name = 'new' if generation == 0 else f'new{generation}'
        node_name = 'nnew' if generation == 0 else f'nnew{generation}'
        module['elements'].append({'id': f'E-{edge_name}', 'name': edge_name, 'kind': 'field', 'scalarType': 'string',
                                   'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}})
        module['elements'].append({'id': f'N-{node_name}', 'name': node_name, 'kind': 'field', 'scalarType': 'string',
                                   'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}})
        for element in module['elements']:
            if element['id'] in ('E', 'N'):
                element['members'].append({'module': 'm', 'element': element['id'] + '-' + edge_name if element['id'] == 'E' else element['id'] + '-' + node_name})
        self.admin.execute(psycopg.sql.SQL('GRANT {} TO consumer WITH SET FALSE').format(
            psycopg.sql.Identifier(self.installation.registrar_role)))
        documents = (CatalogDocument('adoc', f'r-new-{generation}', json.dumps(source).encode()),)
        reg_connection, reg_host, reg_assembly, reg_tx = self.consumer()
        prepared = reg_assembly.prepare_catalog(documents, source_version='0.10.0',
                                                bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
        accepted = reg_assembly.accept_in_transaction(reg_tx, prepared, request_key=f'new-field-{generation}')
        self.assertIsInstance(accepted, Ok, repr(accepted))
        self.assertIsInstance(accepted.value, CatalogRegistration, repr(accepted.value))
        reg_host.detach(); reg_connection.commit()
        self.documents = tuple(document.document for document in prepared.documents)
        write_connection, write_host, write_assembly, write_tx = self.consumer()
        written = self.graph(write_assembly).apply(
            write_tx, (self.put('a', name='n2', **{node_name: 'Z'}),
                       self.link('e1', 'a', 'b', **{edge_name: 'Y'})),
            actor='alice', now='2026-12-08T00:00:00Z')
        write_host.detach()
        self.assertIsInstance(written, Ok, repr(written))
        self.assertIsInstance(written.value, GraphApplied, repr(written.value))
        write_connection.commit()

    def test_catalog_change_during_a_read_is_refused(self):
        """A catalog acceptance between a read's statements must not drop a field.

        The read fetches the catalog. Another session then accepts a new field and
        replaces edge e1 so weight=5 becomes new='Y'. Edge, neighbourhood and feed
        refuse. History reports busy. The object read returns the complete new
        value. @covers CONTRACT-016-AC12
        """
        from truss import host_operations as ho
        connection, host, assembly, tx = self.ready(add_graph, document_ids=('adoc',))
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a', name='n'), self.put('b'),
                             self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='5')))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        host.detach(); connection.commit()
        reads = (
            ('edge', lambda graph, tx: graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',))),
            ('neighbour', lambda graph, tx: graph.list_incident_edges(tx, node_type=NODE, key=('a',), edge_type=LINK)),
            ('object', lambda graph, tx: graph.read_object_by_key(tx, node_type=NODE, key=('a',))),
            ('history', lambda graph, tx: graph.entity_revisions(tx, node_type=NODE, key=('a',))),
            ('feed', lambda graph, tx: graph.read_feed_after(tx)),
        )
        original = ho._execute_program
        try:
            for generation, (name, call) in enumerate(reads):
                with self.subTest(read=name):
                    connection, host, assembly, tx, graph = self.open_read_only()
                    state = {'pending': False, 'sql': []}

                    def patched(program, statement, control, propagate=(), state=state, generation=generation):
                        def run(sql, params):
                            state['sql'].append(' '.join(sql.split())[:160])
                            if state['pending']:
                                state['pending'] = False
                                ho._execute_program = original
                                try:
                                    self._replace_edge_after_catalog_field(generation)
                                finally:
                                    ho._execute_program = patched
                            if 'person_reader_catalog' in sql:
                                state['pending'] = True
                            return statement(sql, params)
                        return original(program, run, control, propagate)

                    ho._execute_program = patched
                    try:
                        result = call(graph, tx)
                    finally:
                        ho._execute_program = original
                        host.detach(); connection.rollback()
                    self.assertIsInstance(result, Ok, repr(result)[:800])
                    # The row and history readers report retryable catalog locks as busy.
                    # Feed reports catalog_changed. The object statement reads the
                    # current catalog with the values and returns the new field.
                    if name == 'object':
                        self.assertIsInstance(result.value, GraphObject, repr(result.value))
                        values = dict(result.value.values)
                        self.assertEqual((values['name'].text, values['nnew2'].text), ('n2', 'Z'))
                    else:
                        self.assertIsInstance(result.value, GraphRefused, repr(result.value))
                        expected = {
                            'edge': ('busy', '55P03'),
                            'neighbour': ('busy', '55P03'),
                            'history': ('busy', '55P03'),
                            'feed': ('catalog_changed', '55P03'),
                        }
                        self.assertEqual((result.value.kind, result.value.detail), expected[name], repr(result.value))
        finally:
            ho._execute_program = original
