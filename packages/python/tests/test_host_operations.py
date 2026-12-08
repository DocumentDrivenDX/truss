# SPDX-License-Identifier: MIT OR Apache-2.0
"""Program loop of truss.host_operations without a database (fake statement executor)."""
import json
import unittest

import psycopg

from truss import host_operations as ops


class StatementRefused(psycopg.errors.DatabaseError):
    def __init__(self, sqlstate):
        super().__init__('refused')
        self.sqlstate = sqlstate


def program(*statements, obligations=('text_results', 'operation_savepoint')):
    return {'obligations': list(obligations), 'statements': list(statements)}


def statement(sql='SELECT $1::text', columns=1, *values):
    return {'sql': sql, 'columns': columns, 'params': [{'value': v} for v in values]}


class ProgramLoopTests(unittest.TestCase):
    def run_program(self, program_, outcomes, propagate=()):
        log = []
        def run(sql, params):
            log.append((sql, params))
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        controls = []
        result = ops._execute_program(program_, run, controls.append, propagate)
        return result, log, controls

    def test_rows_and_parameters_pass_unchanged_and_the_savepoint_is_released(self):
        result, log, controls = self.run_program(program(statement('SELECT $2::text,$1::text', 2, 'a', 'b')), [([25, 25], [['b', 'a']])])
        self.assertEqual(result, {'statements': [{'rows': [['b', 'a']]}]})
        self.assertEqual(log, [('SELECT $2::text,$1::text', ['a', 'b'])])
        self.assertEqual(controls, ['SAVEPOINT truss_operation', 'RELEASE SAVEPOINT truss_operation'])

    def test_statement_error_is_recorded_stops_the_program_and_rolls_back(self):
        result, log, controls = self.run_program(program(statement(), statement()), [StatementRefused('22012')])
        self.assertEqual(result, {'statements': [{'error': {'class': 'native', 'sqlstate': '22012'}}]})
        self.assertEqual(len(log), 1)
        self.assertEqual(controls, ['SAVEPOINT truss_operation', 'ROLLBACK TO SAVEPOINT truss_operation', 'RELEASE SAVEPOINT truss_operation'])

    def test_a_classified_sqlstate_propagates_to_the_host_without_cleanup(self):
        controls = []
        def run(sql, params):
            raise StatementRefused('57014')
        with self.assertRaises(StatementRefused):
            ops._execute_program(program(statement()), run, controls.append, ('57014',))
        self.assertEqual(controls, ['SAVEPOINT truss_operation'])

    def test_column_count_and_type_obligations(self):
        for described in (([25, 25], [['a', 'b']]), ([23], [['1']]), ([], [])):
            result, _, controls = self.run_program(program(statement()), [described])
            self.assertEqual((result['outcome'], result['class']), ('error', 'execution_obligation'))
            self.assertEqual(controls[-2:], ['ROLLBACK TO SAVEPOINT truss_operation', 'RELEASE SAVEPOINT truss_operation'])

    def test_unknown_obligation_and_non_text_parameters_run_nothing(self):
        for bad in (program(statement(), obligations=('prepared',)), {'obligations': [], 'statements': 'x'},
                    program({'sql': 'SELECT $1', 'columns': 1, 'params': [{'value': 7}]})):
            result, log, controls = self.run_program(bad, [])
            self.assertEqual(result['class'], 'execution_obligation')
            self.assertEqual((log, controls), ([], []))

    def test_protocol_follows_the_operation_and_the_pair_is_driven_to_an_outcome(self):
        requests, checks = [], []
        def compile_(request):
            requests.append(json.loads(request))
            return json.dumps({'program': program(statement('SELECT $1::text', 1, 'x'))})
        def check(program_, results):
            checks.append(json.loads(results))
            return json.dumps({'outcome': 'ok', 'value': checks[-1]['statements'][0]['rows']})
        pair = (compile_, check)
        executed = lambda p: {'statements': [{'rows': [['x']]}]}
        self.assertEqual(ops._drive('graph.read', {'a': 1}, pair, executed), {'outcome': 'ok', 'value': [['x']]})
        ops._drive('installation.inspect', None, pair, executed)
        self.assertEqual([(r['protocol'], r['operation'], r['input']) for r in requests],
                         [('truss-host/0.2', 'graph.read', {'a': 1}), ('truss-host/0.1', 'installation.inspect', {})])

    def test_missing_pair_is_an_obligation_error(self):
        saved = ops._weft_pair
        ops._weft_pair = lambda operation: None
        try:
            self.assertEqual(ops.run_operation(None, 'graph.read', {})['class'], 'execution_obligation')
        finally:
            ops._weft_pair = saved

    def test_execute_bound_refuses_nul(self):
        with self.assertRaises(ValueError):
            ops.execute_bound(None, 'SELECT $1', ['a\0b'])


if __name__ == '__main__':
    unittest.main()
