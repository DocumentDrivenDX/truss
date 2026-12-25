# SPDX-License-Identifier: MIT OR Apache-2.0
from __future__ import annotations

from psycopg.pq import TransactionStatus

from truss._bulk_load_catalog import BulkLoadRefused

WORKER_BARRIER = (1953658227, 1735549298)

READER_GATE_PROBE = """
SELECT to_regprocedure('truss.runtime_bulk_reader_admit()') IS NOT NULL,
       to_regclass('truss.graph_bulk_load') IS NOT NULL"""

_BUSY_DETAIL = ('a durable loading generation holds the store; '
                'records.read refuses until the generation settles')


def _gate_missing() -> BulkLoadRefused:
    return BulkLoadRefused(
        'BULK_READ_GATE_MISSING',
        'the gated records.read surface requires both truss.runtime_bulk_reader_admit() '
        'and truss.graph_bulk_load on a store with fast-load support')


def _busy() -> BulkLoadRefused:
    refused = BulkLoadRefused('BULK_READ_BUSY', _BUSY_DETAIL)
    refused.sqlstate = '55P03'
    return refused


def _barrier_required() -> BulkLoadRefused:
    return BulkLoadRefused(
        'BULK_READ_BARRIER_REQUIRED',
        'records.read does not run inside a caller-owned transaction; settle the '
        'open transaction and call the gated surface from an idle connection, whose '
        'gate takes the shared worker barrier itself before opening the read '
        'transaction')


def _admit(reader) -> None:
    try:
        reader.execute('SELECT truss.runtime_bulk_reader_admit()').fetchone()
    except Exception as exc:
        state = getattr(exc, 'sqlstate', None)
        if state == '55P03':
            raise _busy() from None
        if state in ('42883', '42P01'):
            raise _gate_missing() from exc
        raise


def admit_open_snapshot(connection) -> None:
    if connection.info.transaction_status == TransactionStatus.IDLE:
        raise ValueError('records.read admits only inside an open snapshot')
    isolation, read_only = connection.execute(
        "SELECT coalesce(current_setting('transaction_isolation'), ''), "
        "coalesce(current_setting('transaction_read_only'), '')").fetchone()
    if isolation != 'repeatable read' or read_only != 'on':
        raise ValueError('the records.read audit snapshot must be repeatable read and read only')
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
            _admit(cursor)


def guard_records_read(connection, *, run):
    status = connection.info.transaction_status
    if status == TransactionStatus.INERROR:
        raise _barrier_required()
    if status != TransactionStatus.IDLE:
        with connection.transaction():
            with connection.cursor() as cursor:
                cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
            raise _barrier_required()
    autocommit = connection.autocommit
    try:
        if not autocommit:
            connection.autocommit = True
        gate, state_table = connection.execute(READER_GATE_PROBE).fetchone()
        if gate != state_table:
            raise _gate_missing()
        if gate:
            acquired = False
            try:
                connection.execute(
                    'SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)', WORKER_BARRIER)
                acquired = True
                with connection.transaction():
                    connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                                       prepare=False)
                    with connection.cursor() as cursor:
                        cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
                        _admit(cursor)
                    return run()
            finally:
                if not acquired:
                    connection.close()
                elif not connection.closed:
                    try:
                        connection.execute(
                            'SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)', WORKER_BARRIER)
                    except BaseException:
                        connection.close()
                        raise
    finally:
        if not autocommit and not connection.closed:
            connection.autocommit = False
    return run()
