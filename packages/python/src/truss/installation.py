# SPDX-License-Identifier: MIT OR Apache-2.0
"""Public installation footprint observation, without readiness authority.

The statement and its decoding belong to Weft (ADR-010, CONTRACT-015
``installation.inspect``). This host module only runs Weft's statement inside
an operation savepoint on the caller's transaction and returns Weft's outcome.
Only PostgreSQL system catalogs are read. No Truss relation body, report,
revision, lifecycle control or installer is invoked. A present namespace is not
proof of an installed runtime. The observation belongs to the caller's current
snapshot and is not a stable installation marker.
"""
from dataclasses import dataclass
import json
from typing import Literal
from .host import HostConnection
from .execution import Ok, Error, Outcome, ExecutionFailure, TransactionHandle
from .psycopg_host import PsycopgHost

_OPERATION = 'installation.inspect'
_PROTOCOL = 'truss-host/0.1'
_KNOWN_OBLIGATIONS = frozenset({'text_results', 'operation_savepoint'})
_TEXT_OID = 25


@dataclass(frozen=True,slots=True)
class InstallationRelationObservation:
    name: str
    # None means the catalog contained no relation of this exact name.
    kind: str | None

@dataclass(frozen=True,slots=True)
class InstallationObservation:
    namespace_present: bool
    relations: tuple[InstallationRelationObservation,...]
    readiness: Literal['unverified'] = 'unverified'
    scope: Literal['current_snapshot_catalog_footprint'] = 'current_snapshot_catalog_footprint'


def _failure(message: str) -> Error:
    return Error(ExecutionFailure('execution_obligation', message))


def _weft():
    """The Weft binding providing the truss-host operation pair, or None."""
    try:
        import weft
    except ImportError:
        return None
    if not all(callable(getattr(weft, name, None)) for name in (
            'compile_truss_installation_inspect_json', 'check_truss_installation_inspect_json')):
        return None
    return weft


def _compile(weft) -> dict:
    request = json.dumps({'protocol': _PROTOCOL, 'operation': _OPERATION, 'input': {}})
    return json.loads(weft.compile_truss_installation_inspect_json(request))


def _statement(program: dict) -> tuple[str, list[str], int] | None:
    """The program's single statement, after the host's obligation check."""
    if not set(program.get('obligations', ())) <= _KNOWN_OBLIGATIONS:
        return None
    statements = program.get('statements')
    if type(statements) is not list or len(statements) != 1:
        return None
    statement = statements[0]
    return statement['sql'], [p['value'] for p in statement['params']], statement['columns']


def _outcome(weft, program: dict, rows: list) -> Outcome[InstallationObservation]:
    results = json.dumps({'statements': [{'rows': rows}]})
    outcome = json.loads(weft.check_truss_installation_inspect_json(json.dumps(program), results))
    if outcome.get('outcome') != 'ok':
        return _failure(outcome.get('message') or outcome.get('code') or 'Installation observation refused')
    value = outcome['value']
    return Ok(InstallationObservation(
        namespace_present=value['namespace_present'],
        relations=tuple(InstallationRelationObservation(r['name'], r['kind']) for r in value['relations'])))


def _text_rows(rows: object, columns: int) -> list | None:
    """Host-side shape guard: Weft's check owns validation of the values."""
    if type(rows) is not list:
        return None
    out = []
    for row in rows:
        if type(row) not in (list, tuple) or len(row) != columns:
            return None
        out.append([cell if cell is None or type(cell) is str else _NOT_TEXT for cell in row])
    return out


# Any non-text cell is passed on as a non-string so Weft's check rejects it.
_NOT_TEXT = 0


def inspect_installation(connection: HostConnection) -> Outcome[InstallationObservation]:
    """Observe the fixed Truss namespace through the public host mediator.

    Never begin, settle, retry or close the host transaction. Exceptions from
    the host mediator propagate; this diagnostic issues no recovery reference
    or transaction-usability guarantee. A malformed completed response yields an Error,
    never an absent-installation claim. No application data is disclosed.
    """
    if type(connection) is not HostConnection:
        return _failure('Public HostConnection required')
    weft = _weft()
    if weft is None:
        return _failure('Weft binding with truss-host/0.1 installation.inspect required')
    compiled = _compile(weft)
    if 'program' not in compiled:
        return _failure(compiled.get('message') or 'Installation observation refused')
    program = compiled['program']
    statement = _statement(program)
    if statement is None:
        return _failure('Unsupported Weft program')
    sql, params, columns = statement
    if params:
        return _failure('Unsupported Weft program')
    # The pg8000 boundary refuses raw savepoint SQL, and this path's contract
    # predates CONTRACT-015: Weft's single read statement runs directly and a
    # native failure propagates for the host to roll back, as before.
    rows = connection.run_non_lifecycle(sql)
    checked = _text_rows(rows, columns)
    if checked is None:
        return _failure('Invalid installation footprint response')
    return _outcome(weft, program, checked)


def inspect_installation_in_transaction(
    host: PsycopgHost, transaction: TransactionHandle,
) -> Outcome[InstallationObservation]:
    """Observe the footprint inside the caller's adopted psycopg transaction.

    Uses the host's guarded operation boundary (its operation savepoint). The
    host retains connection and transaction ownership. This snapshot observation
    never establishes readiness, validates installation definitions, or reads
    Truss application records.
    """
    if type(host) is not PsycopgHost:
        return _failure('Public PsycopgHost required')
    weft = _weft()
    if weft is None:
        return _failure('Weft binding with truss-host/0.1 installation.inspect required')
    compiled = _compile(weft)
    if 'program' not in compiled:
        return _failure(compiled.get('message') or 'Installation observation refused')
    program = compiled['program']
    statement = _statement(program)
    if statement is None:
        return _failure('Unsupported Weft program')
    sql, params, columns = statement

    def observe(cursor, observed):
        cursor.execute(sql, params or None, prepare=False, binary=False)
        if tuple(column.type_code for column in cursor.description) != (_TEXT_OID,) * columns:
            raise ValueError('Installation observation requires text columns')
        rows = cursor.fetchmany(2)
        return _outcome(weft, program, [list(row) for row in rows])

    result = host._run_operation(transaction, observe)
    if isinstance(result, Error):
        return result
    return result.value
