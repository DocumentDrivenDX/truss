# SPDX-License-Identifier: MIT OR Apache-2.0
"""CONTRACT-015/020 ``truss-host`` operations on a caller's psycopg transaction.

Weft owns every statement, its planning and its decoding (ADR-010). This module
only passes the request to Weft's compile, runs the returned statements in an
operation savepoint with text results on the caller's open transaction, and
passes the rows to Weft's check until Weft returns an outcome. It never begins,
commits or rolls back the caller's transaction.

Statements are Weft's ``$n``-parameter SQL. They run with server-side text
parameters and text results (libpq ``PQexecParams``, which psycopg's
``cursor.execute`` cannot send: it only accepts ``%s`` placeholders).

Two entry points share the program loop:

- ``run_operation`` runs on a bare connection the caller owns (installation
  inspection, before any host custody exists);
- ``run_operation_in_transaction`` runs each program as one operation of a
  ``PsycopgHost`` on an adopted ``TransactionHandle``, under that host's custody:
  its connection lease, handle and identity checks, statement timeout, operation
  deadline and containing savepoint.
"""
import json

PROTOCOL = 'truss-host/0.1'
PROTOCOL_GRAPH = 'truss-host/0.2'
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


def execute_bound(connection, query: str, parameters) -> tuple[list[int], list[list]]:
    """Run ``$n`` SQL with server-side text parameters; return (column type oids, text rows).

    Raises the psycopg error the server's refusal maps to. Text parameters are
    sent unchanged with server-inferred types; every result column is text format.
    """
    from psycopg import errors, pq
    if '\0' in query or any(p is not None and '\0' in p for p in parameters):
        raise ValueError('NUL is not a valid statement or parameter character')
    encoded = [None if p is None else p.encode('utf-8') for p in parameters]
    with connection.lock:
        result = connection.pgconn.exec_params(query.encode('utf-8'), encoded, result_format=pq.Format.TEXT)
    if result.status == pq.ExecStatus.TUPLES_OK:
        oids = [result.ftype(column) for column in range(result.nfields)]
        rows = [[None if (cell := result.get_value(row, column)) is None else cell.decode('utf-8')
                 for column in range(result.nfields)] for row in range(result.ntuples)]
        return oids, rows
    if result.status == pq.ExecStatus.COMMAND_OK:
        return [], []
    raise errors.error_from_result(result)


class _Rollback(Exception):
    """Leave the savepoint by rolling back to it; the caller keeps its transaction."""


class _Obligation(Exception):
    """A result shape differs from the program."""


def _execute_program(program: dict, statement, control, propagate=()) -> dict:
    """Run the program in one savepoint; return results or a terminal error.

    ``statement(sql, params)`` returns (column type oids, rows) or raises a psycopg
    error; ``control(sql)`` runs savepoint commands. A server error whose SQLSTATE
    is in ``propagate`` and every connection failure are raised, not recorded, so a
    host that owns containment and retry classification sees them.
    """
    if type(program.get('obligations')) is not list or not set(program['obligations']) <= _KNOWN_OBLIGATIONS:
        return _error('execution_obligation', 'Unknown program obligation')
    statements = program.get('statements')
    if type(statements) is not list:
        return _error('execution_obligation', 'Program statements required')
    for item in statements:
        params = [p.get('value') for p in item.get('params', ())]
        if not all(type(p) is str for p in params):
            return _error('execution_obligation', 'Text parameter values required')
    import psycopg
    results = []
    control('SAVEPOINT truss_operation')
    try:
        for item in statements:
            params = [p.get('value') for p in item.get('params', ())]
            try:
                oids, rows = statement(item['sql'], params)
            except psycopg.errors.DatabaseError as error:
                if getattr(error, 'sqlstate', None) in propagate:
                    raise
                results.append(_statement_error(error))
                raise _Rollback from error
            if len(oids) != item.get('columns') or any(oid != _TEXT_OID for oid in oids):
                raise _Obligation
            results.append({'rows': rows})
    except (_Rollback, _Obligation) as stop:
        control('ROLLBACK TO SAVEPOINT truss_operation')
        control('RELEASE SAVEPOINT truss_operation')
        if isinstance(stop, _Obligation):
            return _error('execution_obligation', 'Result columns differ from the program')
        return {'statements': results}
    control('RELEASE SAVEPOINT truss_operation')
    return {'statements': results}


def _execute(connection, program: dict) -> dict:
    import psycopg
    def control(command):
        connection.execute(command, prepare=False)
    try:
        return _execute_program(program, lambda query, params: execute_bound(connection, query, params), control)
    except psycopg.OperationalError:
        return _error('transport_lost', 'Connection lost during the operation')


def _drive(operation: str, input, pair, execute):
    """compile, then execute and check until Weft returns an outcome envelope."""
    compile_, check = pair
    request = json.dumps({'protocol': _protocol(operation), 'operation': operation,
                          'input': {} if input is None else input})
    response = json.loads(compile_(request))
    while 'program' in response:
        program = response['program']
        results = execute(program)
        if 'outcome' in results:
            return results
        response = json.loads(check(json.dumps(program), json.dumps(results)))
    return response


def _protocol(operation: str) -> str:
    return PROTOCOL if operation == 'installation.inspect' else PROTOCOL_GRAPH


def run_operation(connection, operation: str, input: dict | None = None, *, pair=None) -> dict:
    """Run one operation on ``connection``'s open transaction.

    ``connection`` is a psycopg 3 connection inside a transaction the caller
    owns. Returns the outcome envelope as a dict. ``pair`` substitutes the
    ``(compile, check)`` functions for tests.
    """
    pair = _weft_pair(operation) if pair is None else pair
    if pair is None:
        return _error('execution_obligation', f'Weft binding with {_protocol(operation)} {operation} required')
    return _drive(operation, input, pair, lambda program: _execute(connection, program))


# SQLSTATEs the host classifies (cancellation, whole-transaction retry) rather than
# a Weft program recording them as a native statement error.
_HOST_CLASSIFIED = frozenset({'57014', '40001', '40P01'})


def run_operation_in_transaction(host, transaction, operation: str, input: dict | None = None, *, pair=None):
    """Run one operation under ``host``'s custody of the adopted ``transaction``.

    ``host`` is a ``PsycopgHost`` (for graph.py, ``assembly._host``) and
    ``transaction`` the ``TransactionHandle`` its methods receive. Every program
    Weft's compile or check returns runs as one host operation: an exclusive
    connection lease, an issued-handle check, admission observed before and after
    (same backend, transaction and isolation), the host's statement timeout and
    operation deadline, and a containing savepoint. Never begins or settles the
    caller's transaction.

    Returns the host's ``Ok(envelope)`` with the Weft outcome envelope, or its
    ``Error(ExecutionFailure)`` when custody refuses or contains a failure
    (``invalid_transaction``, ``cancelled``, ``retry``, ``transaction_unusable``,
    ``execution_obligation``). Cancellation and deadlock/serialization failures
    are reported through that failure, not as a native statement error.

    The fixed registered-function guard (``_FunctionCursor``) does not apply:
    it admits only one registered function call per statement, which is not the
    shape of Weft's statements.
    """
    from .execution import Error, Ok
    pair = _weft_pair(operation) if pair is None else pair
    if pair is None:
        return Ok(_error('execution_obligation', f'Weft binding with {_protocol(operation)} {operation} required'))
    def execute(program):
        def run(work, observed):
            return _execute_program(program, work.execute_server_bound, lambda command: work.execute(command, prepare=False),
                                    _HOST_CLASSIFIED)
        outcome = host._run_operation(transaction, run)
        if isinstance(outcome, Error):
            raise _CustodyFailure(outcome)
        return outcome.value
    try:
        return Ok(_drive(operation, input, pair, execute))
    except _CustodyFailure as failure:
        return failure.outcome


class _CustodyFailure(Exception):
    def __init__(self, outcome):
        super().__init__('host custody refused or contained the operation')
        self.outcome = outcome
