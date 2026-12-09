# SPDX-License-Identifier: MIT OR Apache-2.0
"""truss.host_operations on PostgreSQL: server-side $n parameters and host custody (CONTRACT-020 R-1, R-2)."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import psycopg

from truss import Error, LocalPostgres, Ok, adopt_psycopg_host
from truss import host_operations as ops


class FakePair:
    """A (compile, check) pair: compile returns one program; check echoes the rows, or the error, of its statements."""
    def __init__(self, *statements):
        self.statements = statements
        self.checked = []
        self.pair = (self.compile, self.check)

    def compile(self, request):
        self.request = json.loads(request)
        return json.dumps({'program': {'obligations': ['text_results', 'operation_savepoint'], 'statements': list(self.statements)}})

    def check(self, program, results):
        self.checked.append(json.loads(results))
        return json.dumps({'outcome': 'ok', 'value': self.checked[-1]['statements']})


def statement(sql, *values, columns=1):
    return {'sql': sql, 'columns': columns, 'params': [{'value': v} for v in values]}


class HostOperationsNativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix='truss-host-operations-'))
        cls.runtime = LocalPostgres(cls.root / 'data')
        cls.addClassCleanup(shutil.rmtree, cls.root)
        cls.addClassCleanup(cls.runtime.__exit__, None, None, None)
        cls.runtime.__enter__()

    def setUp(self):
        self.connection = psycopg.connect(**psycopg.conninfo.conninfo_to_dict(self.runtime.info.connection_uri), autocommit=False,
                                          options='-c statement_timeout=10000')
        self.addCleanup(self.connection.close)
        self.connection.execute('CREATE TEMP TABLE host_work(value text)')

    def rows(self):
        return [r[0] for r in self.connection.execute('SELECT value FROM host_work ORDER BY value').fetchall()]

    def custody(self, **options):
        host = adopt_psycopg_host(self.connection, **options)
        self.addCleanup(host.detach)
        return host, host.adopt_transaction().value

    # R-1: $n parameters, text results, bare connection.
    def test_bare_connection_runs_dollar_parameters_with_text_results(self):
        fake = FakePair(statement('SELECT $2::pg_catalog.text OPERATOR(pg_catalog.||) $1::pg_catalog.text, $1::pg_catalog.text', 'b', 'a', columns=2))
        outcome = ops.run_operation(self.connection, 'graph.demo', {}, pair=fake.pair)
        self.assertEqual(outcome, {'outcome': 'ok', 'value': [{'rows': [['ab', 'b']]}]})
        self.assertEqual(fake.request['protocol'], 'truss-host/0.2')

    def test_bare_connection_error_is_contained_and_the_caller_transaction_survives(self):
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        fake = FakePair(statement("INSERT INTO host_work VALUES ($1::text) RETURNING value", 'lost'),
                        statement('SELECT (1 / $1::int)::text', '0'))
        outcome = ops.run_operation(self.connection, 'graph.demo', {}, pair=fake.pair)
        self.assertEqual(outcome['value'], [{'rows': [['lost']]}, {'error': {'class': 'native', 'sqlstate': '22012'}}])
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)

    def test_result_column_obligations(self):
        for sql, columns in (('SELECT 1::int', 1), ('SELECT $1::text', 2)):
            outcome = ops.run_operation(self.connection, 'graph.demo', {}, pair=FakePair(statement(sql, 'x', columns=columns)).pair
                                        if sql.startswith('SELECT $') else FakePair(statement(sql, columns=columns)).pair)
            self.assertEqual((outcome['outcome'], outcome['class']), ('error', 'execution_obligation'))

    def test_null_and_empty_text_parameters(self):
        fake = FakePair(statement('SELECT ($1::pg_catalog.text IS NULL)::pg_catalog.text, $1::pg_catalog.text', '', columns=2))
        self.assertEqual(ops.run_operation(self.connection, 'graph.demo', {}, pair=fake.pair)['value'], [{'rows': [['false', '']]}])

    # R-2: host custody.
    def test_custody_runs_parameterized_effects_and_keeps_the_handle_usable(self):
        host, transaction = self.custody()
        fake = FakePair(statement('INSERT INTO host_work VALUES ($1::text) RETURNING value', 'one'),
                        statement('SELECT pg_catalog.count(*)::pg_catalog.text FROM host_work WHERE value OPERATOR(pg_catalog.=) $1::pg_catalog.text', 'one'))
        outcome = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=fake.pair)
        self.assertIsInstance(outcome, Ok, outcome)
        self.assertEqual(outcome.value['value'], [{'rows': [['one']]}, {'rows': [['1']]}])
        self.assertEqual(self.rows(), ['one'])
        again = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT $1::text', 'two')).pair)
        self.assertEqual(again.value['value'], [{'rows': [['two']]}])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)

    def test_custody_contains_a_statement_error_in_the_savepoint(self):
        host, transaction = self.custody()
        fake = FakePair(statement('INSERT INTO host_work VALUES ($1::text) RETURNING value', 'lost'), statement('SELECT (1 / $1::int)::text', '0'))
        outcome = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=fake.pair)
        self.assertEqual(outcome.value['value'], [{'rows': [['lost']]}, {'error': {'class': 'native', 'sqlstate': '22012'}}])
        self.assertEqual(self.rows(), [])
        # The caller's transaction and the handle are still usable.
        self.assertIsInstance(ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT 1::text')).pair), Ok)

    def test_custody_refuses_a_stale_or_foreign_handle(self):
        host, transaction = self.custody()
        self.connection.rollback()
        outcome = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT 1::text')).pair)
        self.assertIsInstance(outcome, Error)
        self.assertEqual(outcome.error.code, 'invalid_transaction')
        outcome = ops.run_operation_in_transaction(host, object(), 'graph.demo', {}, pair=FakePair(statement('SELECT 1::text')).pair)
        self.assertEqual(outcome.error.code, 'invalid_transaction')

    def test_custody_applies_the_host_statement_timeout_and_reports_cancellation(self):
        host, transaction = self.custody(statement_timeout_ms=50)
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        outcome = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT pg_catalog.pg_sleep($1::pg_catalog.float8)::pg_catalog.text', '5')).pair)
        self.assertIsInstance(outcome, Error)
        self.assertEqual((outcome.error.code, outcome.error.sql_state), ('cancelled', '57014'))
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        self.assertEqual(self.connection.execute('SHOW statement_timeout').fetchone()[0], '10s')

    def test_custody_function_cursor_refuses_server_bound_sql(self):
        from truss.psycopg_host import _FunctionCursor
        with self.assertRaises(ValueError):
            _FunctionCursor.execute_server_bound(object.__new__(_FunctionCursor), 'SELECT $1', ['x'])


if __name__ == '__main__':
    unittest.main()
