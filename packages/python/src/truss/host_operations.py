# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-015 ``truss-host/0.1`` operations on a caller's psycopg transaction.

Weft owns every statement, its planning and its decoding (ADR-010). This module
only passes the request to Weft's compile, runs the returned statements in an
operation savepoint with text results on the caller's open transaction, and
passes the rows to Weft's check until Weft returns an outcome. It never begins,
commits or rolls back the caller's transaction.
"""
import json

PROTOCOL = 'truss-host/0.1'
_KNOWN_OBLIGATIONS = frozenset({'text_results', 'operation_savepoint'})
_TEXT_OID = 25


def _error(cls: str, message: str) -> dict:
    return {'outcome': 'error', 'class': cls, 'message': message}


def _weft_pair(operation: str):
    try:
        import weft
    except ImportError:
        return None
    stem = 'truss_' + operation.replace('.', '_') + '_json'
    compile_, check = getattr(weft, 'compile_' + stem, None), getattr(weft, 'check_' + stem, None)
    if not (callable(compile_) and callable(check)):
        return None
    return compile_, check


def _statement_error(error: BaseException) -> dict:
    state = getattr(error, 'sqlstate', None)
    if state:
        return {'error': {'class': 'native', 'sqlstate': state}}
    return {'error': {'class': 'transport_lost'}}


def _execute(connection, program: dict) -> dict:
    """Run the program in one savepoint; return results or a terminal error."""
    if type(program.get('obligations')) is not list or not set(program['obligations']) <= _KNOWN_OBLIGATIONS:
        return _error('execution_obligation', 'Unknown program obligation')
    statements = program.get('statements')
    if type(statements) is not list:
        return _error('execution_obligation', 'Program statements required')
    results = []
    import psycopg
    try:
        with connection.transaction(savepoint_name='truss_operation'):
            for statement in statements:
                params = [p.get('value') for p in statement.get('params', ())]
                if not all(type(p) is str for p in params):
                    return _error('execution_obligation', 'Text parameter values required')
                with connection.cursor(binary=False) as cursor:
                    try:
                        cursor.execute(statement['sql'], params or None, prepare=False)
                    except psycopg.errors.DatabaseError as error:
                        results.append(_statement_error(error))
                        raise _Rollback from error
                    description = cursor.description or ()
                    if (len(description) != statement.get('columns')
                            or any(column.type_code != _TEXT_OID for column in description)):
                        raise _Obligation
                    results.append({'rows': [list(row) for row in cursor.fetchall()]})
    except _Rollback:
        pass
    except _Obligation:
        return _error('execution_obligation', 'Result columns differ from the program')
    except psycopg.OperationalError:
        return _error('transport_lost', 'Connection lost during the operation')
    return {'statements': results}


class _Rollback(Exception):
    """Leave the savepoint by rolling back to it; the caller keeps its transaction."""


class _Obligation(Exception):
    """A result shape differs from the program."""


def run_operation(connection, operation: str, input: dict | None = None) -> dict:
    """Run one CONTRACT-015 operation on ``connection``'s open transaction.

    ``connection`` is a psycopg 3 connection inside a transaction the caller
    owns. Returns the outcome envelope as a dict.
    """
    pair = _weft_pair(operation)
    if pair is None:
        return _error('execution_obligation', f'Weft binding with {PROTOCOL} {operation} required')
    compile_, check = pair
    request = json.dumps({'protocol': PROTOCOL, 'operation': operation, 'input': {} if input is None else input})
    response = json.loads(compile_(request))
    while 'program' in response:
        program = response['program']
        results = _execute(connection, program)
        if 'outcome' in results:
            return results
        response = json.loads(check(json.dumps(program), json.dumps(results)))
    return response
