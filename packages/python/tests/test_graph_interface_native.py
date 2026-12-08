# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 graph interface over UMF records: key-addressed writes, reads and history."""
import os

from truss import Ok
from truss.contracts import TextValue
from truss.graph import (DeleteObject, ExpectAbsent, ExpectAny, ExpectVersion, GraphApplied, GraphInterface, GraphNotFound,
                         GraphObject, GraphRefused, NodeType, PutObject, RevisionPage)
import test_object_mutations_native as object_tests

NODE = NodeType('adoc', 'm', 'N')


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
        self.assertEqual(dict(read.values).get('name'), 'second')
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
