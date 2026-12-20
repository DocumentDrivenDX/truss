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
PROTOCOL_V3 = 'truss-host/0.3'
# Operations that require the truss-host/0.3 protocol: the copy-store writers, and
# records.read, whose Weft program admits 0.3 only (it refuses 0.2 as unsupported).
_V3_OPERATIONS = frozenset({'graph.replace', 'graph.apply_batch', 'graph.changes',
                            'graph.reset_positions', 'records.read'})
#: The record-reading operation whose direct surface passes the bulk-load reader
#: gate (CONTRACT-016 post-F3v follow-on) before any program statement runs.
RECORDS_OPERATION = 'records.read'
_KNOWN_OBLIGATIONS = frozenset({
    'text_results', 'operation_savepoint', 'transaction_setup', 'checked_savepoint', 'stream_rows',
})
_TEXT_OID = 25
_READY = None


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
    row = getattr(weft, 'check_truss_' + operation.replace('.', '_') + '_row_json', None)
    if callable(row):
        return compile_, check, row
    return compile_, check


def _pair_parts(pair):
    return pair[0], pair[1], pair[2] if len(pair) > 2 else None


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


def _ready():
    global _READY
    if _READY is None:
        from psycopg.pq import TransactionStatus
        _READY = (TransactionStatus.INTRANS, TransactionStatus.INERROR)
    return _READY


def _parameters(item):
    params = [p.get('value') for p in item.get('params', ())]
    if not all(type(value) is str for value in params):
        return None
    return params


def _driver_failure(connection, error):
    from psycopg.pq import TransactionStatus
    if connection is not None and connection.info.transaction_status == TransactionStatus.UNKNOWN:
        return {'class': 'transport_lost'}
    state = getattr(error, 'sqlstate', None)
    if state == '57014':
        return {'class': 'cancelled'}
    if state:
        return {'class': 'native', 'sqlstate': state}
    return {'class': 'execution_obligation', 'message': 'Driver could not execute the statement'}


def _host_outcome(connection, error):
    """Map a setup or cleanup failure the host reports itself (CONTRACT-015)."""
    failure = _driver_failure(connection, error)
    if failure['class'] == 'native':
        if failure['sqlstate'] == 'P1403':
            return {'outcome': 'refused', 'code': 'authorization_denied', 'detail': {}}
        return {'outcome': 'error', 'message': 'Native database error', **failure}
    message = failure.pop('message', 'Statement did not complete')
    return {'outcome': 'error', 'message': message, **failure}


def _rollback(control, connection, name):
    """Roll back and release. False when both steps are not confirmed."""
    if connection is not None and connection.info.transaction_status not in _ready():
        return False
    try:
        control(f'ROLLBACK TO SAVEPOINT {name}')
        control(f'RELEASE SAVEPOINT {name}')
    except Exception:
        return False
    if connection is None:
        return True
    from psycopg.pq import TransactionStatus
    return connection.info.transaction_status == TransactionStatus.INTRANS


def _finish(control, connection, name, result, release):
    """End the savepoint. The first cause stays; cleanup failure adds transaction_unusable."""
    if release:
        try:
            control(f'RELEASE SAVEPOINT {name}')
            from psycopg.pq import TransactionStatus
            if connection is None or connection.info.transaction_status == TransactionStatus.INTRANS:
                return result
        except BaseException as error:
            import psycopg
            if isinstance(error, psycopg.Error):
                result = _host_outcome(connection, error)
            else:
                if not _rollback(control, connection, name):
                    error.transaction_unusable = True
                raise
    if not _rollback(control, connection, name):
        result = dict(result)
        result['transaction_unusable'] = True
    return result


def _pull(connection):
    """Read one libpq result, waiting until the socket has it. Does not block inside the lock."""
    from psycopg.generators import fetch
    return connection.wait(fetch(connection.pgconn))


def _abandon(connection):
    """Cancel a query that is still running and read until the driver reports it is done."""
    try:
        cancel = connection.pgconn.get_cancel()
        try:
            cancel.cancel()
        finally:
            cancel.free()
    except Exception:
        pass
    try:
        while _pull(connection) is not None:
            pass
    except Exception:
        return False
    return connection.info.transaction_status in _ready() and not connection.pgconn.is_busy()


def _stream(connection, item, consume, box):
    """Read one row at a time. ``consume`` sees only the current row.

    Single-row mode is set before the query is flushed. The lock is not held
    across ``consume``. The query is finished when this returns, or when it
    raises and ``box['confirmed']`` is true. A false flag means cleanup SQL
    must not run.
    """
    from psycopg import errors, pq
    from psycopg.generators import send
    query, parameters, expected = item['sql'], _parameters(item), item.get('columns')
    if '\0' in query or any('\0' in value for value in parameters):
        raise ValueError('NUL is not a valid statement or parameter character')
    encoded = [value.encode('utf-8') for value in parameters]
    pgconn, active, seen = connection.pgconn, False, False
    box['confirmed'] = True
    try:
        with connection.lock:
            pgconn.send_query_params(query.encode('utf-8'), encoded, result_format=pq.Format.TEXT)
            active = True
            pgconn.set_single_row_mode()
        connection.wait(send(pgconn))
        while True:
            result = _pull(connection)
            if result is None:
                active = False
                if not seen and expected not in (0, None):
                    return {'obligation': 'Result columns differ from the program'}
                return None
            status = result.status
            if status == pq.ExecStatus.FATAL_ERROR:
                failure = errors.error_from_result(result)
                while _pull(connection) is not None:
                    pass
                active = False
                return _driver_failure(connection, failure)
            if status == pq.ExecStatus.TUPLES_OK:
                oids = [result.ftype(column) for column in range(result.nfields)]
                while _pull(connection) is not None:
                    pass
                active = False
                if not seen and (len(oids) != expected or any(oid != _TEXT_OID for oid in oids)):
                    return {'obligation': 'Result columns differ from the program'}
                return None
            if status != pq.ExecStatus.SINGLE_TUPLE or result.ntuples != 1:
                return {'obligation': 'Result columns differ from the program'}
            oids = [result.ftype(column) for column in range(result.nfields)]
            row = [None if (cell := result.get_value(0, column)) is None else cell.decode('utf-8')
                   for column in range(result.nfields)]
            if not seen:
                seen = True
                if len(oids) != expected or any(oid != _TEXT_OID for oid in oids):
                    return {'obligation': 'Result columns differ from the program'}
            consume(row)
    finally:
        if active:
            box['confirmed'] = _abandon(connection)


class _RowStop(Exception):
    def __init__(self, outcome):
        super().__init__('row check stopped the stream')
        self.outcome = outcome


class _CallerStop(Exception):
    """The caller's own function failed. The cause is that exception object."""
    def __init__(self, error):
        super().__init__('caller stopped the operation')
        self.error = error


def _deliver(on_item):
    def deliver(item):
        try:
            on_item(item)
        except Exception as error:
            raise _CallerStop(error) from None
    return deliver


def _setup(program, statement, control, propagate, connection):
    """Run ``setup`` in its own savepoint and release it before the round. The row is ignored."""
    import psycopg
    setup = program['setup']
    control('SAVEPOINT truss_setup')
    try:
        oids, _rows = statement(setup['sql'], _parameters(setup))
        if len(oids) != setup.get('columns') or any(oid != _TEXT_OID for oid in oids):
            raise _Obligation
    except psycopg.errors.DatabaseError as error:
        if getattr(error, 'sqlstate', None) in propagate:
            if not _rollback(control, connection, 'truss_setup'):
                error.transaction_unusable = True
            raise
        return _finish(control, connection, 'truss_setup', _host_outcome(connection, error), False)
    except _Obligation:
        return _finish(control, connection, 'truss_setup', _error('execution_obligation', 'Result columns differ from the program'), False)
    except BaseException as error:
        if not _rollback(control, connection, 'truss_setup'):
            error.transaction_unusable = True
        raise
    return _finish(control, connection, 'truss_setup', None, True)


def _checked(program, statement, control, propagate, check, row_check, on_item, connection):
    """Run the statements and the check while ``truss_operation`` is still open."""
    obligations, statements = program['obligations'], program['statements']
    streaming = 'stream_rows' in obligations
    control('SAVEPOINT truss_operation')
    box = {'confirmed': True}
    try:
        if streaming:
            outcome, release = _stream_round(program, statements, connection, row_check, on_item, check, propagate, box)
        else:
            outcome, release = _buffered_round(statements, statement, propagate, check, program)
    except _CallerStop as stop:
        if not box['confirmed'] or not _rollback(control, connection, 'truss_operation'):
            stop.error.transaction_unusable = True
        raise
    except _Obligation:
        if not box['confirmed']:
            result = _error('execution_obligation', 'Result columns differ from the program')
            result['transaction_unusable'] = True
            return result
        return _finish(control, connection, 'truss_operation', _error('execution_obligation', 'Result columns differ from the program'), False)
    except BaseException as error:
        if not box['confirmed'] or not _rollback(control, connection, 'truss_operation'):
            error.transaction_unusable = True
        raise
    if not box['confirmed']:
        outcome = dict(outcome)
        outcome['transaction_unusable'] = True
        return outcome
    return _finish(control, connection, 'truss_operation', outcome, release)


def _buffered_round(statements, statement, propagate, check, program):
    import psycopg
    results = []
    for item in statements:
        try:
            oids, rows = statement(item['sql'], _parameters(item))
        except psycopg.errors.DatabaseError as error:
            if getattr(error, 'sqlstate', None) in propagate:
                raise
            results.append(_statement_error(error))
            break
        if len(oids) != item.get('columns') or any(oid != _TEXT_OID for oid in oids):
            raise _Obligation
        results.append({'rows': rows})
    checked = json.loads(check(json.dumps(program), json.dumps({'statements': results})))
    return checked, checked.get('outcome') == 'ok' or 'program' in checked


def _stream_round(program, statements, connection, row_check, on_item, check, propagate, box):
    import psycopg
    results = []
    for item in statements:
        held = [None]

        def consume(row, held=held):
            checked = json.loads(row_check(json.dumps(program), json.dumps(held[0]), json.dumps(row)))
            if 'outcome' in checked:
                raise _RowStop(checked)
            held[0] = checked['state']
            for delivered in checked['items']:
                on_item(delivered)

        try:
            failure = _stream(connection, item, consume, box)
        except _RowStop as stop:
            return stop.outcome, False
        if isinstance(failure, dict) and 'obligation' in failure:
            raise _Obligation
        if isinstance(failure, dict):
            state = '57014' if failure.get('class') == 'cancelled' else failure.get('sqlstate')
            if state in propagate:
                error = psycopg.errors.lookup(state)('statement failed')
                if not box['confirmed']:
                    error.transaction_unusable = True
                raise error
            results.append({'error': failure})
            break
        if not box['confirmed']:
            return _error('execution_obligation', 'Statement did not complete'), False
        results.append({'stream': held[0]})
    checked = json.loads(check(json.dumps(program), json.dumps({'statements': results})))
    return checked, checked.get('outcome') == 'ok' or 'program' in checked


def _legacy(statements, statement, control, propagate):
    """The ``truss-host/0.2`` loop: savepoint, record errors, roll back, release. Check stays outside."""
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


def _execute_program(program: dict, statement, control, propagate=(), *, check=None, row_check=None, on_item=None, connection=None) -> dict:
    """Run the program in one savepoint; return results or a terminal error.

    ``statement(sql, params)`` returns (column type oids, rows) or raises a psycopg
    error; ``control(sql)`` runs savepoint commands. A server error whose SQLSTATE
    is in ``propagate`` and every connection failure are raised, not recorded, so a
    host that owns containment and retry classification sees them.
    """
    obligations = program.get('obligations')
    if type(obligations) is not list or not set(obligations) <= _KNOWN_OBLIGATIONS:
        return _error('execution_obligation', 'Unknown program obligation')
    statements = program.get('statements')
    if type(statements) is not list:
        return _error('execution_obligation', 'Program statements required')
    for item in statements:
        if _parameters(item) is None:
            return _error('execution_obligation', 'Text parameter values required')
    if 'transaction_setup' in obligations and (type(program.get('setup')) is not dict or _parameters(program['setup']) is None):
        return _error('execution_obligation', 'Program setup required')
    if 'stream_rows' in obligations:
        if row_check is None:
            return _error('execution_obligation', 'Streaming requires a row check')
        if on_item is None or connection is None:
            return _error('execution_obligation', 'Streaming requires a provisional item callback')
        encoding = (getattr(getattr(connection, 'info', None), 'encoding', None) or '')
        if encoding.lower().replace('-', '') != 'utf8':
            return _error('execution_obligation', 'Streaming requires UTF-8')
        on_item = _deliver(on_item)
    if 'transaction_setup' in obligations:
        failed = _setup(program, statement, control, propagate, connection)
        if failed is not None:
            return failed
    if 'checked_savepoint' in obligations or 'stream_rows' in obligations:
        return _checked(program, statement, control, propagate, check, row_check, on_item, connection)
    return _legacy(statements, statement, control, propagate)


def _execute(connection, program: dict, *, check=None, row_check=None, on_item=None) -> dict:
    import psycopg
    def control(command):
        connection.execute(command, prepare=False)
    try:
        return _execute_program(program, lambda query, params: execute_bound(connection, query, params), control,
                                check=check, row_check=row_check, on_item=on_item, connection=connection)
    except psycopg.OperationalError:
        return _error('transport_lost', 'Connection lost during the operation')


def _reported_protocol(compile_):
    """What this binding says it speaks. A stand-in with no mark is not an older Weft."""
    reported = getattr(compile_, 'truss_host_protocol', None)
    if type(reported) is str:
        return reported
    module = getattr(compile_, '__module__', None)
    if module == 'weft' or (type(module) is str and module.startswith('weft.')):
        import weft
        return getattr(weft, 'TRUSS_HOST_PROTOCOL', PROTOCOL_GRAPH)
    return None


def _drive(operation: str, input, pair, execute):
    """compile, then execute and check until Weft returns an outcome envelope."""
    compile_, check = pair[0], pair[1]
    needed = _protocol(operation, input)
    reported = _reported_protocol(compile_)
    if needed == PROTOCOL_V3 and reported is not None and reported != PROTOCOL_V3:
        return {'outcome': 'refused', 'code': 'unsupported_protocol',
                'detail': {'message': 'Unsupported truss-host protocol'}}
    request = json.dumps({'protocol': needed, 'operation': operation, 'input': {} if input is None else input})
    response = json.loads(compile_(request))
    while 'program' in response:
        program = response['program']
        results = execute(program)
        if 'outcome' in results:
            return results
        # A checked savepoint already called check. A continuation is the next program.
        if 'program' in results:
            response = results
            continue
        response = json.loads(check(json.dumps(program), json.dumps(results)))
    return response


def _protocol(operation: str, input=None) -> str:
    if operation in _V3_OPERATIONS or (operation == 'graph.closure.inspect' and type(input) is dict and 'fixed_body' in input):
        return PROTOCOL_V3
    return PROTOCOL if operation == 'installation.inspect' else PROTOCOL_GRAPH


def run_operation(connection, operation: str, input: dict | None = None, *, pair=None, on_item=None) -> dict:
    """Run one operation on ``connection``'s open transaction.

    ``connection`` is a psycopg 3 connection inside a transaction the caller
    owns. Returns the outcome envelope as a dict. ``pair`` substitutes the
    ``(compile, check)`` functions for tests. ``on_item`` receives each
    provisional streamed item; the items stay provisional until the outcome is
    ``ok``.

    The ``records.read`` operation additionally passes the bulk-load reader gate
    (``truss._bulk_read_gate``, CONTRACT-016): an idle connection has its read
    transaction opened under the session worker barrier after authorization and
    before any row is read, while any caller-opened transaction refuses with
    ``BULK_READ_BARRIER_REQUIRED`` after authorization when the transaction can
    run SQL. No database-visible state can prove barrier ordering against a
    pinned snapshot. A durable loading generation refuses with
    ``BULK_READ_BUSY`` (55P03) without disclosing the
    active generation. No keyword of this signature exempts any caller: the only
    sanctioned in-transaction reader uses the private
    :func:`_audit_records_read` entry point.
    """
    pair = _weft_pair(operation) if pair is None else pair
    if pair is None:
        return _error('execution_obligation', f'Weft binding with {_protocol(operation, input)} {operation} required')
    compile_, check, row_check = _pair_parts(pair)

    def drive():
        try:
            return _drive(operation, input, (compile_, check),
                          lambda program: _execute(connection, program, check=check, row_check=row_check, on_item=on_item))
        except _CallerStop as stop:
            raise stop.error

    if operation == RECORDS_OPERATION:
        # CONTRACT-016 post-F3v follow-on: this module stays thin -- the gate
        # module owns barrier ordering, admission and the sanitized refusal.
        from truss._bulk_read_gate import guard_records_read
        return guard_records_read(connection, run=drive)
    return drive()


def _audit_records_read(connection, operation_input, *, pair=None, on_item=None) -> dict:
    """Private: run one ``records.read`` page inside the bulk-load audit's snapshot.

    Only :mod:`truss._bulk_load_audit` calls this, from the single REPEATABLE
    READ READ ONLY transaction the audit opens under its session-scope barrier
    hold. The gate helper re-applies the catalog-head authorization and the
    reader admission inside that snapshot (:func:`truss._bulk_read_gate.admit_open_snapshot`),
    so neither step can be skipped, and it refuses any connection not sitting
    inside such a transaction. No keyword of the public surfaces reaches this
    function: passing ``_audit_channel`` to either raises ``TypeError``, and
    every public caller-opened transaction refuses ``BULK_READ_BARRIER_REQUIRED``
    (CONTRACT-016).
    """
    pair = _weft_pair(RECORDS_OPERATION) if pair is None else pair
    if pair is None:
        return _error('execution_obligation',
                      f'Weft binding with {PROTOCOL_V3} {RECORDS_OPERATION} required')
    compile_, check, row_check = _pair_parts(pair)

    def drive():
        try:
            return _drive(RECORDS_OPERATION, operation_input, (compile_, check),
                          lambda program: _execute(connection, program, check=check, row_check=row_check, on_item=on_item))
        except _CallerStop as stop:
            raise stop.error

    from truss._bulk_read_gate import admit_open_snapshot
    # Preconditions are enforced here rather than assumed by a flag: the
    # connection must sit inside the audit's repeatable-read read-only snapshot,
    # and authorization plus admission run inside it before the program does.
    admit_open_snapshot(connection)
    return drive()


# SQLSTATEs the host classifies (cancellation, whole-transaction retry) rather than
# a Weft program recording them as a native statement error.
_HOST_CLASSIFIED = frozenset({'57014', '40001', '40P01'})


def run_operation_in_transaction(host, transaction, operation: str, input: dict | None = None, *, pair=None, on_item=None):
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
    shape of Weft's statements. ``on_item`` receives each provisional streamed item.

    The ``records.read`` operation passes the bulk-load reader gate
    (``truss._bulk_read_gate``, CONTRACT-016): the gate runs on the host's
    borrowed connection before custody is entered -- it settles neither the
    caller's transaction nor any lock -- and adoption requires a caller-opened
    transaction, so this surface always refuses ``records.read`` with
    ``BULK_READ_BARRIER_REQUIRED`` after the caller's catalog-head privilege read
    when the transaction can run SQL. The bulk-load audit reaches the gated
    program through its own transaction. The program itself never runs underneath
    custody for this operation.
    """
    from .execution import Error, Ok
    pair = _weft_pair(operation) if pair is None else pair
    if pair is None:
        return Ok(_error('execution_obligation', f'Weft binding with {_protocol(operation, input)} {operation} required'))
    compile_, check, row_check = _pair_parts(pair)
    def execute(program):
        caller, kept = [], []
        def run(work, observed):
            # Old callers replace _execute_program and accept only the four positional arguments.
            obligations = program.get('obligations') if type(program) is dict else None
            inside = type(obligations) is list and bool({'checked_savepoint', 'stream_rows'} & set(obligations))
            extra = {'check': check, 'row_check': row_check, 'on_item': on_item, 'connection': work.connection} if inside else {}
            try:
                result = _execute_program(program, work.execute_server_bound, lambda command: work.execute(command, prepare=False),
                                          _HOST_CLASSIFIED, **extra)
            except _CallerStop as stop:
                # Keep it out of the host's classifier. The same object is raised after custody returns.
                caller.append(stop.error)
                return None
            if isinstance(result, dict) and result.get('transaction_unusable'):
                kept.append(result)
            return result
        outcome = host._run_operation(transaction, run)
        if caller:
            if isinstance(outcome, Error) and outcome.error.code == 'transaction_unusable':
                caller[0].transaction_unusable = True
            raise caller[0]
        if kept:
            return kept[-1]
        if isinstance(outcome, Error):
            raise _CustodyFailure(outcome)
        return outcome.value

    def dispatch():
        try:
            return Ok(_drive(operation, input, (compile_, check), execute))
        except _CustodyFailure as failure:
            return failure.outcome

    if operation == RECORDS_OPERATION:
        # CONTRACT-016 post-F3v follow-on (review fix): the custody surface is
        # the same direct adapter path as run_operation and passes the same
        # gate; this module stays thin -- the gate module owns barrier ordering,
        # authorization, admission and the sanitized refusal.
        from truss._bulk_read_gate import guard_records_read
        return guard_records_read(host.connection, run=dispatch)
    return dispatch()


class _CustodyFailure(Exception):
    def __init__(self, outcome):
        super().__init__('host custody refused or contained the operation')
        self.outcome = outcome
