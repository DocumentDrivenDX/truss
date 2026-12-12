# SPDX-License-Identifier: MIT OR Apache-2.0
"""ADR-011 D8: the graph interface's write path passes its scoped closure check."""
import time

import pytest

from truss.contracts import TextValue
from truss.graph import DeleteEdge, DeleteObject, ExpectAbsent, GraphApplied
from truss.graph_closure import GRAPH_ENTRY_ROUTINES, _REFERENCE, _baseline, _implicit, inspect_graph_closure
import test_graph_interface_native as graph_tests
from test_graph_copy_store_native import database, postgres  # pytest fixtures


def release_closure(entries=GRAPH_ENTRY_ROUTINES, profile=None):
    """Independent oracle for Weft's closure: routine signatures reachable from the entry names in the packaged release's definitions."""
    profile = _baseline() if profile is None else profile
    by_name = {}
    for name, arguments, definition in profile['inventory']['routines']:
        by_name.setdefault(name, []).append((name, arguments, definition))
    # Writes also run trigger functions and the expressions of indexes, constraints and
    # column defaults; every routine those name is reachable from any write.
    implicit = _implicit(profile)
    seen, pending = {}, [r for name in (*entries, *implicit) for r in by_name.get(name, ())]
    missing = tuple(sorted(name for name in entries if name not in by_name))
    while pending:
        name, arguments, definition = pending.pop()
        if (name, arguments) in seen:
            continue
        seen[(name, arguments)] = definition
        for referenced in set(_REFERENCE.findall(definition)):
            pending.extend(by_name.get(referenced, ()))
    return seen, missing



class GraphClosureTests(graph_tests.GraphInterfaceTests):
    for _name in tuple(n for n in dir(graph_tests.GraphInterfaceTests) if n.startswith('test_')):
        locals()[_name] = None

    def inspect(self, **roles):
        self.admin.execute('BEGIN')
        try:
            return inspect_graph_closure(self.admin, **roles)
        finally:
            self.admin.rollback()

    def exercise(self):
        """Every graph operation, run as the module writer with function tracking on."""
        self.admin.execute("ALTER ROLE consumer SET track_functions='all'")
        self.admin.execute('SELECT pg_stat_reset()')
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        operations = (self.put('a', ExpectAbsent()), self.put('b'), self.link('e1', 'a', 'b', weight=TextValue(kind='integer', text='1')))
        self.assertIsInstance(self.apply(graph, tx, *operations, request_id='closure'), GraphApplied)
        host.detach(); connection.commit()
        connection, host, assembly, tx = self.consumer()
        graph = self.graph(assembly)
        self.assertTrue(self.apply(graph, tx, *operations, request_id='closure').replayed)
        self.apply(graph, tx, self.put('c'), self.link('e1', 'a', 'c'))
        self.assertEqual(self.apply(graph, tx, DeleteObject(type=graph_tests.NODE, key=('c',))).kind, 'has_edges')
        deleted_edge = self.apply(graph, tx, DeleteEdge(type=graph_tests.LINK, key=('e1',)), DeleteObject(type=graph_tests.NODE, key=('c',)))
        edge_identity = deleted_edge.results[0].identity
        graph.read_object_by_key(tx, node_type=graph_tests.NODE, key=('a',))
        graph.read_edge_by_key(tx, edge_type=graph_tests.LINK, key=('e1',))
        graph.list_incident_edges(tx, node_type=graph_tests.NODE, key=('a',))
        graph.entity_revisions(tx, node_type=graph_tests.NODE, key=('a',))
        graph.entity_revisions(tx, edge_type=graph_tests.LINK, identity=edge_identity)
        graph.read_feed_after(tx)
        host.detach(); connection.rollback(); connection.close()
        for _ in range(50):
            time.sleep(0.1)
            self.admin.execute('SELECT pg_stat_clear_snapshot()')
            rows = self.admin.execute("SELECT funcname FROM pg_stat_user_functions WHERE schemaname='truss'").fetchall()
            if any(r[0] == 'person_graph_read_after' for r in rows):
                return {r[0] for r in rows}
        self.fail('function statistics were not flushed')

    def test_write_path_passes_the_scoped_closure_check(self):
        """@covers CONTRACT-016-AC11"""
        connection, host, assembly, tx = self.ready(graph_tests.add_graph, document_ids=('adoc',))
        host.detach(); connection.rollback()
        observed = self.exercise()
        closure, missing = release_closure()
        self.assertEqual(missing, ())
        names = {name for name, _ in closure}
        self.assertEqual(sorted(observed - names), [])
        self.assertLessEqual({n for n in observed if n.startswith('person_')} | {'read_history'}, set(GRAPH_ENTRY_ROUTINES))
        self.assertIn('person_graph_entity_events', observed)  # CONTRACT-020 D-4: history reads one routine call per entity, not read_history pages
        report = self.inspect(reader_roles=('group_reader',), writer_roles=('group_writer',), caller_roles=('consumer',))
        self.assertEqual(report.problems, ())
        self.assertTrue(report.passed)

    def test_closure_check_reports_widened_grants(self):
        """@covers CONTRACT-016-AC11"""
        connection, host, assembly, tx = self.ready(graph_tests.add_graph, document_ids=('adoc',))
        host.detach(); connection.rollback()
        self.admin.execute('GRANT EXECUTE ON FUNCTION truss.graph_read_after(text,int,jsonb,int,text,text) TO PUBLIC')
        self.admin.execute('GRANT EXECUTE ON FUNCTION truss.apply_group(bytea,bytea,bytea,text,text) TO group_writer WITH GRANT OPTION')
        self.admin.execute('GRANT SELECT ON truss.edge TO group_writer')
        self.admin.execute('REVOKE EXECUTE ON FUNCTION truss.graph_edge_by_key(text,text,text,text,text,text) FROM group_reader')
        self.admin.execute('ALTER FUNCTION truss.graph_incident_edges(bigint,int,text,int,jsonb,int,int,text,text) RESET search_path')
        report = self.inspect(reader_roles=('group_reader',), writer_roles=('group_writer',), caller_roles=('consumer',))
        problems = '\n'.join(report.problems)
        self.assertIn('graph_incident_edges(node_id bigint, node_type integer, direction text, selected_rel_type integer, after_cursor jsonb, '
                      'maximum_edges integer, maximum_bytes integer, expected_release text, expected_digest text): search_path not pinned', problems)
        self.assertIn('definition differs from the release', problems)
        self.assertIn('graph_read_after(', problems)
        self.assertIn('EXECUTE granted to PUBLIC', problems)
        self.assertIn('EXECUTE granted to group_writer WITH GRANT OPTION', problems)
        self.assertIn('role group_writer holds a privilege on relation truss.edge', problems)
        self.assertIn('role consumer holds a privilege on relation truss.edge', problems)
        self.assertIn('lacks the release grant', problems)
        self.assertFalse(report.passed)



@pytest.fixture(scope='module')
def copy_weft():
    weft = pytest.importorskip('weft')
    if getattr(weft, 'TRUSS_HOST_PROTOCOL', None) != 'truss-host/0.3':
        pytest.skip('copy-store admission requires a Weft wheel with truss-host/0.3')
    return weft


def test_changed_answer_is_refused(database, copy_weft, monkeypatch):
    """@covers CONTRACT-016-AC18"""
    import truss.graph_closure as closure
    from truss._migration_verify import structure
    from test_graph_copy_store_native import install_copy_store, module_roles

    installed = install_copy_store(database)
    reader, writer = module_roles(database)
    baseline = closure._baseline()

    # Observe each changed installation the same way as the generator observes
    # the baseline. The new baseline must not replace the independent fixed body.
    def inspection(expected):
        with database.cursor() as cursor:
            cursor.execute('SET LOCAL search_path=pg_catalog,pg_temp')
            changed = {**baseline, 'inventory': structure(cursor)}
        with monkeypatch.context() as patch:
            patch.setattr(closure, '_baseline', lambda: changed)
            report = closure.inspect_graph_closure(database, reader_roles=(reader,), writer_roles=(writer,),
                                                   registrar_role=installed.registrar_role)
        assert not report.passed
        assert any(expected in problem for problem in report.problems), report.problems

    create_answer = """CREATE OR REPLACE FUNCTION truss.graph_changes_answer(after_position text,person oid)
        RETURNS SETOF text LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex
        BEGIN ATOMIC {}; END"""
    function = """CREATE FUNCTION public.copy_probe(text,text) RETURNS boolean LANGUAGE sql STABLE
        SET search_path=pg_catalog,pg_temp AS 'SELECT EXISTS(SELECT 1 FROM truss.setting)'"""
    for setup, query, unexpected in (
        (None, 'SELECT key FROM truss.setting', 'truss.setting'),
        ('CREATE VIEW public.copy_probe_view AS SELECT key FROM truss.setting',
         'SELECT key FROM public.copy_probe_view', 'public.copy_probe_view'),
        (function, "SELECT public.copy_probe('a'::text,'b'::text)::text", 'public.copy_probe(text, text)'),
        (function + '; CREATE OPERATOR public.=== (FUNCTION=public.copy_probe, LEFTARG=text, RIGHTARG=text)',
         "SELECT ('a'::text OPERATOR(public.===) 'b'::text)::text", 'public.===(text, text)'),
        (None, "SELECT has_table_privilege('truss.graph_copy_item'::text,'SELECT'::text)::text",
         'pg_catalog.has_table_privilege(text, text)'),
    ):
        with database.transaction(force_rollback=True):
            if setup:
                database.execute(setup)
            database.execute(create_answer.format(query))
            if setup is None and unexpected == 'truss.setting':
                with pytest.raises(ValueError, match='registrar_role is required to inspect a copy store'):
                    inspect_graph_closure(database, reader_roles=(reader,), writer_roles=(writer,))
            inspection(unexpected)
    for ddl in (
        'CREATE POLICY copy_probe_policy ON truss.graph_copy_item USING (true)',
        'CREATE TABLE public.copy_probe_child () INHERITS (truss.graph_copy_item)',
        'ALTER TABLE truss.graph_copy_item OWNER TO CURRENT_USER',
    ):
        with database.transaction(force_rollback=True):
            database.execute(ddl)
            inspection('truss.graph_copy_item: not a plain table')
    with database.transaction(force_rollback=True):
        definition = database.execute(
            "SELECT pg_get_functiondef('truss.graph_changes(text,text,text)'::regprocedure)"
        ).fetchone()[0]
        changed = definition.replace('selected copy-store runtime required', 'selected copy-store runtime required!')
        assert changed != definition
        database.execute(changed)
        inspection('graph_changes(text, text, text): fixed definition differs')


def test_changes_entry_requires_fixed_body(database, copy_weft):
    from truss.graph import _release
    from truss.graph_closure import _baseline_input
    from truss.host_operations import run_operation
    from test_graph_copy_store_native import install_copy_store, module_roles

    install_copy_store(database)
    reader, writer = module_roles(database)
    with database.transaction():
        outcome = run_operation(database, 'graph.closure.inspect', {
            'release': _release(), 'baseline': _baseline_input(_baseline()), 'entries': ['person_graph_changes'],
            'reader_roles': [reader], 'writer_roles': [writer],
        })
    assert outcome.get('value', {}).get('passed') is not True, outcome
    assert 'person_graph_changes: fixed body not checked' in outcome['value']['problems'], outcome
