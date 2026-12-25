# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-016"""
import json

from truss import Error, Ok
from truss.contracts import TextValue
from truss.graph import (EdgeType, ExpectAbsent, ExpectVersion, FeedPage, GraphApplied, GraphEdge, GraphObject, GraphRefused,
                         NodeRef, PutEdge, PutObject, RevisionPage)
import test_graph_interface_native as graph_tests

NODE = graph_tests.NODE
LINK = graph_tests.LINK
LIMIT = 1_048_576


def body(size):
    line = '## Section "\u00e9" \u2014 a line of document text with \u00fcn\u00efcode and a tab\t.\n'
    text = line * (size // len(line.encode()))
    return text + 'x' * (size - len(text.encode()))


def escaped_size(text):
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


def body_escaped(size):
    raw = size
    while escaped_size(body(raw)) > size:
        raw -= escaped_size(body(raw)) - size
    text = body(raw)
    return text + 'x' * (size - escaped_size(text))


def add_graph_with_edge_text(source):
    graph_tests.add_graph(source)
    module = source['modules'][0]
    record = next(e for e in module['elements'] if e['id'] == 'E')
    record['members'].append({'module': 'm', 'element': 'E-note'})
    module['elements'].append({'id': 'E-note', 'name': 'note', 'kind': 'field', 'scalarType': 'string',
                               'nullability': 'absent-allowed', 'cardinality': 'one', 'extensions': {}})


class GraphStringLimitTests(graph_tests.GraphInterfaceTests):
    for _name in tuple(n for n in dir(graph_tests.GraphInterfaceTests) if n.startswith('test_')):
        locals()[_name] = None

    def put_name(self, graph, tx, text, expected):
        return graph.apply(tx, (PutObject(type=NODE, key=('n1',), values=(('id', 'n1'), ('name', text)), expected=expected),),
                           actor='alice', now='2026-12-08T00:00:00Z')

    def name_of(self, graph, tx):
        found = graph.read_object_by_key(tx, node_type=NODE, key=('n1',)).value
        self.assertIsInstance(found, GraphObject)
        return found.version, dict(found.values)['name'].text

    def test_a_300_kb_body_round_trips_through_every_read(self):
        """@covers CONTRACT-016-AC21"""
        connection, host, assembly, tx = self.ready(add_graph_with_edge_text, document_ids=('adoc',))
        graph = self.graph(assembly)
        text = body(300_000)
        self.assertEqual(len(text.encode()), 300_000)
        self.apply(graph, tx,
                   PutObject(type=NODE, key=('n1',), values=(('id', 'n1'), ('name', text)), expected=ExpectAbsent()),
                   PutObject(type=NODE, key=('n2',), values=(('id', 'n2'),), expected=ExpectAbsent()),
                   PutEdge(type=LINK, key=('e1',), source=NodeRef(NODE, ('n1',)), target=NodeRef(NODE, ('n2',)),
                           values=(('id', 'e1'), ('note', text)), expected=ExpectAbsent()))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.assertEqual(self.name_of(graph, tx), (1, text))
        edge = graph.read_edge_by_key(tx, edge_type=LINK, key=('e1',)).value
        self.assertIsInstance(edge, GraphEdge)
        self.assertEqual(dict(edge.values)['note'].text, text)
        page = graph.list_incident_edges(tx, node_type=NODE, key=('n2',), direction='in').value
        self.assertEqual([dict(e.values)['note'].text for e in page.edges], [text])
        history = graph.entity_revisions(tx, node_type=NODE, key=('n1',)).value
        self.assertIsInstance(history, RevisionPage)
        self.assertEqual(dict(history.revisions[0].values)['name'].text, text)
        feed = graph.read_feed_after(tx).value
        self.assertIsInstance(feed, FeedPage)
        texts = [dict(c.values).get(field) for t in feed.transactions for c in t.changes for field in ('name', 'note')]
        self.assertEqual(texts.count(TextValue(kind='string', text=text)), 2)
        host.detach(); connection.rollback()

    def test_the_group_input_limit_bounds_one_string_property(self):
        """@covers CONTRACT-016-AC21"""
        connection, host, assembly, tx = self.ready(graph_tests.add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        largest = body_escaped(1_000_000)
        self.assertEqual(escaped_size(largest), 1_000_000)
        self.assertIsInstance(self.put_name(graph, tx, largest, ExpectAbsent()).value, GraphApplied)
        self.assertEqual(self.name_of(graph, tx), (1, largest))
        two_byte = '\u00e9' * 500_000
        self.assertIsInstance(self.put_name(graph, tx, two_byte, ExpectVersion(1)).value, GraphApplied)
        for over in ('x' * LIMIT, '\u00e9' * (LIMIT // 2), '"' * (LIMIT // 2)):
            refused = self.put_name(graph, tx, over, ExpectVersion(2))
            self.assertIsInstance(refused, Ok, repr(refused)[:400])
            self.assertIsInstance(refused.value, GraphRefused)
            self.assertEqual((refused.value.kind, refused.value.detail), ('invalid', 'resource'))
            self.assertEqual(self.name_of(graph, tx), (2, two_byte))
        connection, host, assembly, tx, graph = self.committed(host, connection)
        self.assertEqual(self.name_of(graph, tx), (2, two_byte))
        host.detach(); connection.rollback()

    def test_an_input_over_the_request_bound_is_an_error_and_the_transaction_stays_usable(self):
        """@covers CONTRACT-016-AC21"""
        connection, host, assembly, tx = self.ready(graph_tests.add_node, document_ids=('adoc',))
        graph = self.graph(assembly)
        failed = self.put_name(graph, tx, 'x' * 8_388_608, ExpectAbsent())
        self.assertIsInstance(failed, Error, repr(failed)[:400])
        self.assertEqual(failed.error.code, 'execution_obligation')
        self.assertIsInstance(self.put_name(graph, tx, 'small', ExpectAbsent()).value, GraphApplied)
        self.assertEqual(self.name_of(graph, tx), (1, 'small'))
        host.detach(); connection.rollback()
