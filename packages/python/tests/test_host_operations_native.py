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

    def test_setup_lasts(self):
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        rounds = []
        def compile_(request):
            return json.dumps({'program': _program(
                "INSERT INTO host_work VALUES ('gone') RETURNING (1 / 0)::pg_catalog.text",
                obligations=('text_results', 'operation_savepoint', 'transaction_setup'),
                setup="SELECT pg_catalog.set_config('truss.host_marker', 'kept', true)")})
        def check(program, results):
            rounds.append(json.loads(results))
            if len(rounds) == 1:
                return json.dumps({'program': _program("SELECT pg_catalog.current_setting('truss.host_marker', true)")})
            return json.dumps({'outcome': 'ok', 'value': rounds[-1]['statements'][0]['rows']})
        outcome = ops.run_operation(self.connection, 'object.read_by_key', {}, pair=(compile_, check))
        self.assertEqual(outcome, {'outcome': 'ok', 'value': [['kept']]})
        self.assertEqual(self.rows(), ['keep'])

        def compile_bad(request):
            return json.dumps({'program': _program(
                "INSERT INTO host_work VALUES ('nope') RETURNING value",
                obligations=('text_results', 'operation_savepoint', 'transaction_setup'),
                setup='SELECT (1 / 0)::pg_catalog.text')})
        def check_bad(program, results):
            raise AssertionError('check ran after a failed setup')
        failed = ops.run_operation(self.connection, 'object.read_by_key', {}, pair=(compile_bad, check_bad))
        self.assertEqual((failed['outcome'], failed['class'], failed['sqlstate']), ('error', 'native', '22012'))
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        self.connection.execute('SELECT 1')

    def test_checked_savepoint(self):
        host, transaction = self.custody()
        def run(kind):
            self.connection.execute('DELETE FROM host_work')
            self.connection.execute("INSERT INTO host_work VALUES ('keep')")
            seen = []
            def compile_(request):
                return json.dumps({'program': _program(
                    "INSERT INTO host_work VALUES ('write') RETURNING value",
                    obligations=('text_results', 'checked_savepoint'))})
            def check(program, results):
                seen.append(self.rows())
                if kind == 'raise':
                    raise RuntimeError('caller')
                return json.dumps({'outcome': kind, 'code': 'busy', 'detail': {}} if kind == 'refused'
                                  else {'outcome': kind, 'class': 'execution_obligation', 'message': 'no'} if kind == 'error'
                                  else {'outcome': 'ok', 'value': {'kept': True}})
            outcome = ops.run_operation_in_transaction(host, transaction, 'graph.replace', {}, pair=(compile_, check))
            return outcome, seen, self.rows()
        ok, seen, rows = run('ok')
        self.assertEqual(ok.value['outcome'], 'ok')
        self.assertEqual(seen, [['keep', 'write']])
        self.assertEqual(rows, ['keep', 'write'])
        refused, seen, rows = run('refused')
        self.assertEqual(refused.value['outcome'], 'refused')
        self.assertEqual(seen, [['keep', 'write']])
        self.assertEqual(rows, ['keep'])
        error, seen, rows = run('error')
        self.assertEqual(error.value['outcome'], 'error')
        self.assertEqual(seen, [['keep', 'write']])
        self.assertEqual(rows, ['keep'])

        self.connection.execute('DELETE FROM host_work')
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        def compile_(request):
            return json.dumps({'program': _program(
                "INSERT INTO host_work VALUES ('write') RETURNING value",
                obligations=('text_results', 'checked_savepoint'))})
        def check(program, results):
            raise RuntimeError('caller')
        with self.assertRaises(RuntimeError):
            ops.run_operation(self.connection, 'graph.replace', {}, pair=(compile_, check))
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)

    def test_first_cause_is_kept(self):
        def compile_(request):
            return json.dumps({'program': {
                'obligations': ['text_results', 'checked_savepoint'],
                'statements': [
                    {'sql': "SELECT 'ok'::pg_catalog.text", 'params': [], 'columns': 1},
                    {'sql': 'RELEASE SAVEPOINT truss_operation', 'params': [], 'columns': 0},
                ]}})
        def check(program, results):
            return json.dumps({'outcome': 'refused', 'code': 'busy', 'detail': {'message': '55P03'}})
        outcome = ops.run_operation(self.connection, 'graph.replace', {}, pair=(compile_, check))
        self.assertEqual(outcome['outcome'], 'refused')
        self.assertEqual(outcome['code'], 'busy')
        self.assertIs(outcome['transaction_unusable'], True)

    def test_stream(self):
        statuses = []
        original = self.connection.execute
        def execute(query, *args, **kwargs):
            if isinstance(query, str) and 'truss_operation' in query and query.startswith(('ROLLBACK', 'RELEASE')):
                statuses.append(self.connection.info.transaction_status)
            return original(query, *args, **kwargs)
        self.connection.execute = execute
        self.addCleanup(setattr, self.connection, 'execute', original)
        active = psycopg.pq.TransactionStatus.ACTIVE

        trace, items, checked = [], [], []
        def row_check(program, state, row):
            trace.append((json.loads(state), json.loads(row)[0]))
            if trace[-1][1] == 'bad':
                return json.dumps({'outcome': 'error', 'class': 'execution_obligation', 'message': 'bad row'})
            return json.dumps({'state': {'prev': trace[-1][1], 'n': len(trace)}, 'items': [trace[-1][1]]})
        def check(program, results):
            checked.append(json.loads(results))
            entry = checked[-1]['statements'][0]
            if 'error' in entry or not entry.get('stream') or entry['stream'].get('n') != 10000:
                return json.dumps({'outcome': 'error', 'class': 'execution_obligation', 'message': 'Answer ended before its last row'})
            return json.dumps({'outcome': 'ok', 'value': {'n': entry['stream']['n']}})
        def on_item(item):
            items.append(item)
        outcome = ops.run_operation(self.connection, 'graph.changes', {'after': None}, pair=(self._stream_compile(
            'SELECT n::pg_catalog.text FROM pg_catalog.generate_series(1, 10000) AS n'), check, row_check), on_item=on_item)
        self.assertEqual(outcome, {'outcome': 'ok', 'value': {'n': 10000}})
        self.assertEqual([row for _, row in trace], [str(n) for n in range(1, 10001)])
        self.assertIsNone(trace[0][0])
        self.assertEqual(trace[1][0], {'prev': '1', 'n': 1})
        self.assertEqual(trace[-1][0], {'prev': '9999', 'n': 9999})
        self.assertEqual(items, [str(n) for n in range(1, 10001)])
        self.assertTrue(statuses)
        self.assertNotIn(active, statuses)

        def scenario(sql, row_check, check, on_item):
            statuses.clear()
            outcome = ops.run_operation(self.connection, 'graph.changes', {'after': None},
                                        pair=(self._stream_compile(sql), check, row_check), on_item=on_item)
            self.assertNotEqual(outcome.get('outcome'), 'ok')
            self.assertTrue(statuses)
            self.assertNotIn(active, statuses)
            self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
            self.connection.execute('SELECT 1')
            return outcome

        trace.clear()
        items.clear()
        scenario("SELECT CASE WHEN n <= 10000 THEN n::pg_catalog.text ELSE (1 / (n - 10001))::pg_catalog.text END "
                 "FROM pg_catalog.generate_series(1, 10001) AS n", row_check, check, on_item)
        self.assertEqual(len(items), 10000)

        items.clear()
        def early_check(program, results):
            entry = json.loads(results)['statements'][0]
            if entry.get('stream') and entry['stream'].get('end'):
                return json.dumps({'outcome': 'ok'})
            return json.dumps({'outcome': 'error', 'class': 'execution_obligation', 'message': 'Answer ended before its last row'})
        scenario('SELECT n::pg_catalog.text FROM pg_catalog.generate_series(1, 3) AS n', row_check, early_check, on_item)
        self.assertEqual(items, ['1', '2', '3'])

        def fail_row(program, state, row):
            if json.loads(row)[0] == '2':
                return json.dumps({'outcome': 'error', 'class': 'execution_obligation', 'message': 'bad row'})
            return row_check(program, state, row)
        def no_check(program, results):
            raise AssertionError('final check')
        items.clear()
        scenario("SELECT n::pg_catalog.text FROM pg_catalog.generate_series(1, 4) AS n", fail_row, no_check, on_item)
        self.assertEqual(items, ['1'])

        def explode(item):
            if item == '2':
                raise RuntimeError('caller')
            items.append(item)
        items.clear()
        statuses.clear()
        with self.assertRaises(RuntimeError):
            ops.run_operation(self.connection, 'graph.changes', {'after': None}, pair=(self._stream_compile(
                'SELECT n::pg_catalog.text FROM pg_catalog.generate_series(1, 4) AS n'), no_check, row_check), on_item=explode)
        self.assertEqual(items, ['1'])
        self.assertTrue(statuses)
        self.assertNotIn(active, statuses)
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        self.connection.execute('SELECT 1')

        host, transaction = self.custody(statement_timeout_ms=50)
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        cancelled = ops.run_operation_in_transaction(host, transaction, 'graph.changes', {'after': None}, pair=(
            self._stream_compile('SELECT pg_catalog.pg_sleep(5)::pg_catalog.text'), check, row_check), on_item=on_item)
        self.assertIsInstance(cancelled, Error)
        self.assertEqual(cancelled.error.code, 'cancelled')
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        again = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT 1::text')).pair)
        self.assertIsInstance(again, Ok)

    def test_two_streams(self):
        seen = []
        def row_check(program, state, row):
            seen.append(json.loads(state))
            return json.dumps({'state': {'n': len(seen)}, 'items': []})
        def check(program, results):
            stream = json.loads(results)['statements'][0]['stream']
            if stream is None or 'end' not in stream:
                return json.dumps({'outcome': 'error', 'class': 'execution_obligation', 'message': 'Answer ended before its last row'})
            return json.dumps({'outcome': 'ok'})
        sql = "SELECT 'end'::pg_catalog.text"
        pair = (self._stream_compile(sql), check, row_check)
        first = ops.run_operation(self.connection, 'graph.changes', {'after': None}, pair=pair, on_item=lambda item: None)
        self.assertEqual(first['outcome'], 'error')
        pair = (self._stream_compile(sql), check, row_check)
        def row_check_end(program, state, row):
            seen.append(json.loads(state))
            return json.dumps({'state': {'end': True}, 'items': []})
        second = ops.run_operation(self.connection, 'graph.changes', {'after': None},
                                   pair=(self._stream_compile(sql), check, row_check_end), on_item=lambda item: None)
        self.assertEqual(second['outcome'], 'ok')
        self.assertIsNone(seen[0])
        self.assertIsNone(seen[1])

    def test_caller_item_error_is_raised(self):
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        cause = OSError('callback cause')
        mine = psycopg.OperationalError('from my other database')
        def on_item(item):
            raise mine from cause
        with self.assertRaises(psycopg.OperationalError) as caught:
            ops.run_operation(self.connection, 'graph.changes', {'after': None}, pair=(self._stream_compile(
                "SELECT 'a'::pg_catalog.text"), self._no_final_check, self._one_item), on_item=on_item)
        self.assertIs(caught.exception, mine)
        self.assertIs(caught.exception.__cause__, cause)
        self.assertFalse(getattr(mine, 'transaction_unusable', False))
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        self.connection.execute('SELECT 1')

    def test_caller_item_error_is_raised_in_custody(self):
        host, transaction = self.custody()
        self.connection.execute("INSERT INTO host_work VALUES ('keep')")
        cause = OSError('callback cause')
        for mine in (RuntimeError('mine'), ValueError('mine'), psycopg.errors.SerializationFailure('mine')):
            def on_item(item, mine=mine):
                raise mine from cause
            with self.assertRaises(type(mine)) as caught:
                ops.run_operation_in_transaction(host, transaction, 'graph.changes', {'after': None}, pair=(
                    self._stream_compile("SELECT 'a'::pg_catalog.text"), self._no_final_check, self._one_item),
                    on_item=on_item)
            self.assertIs(caught.exception, mine)
            self.assertIs(caught.exception.__cause__, cause)
            self.assertFalse(getattr(mine, 'transaction_unusable', False))
        self.assertEqual(self.rows(), ['keep'])
        self.assertEqual(self.connection.info.transaction_status, psycopg.pq.TransactionStatus.INTRANS)
        again = ops.run_operation_in_transaction(host, transaction, 'graph.demo', {}, pair=FakePair(statement('SELECT 1::text')).pair)
        self.assertIsInstance(again, Ok)

    def test_refusal_survives_a_failed_cleanup(self):
        host, transaction = self.custody()
        def compile_(request):
            return json.dumps({'program': {
                'obligations': ['text_results', 'checked_savepoint'],
                'statements': [
                    {'sql': "SELECT 'ok'::pg_catalog.text", 'params': [], 'columns': 1},
                    {'sql': 'RELEASE SAVEPOINT truss_operation', 'params': [], 'columns': 0},
                ]}})
        def check(program, results):
            return json.dumps({'outcome': 'refused', 'code': 'busy', 'detail': {'message': '55P03'}})
        outcome = ops.run_operation_in_transaction(host, transaction, 'graph.replace', {}, pair=(compile_, check))
        self.assertIsInstance(outcome, Ok, outcome)
        self.assertEqual(outcome.value['outcome'], 'refused')
        self.assertEqual(outcome.value['code'], 'busy')
        self.assertIs(outcome.value['transaction_unusable'], True)

    @staticmethod
    def _one_item(program, state, row):
        return json.dumps({'state': {}, 'items': ['x']})

    @staticmethod
    def _no_final_check(program, results):
        raise AssertionError('final check')

    def _stream_compile(self, sql):
        def compile_(request):
            self.assertEqual(json.loads(request)['protocol'], 'truss-host/0.3')
            return json.dumps({'program': {
                'obligations': ['text_results', 'transaction_setup', 'checked_savepoint', 'stream_rows'],
                'setup': {'sql': "SELECT pg_catalog.set_config('truss.host_marker', 'stream', true)", 'params': [], 'columns': 1},
                'statements': [{'sql': sql, 'params': [], 'columns': 1}]}})
        return compile_


def _program(sql, *values, obligations=('text_results', 'operation_savepoint'), columns=1, setup=None):
    body = {'obligations': list(obligations), 'statements': [statement(sql, *values, columns=columns)]}
    if setup is not None:
        body['setup'] = {'sql': setup, 'params': [], 'columns': 1}
    return body


if __name__ == '__main__':
    unittest.main()
