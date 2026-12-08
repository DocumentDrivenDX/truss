# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016 acceptance cases not covered by the operation tests."""
from truss.contracts import TextValue
from truss.graph import (EdgeType, ExpectAbsent, ExpectVersion, NodeRef, PutEdge, _exact, GraphApplied, GraphObject, GraphRefused, NodeType, PutObject, RevisionPage)
import test_graph_interface_native as graph_tests

EXACT = NodeType('adoc', 'm', 'X')


def add_exact(source):
    """Graph types plus record X with decimal and timestamp fields."""
    graph_tests.add_graph(source)
    module = source['modules'][0]
    module['elements'] += [
        {'id': 'X', 'name': 'X', 'kind': 'record', 'members': [{'module': 'm', 'element': 'X-id'}, {'module': 'm', 'element': 'X-amount'},
                                                                {'module': 'm', 'element': 'X-at'}, {'module': 'm', 'element': 'X-count'}],
         'keys': [{'id': 'x-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'X-id'}]}], 'extensions': {}},
        {'id': 'X-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
        {'id': 'X-amount', 'name': 'amount', 'kind': 'field', 'scalarType': 'decimal', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
        {'id': 'X-at', 'name': 'at', 'kind': 'field', 'scalarType': 'timestamp', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
        {'id': 'X-count', 'name': 'count', 'kind': 'field', 'scalarType': 'integer', 'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}},
    ]


OTHER = EdgeType('adoc', 'm', 'K')


def add_two(source):
    """Graph types plus a second association relationship K (N -> N) with record F."""
    graph_tests.add_graph(source)
    module = source['modules'][0]
    module['elements'] += [
        {'id': 'F', 'name': 'F', 'kind': 'record', 'members': [{'module': 'm', 'element': 'F-id'}],
         'keys': [{'id': 'f-primary', 'name': 'primary', 'primary': True, 'fields': [{'module': 'm', 'element': 'F-id'}]}], 'extensions': {}},
        {'id': 'F-id', 'name': 'id', 'kind': 'field', 'scalarType': 'string', 'nullability': 'required', 'cardinality': 'one', 'extensions': {}},
    ]
    module['relationships'].append({'id': 'K', 'name': 'knows', 'source': [{'module': 'm', 'element': 'N'}],
        'target': [{'module': 'm', 'element': 'N', 'key': 'n-primary'}], 'sourceMultiplicity': {'min': 0, 'max': '*'},
        'targetMultiplicity': {'min': 0, 'max': '*'}, 'targetLifecycle': 'independent', 'directed': True,
        'associationRecord': {'module': 'm', 'element': 'F'}})


class GraphAcceptanceTests(graph_tests.GraphInterfaceTests):
    for _name in tuple(n for n in dir(graph_tests.GraphInterfaceTests) if n.startswith('test_')):
        locals()[_name] = None

    def test_enforcement_report_covers_the_association(self):
        """@covers CONTRACT-016-AC1"""
        def bounded(source):
            graph_tests.add_graph(source)
            source['modules'][0]['relationships'][-1]['targetMultiplicity'] = {'min': 0, 'max': 1}
        connection, host, assembly, tx = self.ready(bounded, document_ids=('adoc',))
        host.detach(); connection.rollback()
        entries = self.admin.execute('SELECT truss.catalog_enforcement(1)').fetchone()[0]
        rules = {(e['rule'], e['enforcement']) for e in entries if e.get('elementId') == 'L'}
        self.assertLessEqual({('relationship.association_record', 'engine'), ('relationship.endpoint_types', 'database'),
                              ('relationship.multiplicity', 'engine')}, rules)
        self.assertIn(('key.unique', 'E'), {(e['rule'], e.get('elementId')) for e in entries})

    def test_exact_values_round_trip_through_put_read_history_and_feed(self):
        """@covers CONTRACT-016-AC10"""
        connection, host, assembly, tx = self.ready(add_exact, document_ids=('adoc',))
        graph = self.graph(assembly)
        values = (('id', 'x1'), ('amount', TextValue(kind='decimal', text='-12345678901234567890.000000000000000001')),
                  ('at', TextValue(kind='timestamp', text='2026-12-08T10:15:30.123456+05:30')),
                  ('count', TextValue(kind='integer', text='9007199254740993')))
        start = graph.read_feed_after(tx).value.next
        applied = self.apply(graph, tx, PutObject(type=EXACT, key=('x1',), values=values, expected=ExpectAbsent()))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        read = graph.read_object_by_key(tx, node_type=EXACT, key=('x1',)).value
        self.assertIsInstance(read, GraphObject)
        expected = {name: _exact(value) for name, value in values}
        self.assertEqual(dict(read.values), expected)
        connection, host, assembly, tx, graph = self.committed(host, connection)
        history = graph.entity_revisions(tx, node_type=EXACT, key=('x1',)).value
        self.assertIsInstance(history, RevisionPage)
        self.assertEqual(dict(history.revisions[0].values), expected)
        feed = graph.read_feed_after(tx, after=start).value
        changes = [c for t in feed.transactions for c in t.changes if c.type == EXACT]
        self.assertEqual([dict(c.values) for c in changes], [expected])
        host.detach(); connection.rollback()

    def test_integer_given_for_a_decimal_field_keeps_chained_versions_exact(self):
        """@covers CONTRACT-016-AC3 CONTRACT-016-AC10"""
        connection, host, assembly, tx = self.ready(add_exact, document_ids=('adoc',))
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, PutObject(type=EXACT, key=('x1',), values=(('amount', TextValue(kind='integer', text='5')),),
                                                  expected=ExpectAbsent()))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        stored = dict(graph.read_object_by_key(tx, node_type=EXACT, key=('x1',)).value.values)['amount']
        connection, host, assembly, tx, graph = self.committed(host, connection)
        # The same value again is unchanged, so a later operation on the node in the group still expects version 1.
        chained = self.apply(graph, tx, PutObject(type=EXACT, key=('x1',), values=(('amount', TextValue(kind='integer', text='5')),)),
                             PutObject(type=EXACT, key=('x1',), values=(('amount', stored),), expected=ExpectVersion(1)))
        self.assertIsInstance(chained, GraphApplied, repr(chained))
        self.assertEqual([(r.outcome, r.version) for r in chained.results], [('unchanged', 1), ('unchanged', 1)])
        host.detach(); connection.rollback()

    def test_rollback_leaves_no_journal_row_receipt_or_key(self):
        """@covers CONTRACT-016-AC9"""
        connection, host, assembly, tx = self.ready(graph_tests.add_graph, document_ids=('adoc',))
        host.detach(); connection.rollback()
        before = self.group_effect_counts()
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        applied = self.apply(graph, tx, self.put('a'), self.put('b'), self.link('e1', 'a', 'b'), request_id='rolled-back')
        self.assertIsInstance(applied, GraphApplied)
        self.assertIsInstance(graph.read_edge_by_key(tx, edge_type=graph_tests.LINK, key=('e1',)).value, graph_tests.GraphEdge)
        host.detach(); connection.rollback()
        self.assertEqual(self.group_effect_counts(), before)
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        again = self.apply(graph, tx, self.put('a'), self.put('b'), self.link('e1', 'a', 'b'), request_id='rolled-back')
        self.assertFalse(again.replayed)
        host.detach(); connection.rollback()

    def test_concurrent_identical_requests_apply_once(self):
        """@covers CONTRACT-016-AC5"""
        connection, host, assembly, tx = self.ready(graph_tests.add_graph, document_ids=('adoc',))
        host.detach(); connection.rollback()
        operations = (self.put('a', ExpectAbsent()), self.put('b', ExpectAbsent()), self.link('e1', 'a', 'b', ExpectAbsent()))
        first_connection, first_host, first_assembly, first_tx = self.consumer()
        first = self.apply(self.graph(first_assembly), first_tx, *operations, request_id='same')
        self.assertFalse(first.replayed)
        second_connection, second_host, second_assembly, second_tx = self.consumer()
        second_graph = self.graph(second_assembly)
        busy = self.apply(second_graph, second_tx, *operations, request_id='same')
        self.assertEqual(busy.kind, 'busy')
        second_host.detach(); second_connection.rollback()
        first_host.detach(); first_connection.commit()
        third_connection, third_host, third_assembly, third_tx = self.consumer()
        replayed = self.apply(self.graph(third_assembly), third_tx, *operations, request_id='same')
        self.assertTrue(replayed.replayed)
        self.assertEqual([(r.outcome, r.version) for r in replayed.results], [(r.outcome, r.version) for r in first.results])
        changed = self.apply(self.graph(third_assembly), third_tx, self.put('a'), request_id='same')
        self.assertEqual(changed.kind, 'request_conflict')
        third_host.detach(); third_connection.rollback()
        self.assertEqual(self.admin.execute('SELECT count(*) FROM truss.edge').fetchone(), (1,))

    def test_neighborhood_over_one_or_every_relationship(self):
        """@covers CONTRACT-016-AC6"""
        connection, host, assembly, tx = self.ready(add_two, document_ids=('adoc',))
        graph = self.graph(assembly)
        node = lambda key: NodeRef(graph_tests.NODE, (key,))
        applied = self.apply(graph, tx, self.put('a'), self.put('b'), self.link('z1', 'a', 'b'), self.link('a1', 'b', 'a'),
                             PutEdge(type=OTHER, key=('m1',), source=node('a'), target=node('b')),
                             PutEdge(type=OTHER, key=('b1',), source=node('a'), target=node('a')))
        self.assertIsInstance(applied, GraphApplied, repr(applied))
        every = graph.list_incident_edges(tx, node_type=graph_tests.NODE, key=('a',)).value
        self.assertEqual([(e.type.relationship_id, e.key[0].text) for e in every.edges], [('K', 'b1'), ('K', 'm1'), ('L', 'a1'), ('L', 'z1')])
        first = graph.list_incident_edges(tx, node_type=graph_tests.NODE, key=('a',), limit=3).value
        rest = graph.list_incident_edges(tx, node_type=graph_tests.NODE, key=('a',), limit=3, continuation=first.continuation).value
        self.assertEqual([e.key[0].text for e in first.edges + rest.edges], ['b1', 'm1', 'a1', 'z1'])
        one = graph.list_incident_edges(tx, node_type=graph_tests.NODE, key=('a',), edge_type=OTHER, direction='out').value
        self.assertEqual([e.key[0].text for e in one.edges], ['b1', 'm1'])
        host.detach(); connection.rollback()
