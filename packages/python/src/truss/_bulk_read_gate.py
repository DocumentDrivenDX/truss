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
- a connection already inside a caller-owned transaction (the bare-connection
  shape *and* the ``host_operations.run_operation_in_transaction`` custody
  path): the gate refuses every such call with ``BULK_READ_BARRIER_REQUIRED``
  after running the caller's own catalog-head privilege read, inside a savepoint
  so neither the privilege error nor the refusal aborts the caller's
  transaction. No database-visible state can license this shape: a GUC -- set
  by SQL or even by the startup packet -- is forgeable by the session owner,
  and an advisory hold taken inside the transaction may postdate the pinned
  REPEATABLE READ snapshot, so admitting could miss a durable loading
  generation and read write-surface rows on a stale snapshot. The only
  sanctioned in-transaction caller is the bulk-load audit, which takes the
  session barrier itself at session scope before opening its transaction and
  runs catalog-head authorization and reader admission inside that snapshot;
  its page calls proceed through the private in-process ``audit_channel``
  argument, which travels with the Python call and cannot be forged over SQL.

Refusals raise :class:`~truss._bulk_load_catalog.BulkLoadRefused`; the busy
refusal carries ``sqlstate = '55P03'``. The program itself refuses a continuation
page whose snapshot moved (``snapshot_changed``), so multi-page pagination is
reachable only through the bulk-load audit's own transaction: the direct surface
completes whatever fits in one page from an idle connection. The gate needs the
same privileges as the audit: the caller reads ``truss.schema_head`` under its
own privileges before the definer gate runs, so permission errors stay ordinary
catalog errors, and ``truss.runtime_bulk_reader_admit()`` stays revoked from
PUBLIC.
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
        'records.read does not run inside a caller-owned transaction; settle the '
        'open transaction and call the gated surface from an idle connection, whose '
        'gate takes the shared worker barrier itself before opening the read '
        'transaction')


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


def guard_records_read(connection, *, run, audit_channel=False):
    """Run one ``records.read`` operation behind the bulk-load reader gate.

    ``run`` is the zero-argument callable that compiles, executes and checks the
    operation on ``connection``; this module decides whether and where it may
    run. Returns the operation's outcome envelope unchanged. Raises
    :class:`~truss._bulk_load_catalog.BulkLoadRefused` for every gate refusal,
    leaving the connection idle (takeover) or inside its original transaction
    (refused caller shape) with no barrier hold left behind by this module.

    ``audit_channel`` is the private in-process trust argument: only
    :mod:`truss._bulk_load_audit` passes it, from page calls made inside the
    audit's own transaction, whose session barrier was taken at session scope
    before the transaction opened and whose catalog-head authorization and reader
    admission ran inside that snapshot. It travels with the Python call, so no
    SQL statement, GUC or startup-packet option can set it; public shapes never
    see it and are refused on caller-opened transactions regardless of any
    database-visible hold state.
    """
    if connection.info.transaction_status != TransactionStatus.IDLE:
        # Caller-owned open transaction (bare connection or host custody).
        if audit_channel:
            # The bulk-load audit's own transaction: barrier, authorization and
            # admission already happened in-process, in that order, under the
            # session hold that predates this snapshot. Proceed unchanged.
            return run()
        # Every other caller-opened transaction refuses after authorization.
        # Nothing the session can express -- a GUC set by SQL or by the startup
        # packet, an advisory hold visible in pg_locks -- proves the hold
        # predates the pinned REPEATABLE READ snapshot, so admitting here could
        # read write-surface rows on a stale snapshot. The savepoint keeps the
        # catalog privilege error and the refusal from aborting the caller's
        # transaction: the gate settles neither a transaction nor any lock.
        with connection.transaction():
            with connection.cursor() as cursor:
                # Authorization precedes the refusal: the caller's own
                # catalog-head read runs first, so permission errors stay
                # ordinary catalog errors and disclose nothing about the gate.
                cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
            raise _barrier_required()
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