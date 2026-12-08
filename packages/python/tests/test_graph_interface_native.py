# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 graph interface over UMF records: key-addressed writes, reads and history."""
import os

from truss import Ok
from truss.contracts import TextValue
from truss.graph import (DeleteEdge, DeleteObject, EdgePageResult, EdgeType, ExpectAbsent, ExpectAny, ExpectVersion, GraphApplied, GraphEdge,
                         GraphInterface, GraphNotFound, GraphObject, GraphRefused, NodeRef, NodeType, PutEdge, PutObject, RevisionPage)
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
        same_tx = self.apply(graph, tx, self.put('r', ExpectAny(), name='one'), request_id='req-1')
        self.assertTrue(same_tx.replayed)
        connection, host, assembly, tx, graph = self.committed(host, connection)
        replay = self.apply(graph, tx, self.put('r', ExpectAny(), name='one'), request_id='req-1')
        self.assertTrue(replay.replayed)
        self.assertEqual([(r.outcome, r.version, r.identity) for r in replay.results], [(r.outcome, r.version, r.identity) for r in first.results])
        self.assertEqual(graph.read_object_by_key(tx, node_type=NODE, key=('r',)).value.version, 1)
        changed = self.apply(graph, tx, self.put('r', ExpectAny(), name='other'), request_id='req-1')
        self.assertIsInstance(changed, GraphRefused)
        self.assertEqual(changed.kind, 'request_conflict')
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
        self.apply(graph, tx, DeleteObject(type=NODE, key=('h',)), actor='carol')
        connection, host, assembly, tx, graph = self.committed(host, connection)
        page = graph.entity_revisions(tx, node_type=NODE, identity=identity).value
        self.assertIsInstance(page, RevisionPage)
        self.assertEqual([(r.version, r.operation) for r in page.revisions], [(3, 'delete'), (2, 'update'), (1, 'create')])
        self.assertEqual([dict(r.actor)['actor'].text for r in page.revisions], ['carol', 'bob', 'alice'])
        self.assertEqual(dict(page.revisions[2].values)['size'], TextValue(kind='integer', text='-9007199254740993'))
        self.assertEqual(dict(page.revisions[1].values)['name'], TextValue(kind='string', text='two'))
        self.assertNotIn('size', dict(page.revisions[1].values))
        self.assertTrue(all(r.database_role for r in page.revisions))
        first = graph.entity_revisions(tx, node_type=NODE, identity=identity, limit=2).value
        self.assertEqual([r.version for r in first.revisions], [3, 2])
        rest = graph.entity_revisions(tx, node_type=NODE, identity=identity, limit=2, continuation=first.continuation).value
        self.assertEqual([r.version for r in rest.revisions], [1])
        self.assertIsNone(rest.continuation)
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
        self.assertEqual((deleted.results[0].identity, deleted.results[0].version), (edge.identity, 5))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.assertIsInstance(graph.entity_revisions(tx, edge_type=LINK, key=('e1',)).value, GraphNotFound)
        for record_identity in (None, edge.record_identity):
            gone = graph.entity_revisions(tx, edge_type=LINK, identity=edge.identity, record_identity=record_identity).value
            self.assertEqual([(r.version, r.operation) for r in gone.revisions], [(5, 'delete'), (3, 'update'), (2, 'update'), (1, 'create')])
            self.assertEqual(dict(gone.revisions[0].values)['weight'].text, '2')
        feed = graph.read_feed_after(tx, after=start).value
        edges = [change for t in feed.transactions for change in t.changes if type(change.type) is EdgeType]
        self.assertEqual([(e.key[0].text, e.operation, e.version, e.target, e.id) for e in edges],
                         [('e1', 'create', 1, b, edge.identity.id), ('e1', 'update', 2, b, edge.identity.id),
                          ('e1', 'update', 3, c, edge.identity.id), ('e1', 'delete', 5, c, edge.identity.id)])
        nodes = [change for t in feed.transactions for change in t.changes if type(change.type) is NodeType]
        self.assertEqual(sorted(n.key[0].text for n in nodes), ['a', 'b', 'c'])
        host.detach(); connection.rollback()
