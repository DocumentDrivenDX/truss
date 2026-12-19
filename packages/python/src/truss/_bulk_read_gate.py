# SPDX-License-Identifier: MIT OR Apache-2.0
"""The bulk-load reader gate on the direct ``records.read`` adapter surface.

CONTRACT-016 (post-F3v follow-on): a backend caller may reach Weft's
``records.read`` program through ``host_operations.run_operation(connection,
'records.read', ...)`` without passing the bulk-load audit entry point, and that
surface reads the fast-load write-surface tables directly. The gate moves onto
that surface here: every direct call takes the same shared worker barrier the
audit takes (F3a) and admits through ``truss.runtime_bulk_reader_admit()``
before any program statement runs. A durable ``loading`` generation refuses with
``BULK_READ_BUSY`` (SQLSTATE 55P03) and no generation detail -- unlike the
audit's disclosed busy refusal, a refused direct caller never learns which
generation is active.

Two connection shapes are supported:

- an idle connection (with either autocommit setting): this module owns the
  whole sequence -- probe the installed gate halves, take the session-level
  shared barrier, then open one REPEATABLE READ READ ONLY transaction whose
  first statements pin the snapshot after the barrier hold, re-check the
  catalog-head privilege read, admit, drive the operation, commit and release
  the barrier. A barrier command with an uncertain outcome closes the session,
  matching the audit's cleanup rule. Stores with neither the gate function nor
  the state table keep their pre-gate behavior; an installation with only one
  of the two refuses with ``BULK_READ_GATE_MISSING``.
- a connection already inside a caller-owned transaction: the caller must hold
  the session barrier itself, because it had to take it before opening such a
  transaction -- a REPEATABLE READ snapshot starts at the first statement, so
  there is no window between opening the transaction and taking the barrier in
  which rows could be read ungated. This module verifies the hold on this
  backend, admits inside the caller's own snapshot within a savepoint -- so a
  busy refusal cannot abort the caller's transaction -- and drives the operation
  without touching the transaction boundary. An open transaction that does not
  hold the barrier refuses with ``BULK_READ_BARRIER_REQUIRED`` rather than
  reading write-surface rows.

Refusals raise :class:`~truss._bulk_load_catalog.BulkLoadRefused`; the busy
refusal carries ``sqlstate = '55P03'``. The program itself refuses a continuation
page whose snapshot moved (``snapshot_changed``), so pagination stays a
single-transaction property: drive continuation pages inside one read
transaction -- the nested shape below -- while the idle-connection takeover
completes whatever fits in one page. The gate needs the same privileges as
the audit: the caller reads ``truss.schema_head`` under its own privileges
before the definer gate runs, so permission errors stay ordinary catalog
errors, and ``truss.runtime_bulk_reader_admit()`` stays revoked from PUBLIC.
"""
from __future__ import annotations

from psycopg.pq import TransactionStatus

from truss._bulk_load_catalog import BulkLoadRefused

#: The shared side of the worker barrier used by begin in graph-copy.sql; the
#: same pair the audit entry point locks at session scope (F3a).
WORKER_BARRIER = (1953658227, 1735549298)

READER_GATE_PROBE = """
SELECT to_regprocedure('truss.runtime_bulk_reader_admit()') IS NOT NULL,
       to_regclass('truss.graph_bulk_load') IS NOT NULL"""

_BARRIER_HELD = """
SELECT EXISTS (
    SELECT FROM pg_catalog.pg_locks
    WHERE pid = pg_backend_pid() AND locktype = 'advisory'
      AND classid = %s AND objid = %s AND objsubid = 2 AND granted)"""

_BUSY_DETAIL = ('a durable loading generation holds the store; '
                'records.read refuses until the generation settles')


def _gate_missing() -> BulkLoadRefused:
    return BulkLoadRefused(
        'BULK_READ_GATE_MISSING',
        'the gated records.read surface requires both truss.runtime_bulk_reader_admit() '
        'and truss.graph_bulk_load on a store with fast-load support')


def _busy() -> BulkLoadRefused:
    # Unlike the audit's busy refusal, this detail carries no generation number:
    # a refused direct caller never learns which generation is active, and the
    # server error is not chained either, so the refusal leaks nothing but the
    # named reason.
    refused = BulkLoadRefused('BULK_READ_BUSY', _BUSY_DETAIL)
    refused.sqlstate = '55P03'
    return refused


def _barrier_required() -> BulkLoadRefused:
    return BulkLoadRefused(
        'BULK_READ_BARRIER_REQUIRED',
        'records.read requires the shared worker barrier held at session scope before '
        'its read transaction opens; settle the open transaction and call the gated '
        'surface from an idle connection, or hold the barrier yourself for the '
        'duration of your transaction')


def _admit(reader) -> None:
    """Check durable state in the snapshot opened under the barrier hold."""
    try:
        reader.execute('SELECT truss.runtime_bulk_reader_admit()').fetchone()
    except Exception as exc:
        state = getattr(exc, 'sqlstate', None)
        if state == '55P03':  # lock_not_available
            raise _busy() from None
        if state in ('42883', '42P01'):  # undefined_function, undefined_table
            raise _gate_missing() from exc
        raise


def guard_records_read(connection, *, run):
    """Run one ``records.read`` operation behind the bulk-load reader gate.

    ``run`` is the zero-argument callable that compiles, executes and checks the
    operation on ``connection``; this module decides whether and where it may
    run. Returns the operation's outcome envelope unchanged. Raises
    :class:`~truss._bulk_load_catalog.BulkLoadRefused` for every gate refusal,
    leaving the connection idle (takeover) or inside its original transaction
    (nested) with no barrier hold left behind by this module.
    """
    if connection.info.transaction_status != TransactionStatus.IDLE:
        # Caller-owned open transaction: the barrier had to be taken before it
        # opened, because the snapshot pins at the first statement. Verify the
        # hold on this backend, then admit inside the caller's own snapshot.
        held = connection.execute(_BARRIER_HELD, WORKER_BARRIER).fetchone()[0]
        if not held:
            raise _barrier_required()
        # The savepoint keeps a busy refusal from aborting the caller's
        # transaction: the gate settles neither a transaction nor a barrier hold
        # the host owns.
        with connection.transaction():
            _admit(connection)
        return run()
    autocommit = connection.autocommit
    try:
        if not autocommit:
            connection.autocommit = True
        gate, state_table = connection.execute(READER_GATE_PROBE).fetchone()
        if gate != state_table:
            raise _gate_missing()
        if not gate:
            # Pre-gate store: keep the legacy bare-connection behavior.
            return run()
        acquired = False
        try:
            connection.execute(
                'SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)', WORKER_BARRIER)
            acquired = True
            with connection.transaction():
                # The isolation level and read-only mode are set before any query,
                # as Weft's snapshot gate requires, and the snapshot pins after the
                # barrier hold: no statement of this transaction can observe rows
                # ahead of the gate.
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY',
                                   prepare=False)
                with connection.cursor() as cursor:
                    # Match the catalog's first privilege check before the definer
                    # gate can disclose a loading generation. This read also pins
                    # the snapshot.
                    cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
                    _admit(cursor)
                return run()
        finally:
            if not acquired:
                # A cancellation or transport error can hide a successful acquisition.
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