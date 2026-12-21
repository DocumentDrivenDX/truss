# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss bulk-load slice F4: bounded parallel bulk COPY on caller-owned connections.

The fast-mode companion of slice H1's single-transaction driver. One controlling
session runs the F2 generation controls -- ``runtime_graph_bulk_begin`` fences the
generation, ``runtime_bulk_reserve_publishing`` holds the single publishing xid open
until publication commits -- while worker threads stream the loader's COPY-text
segments over STDIN on caller-provided dedicated connections: one COPY transaction
per unit under ``runtime_bulk_worker_admit``'s generation fence, reusing the
allowlisted COPY FROM STDIN sink of slice T1. The pending-unit queue is bounded in
encoded bytes and the concurrency in worker count; the first failure cancels every
worker statement, joins the workers, aborts the generation and only then propagates.
Connections belong to the host: this module rolls back or cancels its own statements
on them and never closes any of them, nor any pool a host lends them from.

Preflight matches the H1 driver -- installed-store digests, canary keys through the
loader's Rust encoder, the installation marker and the compiled UMF pin -- so the
SQL-parity canary leg stays outside the measured load window. Publication validates
the closing summary against the delivered receipts, reserves both allocation
sequences past the report's high-water marks and lets ``runtime_graph_bulk_end``
restore the exact prior surface, prove item parity server-side and commit the single
publication; no critical-path database scan for UMF, keys, items or audit happens
app-side. Refusals named here are Python-side (:class:`BulkLoadRefused`: bounds,
shared or busy connections, receipt mismatch); refusals raised inside the fenced
controls (a busy writer, a stale generation, a non-empty or orphaned store, ...)
propagate as the psycopg error carrying their token unchanged. Guards stay on: this
module opens no enablement switch and changes no grant.
"""
from dataclasses import dataclass
import threading
from typing import Callable, Iterable

from psycopg import pq

from truss._bulk_load_catalog import BulkLoadRefused, LoaderBinding
from truss._bulk_load_driver import (preflight_installed_store, require_idle_connection,
                                     verify_multiplicity)
from truss._bulk_load_process import reserve_loader_sequences
from truss._bulk_load_transport import CopyReceipt, stream_segment

# A bounded queue default suitable for loader-rendered segments: a few megabytes of
# encoded COPY text pending at most, whatever the segment source produces.
DEFAULT_MAX_QUEUE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_WORKERS = 4


@dataclass(frozen=True, slots=True)
class ParallelLoadReport:
    """What one committed parallel load delivered: the publishing xid, per-table
    receipts, the fenced generation and the observed concurrency and queue bounds."""

    xid: str
    receipts: dict[str, CopyReceipt]
    generation: int
    peak_workers: int
    peak_queued_bytes: int
    units: int


class _UnitQueue:
    """Producer-to-worker handoff bounded in encoded payload bytes.

    ``put`` blocks while the pending bytes reach the bound and wakes on failure or
    close; ``get`` yields ``None`` once the producer closed the queue drained, or the
    moment a failure is recorded so stranded workers leave instead of writing into a
    generation that is about to abort. The byte high-water mark feeds the report's
    bound observation.
    """

    def __init__(self, max_bytes: int):
        self._max_bytes = max_bytes
        self._condition = threading.Condition()
        self._units: list[tuple[str, list[bytes], int]] = []
        self._pending = 0
        self._peak = 0
        self._failed = False
        self._closed = False

    @property
    def peak_bytes(self) -> int:
        with self._condition:
            return self._peak

    def fail(self) -> None:
        with self._condition:
            self._failed = True
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def put(self, unit: tuple[str, list[bytes], int]) -> bool:
        """Enqueue one ``(table, payloads, nbytes)`` unit; False when a failure ended it.

        The bound holds the queue while anything is pending; an empty queue accepts a
        unit even past the bound rather than deadlocking on it, so the reported
        high-water mark may exceed the bound by at most one oversized unit. Every
        queued unit charges at least one byte against the bound, so a source yielding
        empty chunks cannot grow memory without limit.
        """
        _, _, nbytes = unit
        charge = nbytes if nbytes else 1
        with self._condition:
            while (self._units and self._pending + charge > self._max_bytes
                   and not self._failed and not self._closed):
                self._condition.wait()
            if self._failed or self._closed:
                return False
            self._units.append(unit)
            self._pending += charge
            self._peak = max(self._peak, self._pending)
            self._condition.notify_all()
            return True

    def get(self):
        """Next unit, or None when stopped: drained-and-closed or failed.

        A recorded failure strands every waiting worker at once: nothing already
        queued may start a new COPY into a generation that is about to abort, so
        the failure is re-checked after every wake instead of only on entry.
        """
        with self._condition:
            while True:
                if self._failed:
                    return None
                if self._units:
                    break
                if self._closed:
                    return None
                self._condition.wait()
            table, payloads, nbytes = self._units.pop(0)
            # Free exactly the charge `put` booked, including the one-byte minimum.
            self._pending -= nbytes if nbytes else 1
            # Every freed slot wakes a producer waiting on the byte bound.
            self._condition.notify_all()
            return table, payloads


class _RunState:
    """First-failure slot plus the receipt, concurrency and unit accounting the
    report observes. Every mutation is serialized; the first recorded exception wins
    and later ones (including cancellations of workers that were still streaming)
    stay evidence, never replace the cause."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.error: BaseException | None = None
        self.receipts: dict[str, CopyReceipt] = {}
        self.active = 0
        self.peak_active = 0
        self.units = 0

    def fail(self, error: BaseException) -> None:
        with self._lock:
            if self.error is None:
                self.error = error

    def enter(self) -> None:
        with self._lock:
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)

    def leave(self) -> None:
        with self._lock:
            self.active -= 1

    def record(self, receipt: CopyReceipt) -> None:
        with self._lock:
            self.units += 1
            prior = self.receipts.get(receipt.table)
            self.receipts[receipt.table] = CopyReceipt(
                receipt.table,
                receipt.rows + (prior.rows if prior else 0),
                receipt.nbytes + (prior.nbytes if prior else 0))


def _encode(chunks: Iterable[str | bytes]) -> list[bytes]:
    return [chunk.encode('utf-8') if isinstance(chunk, str) else bytes(chunk) for chunk in chunks]


def _worker_thread(connection, queue: _UnitQueue, generation: int, state: _RunState) -> None:
    """One worker: admit into the generation, stream one unit's COPY transaction, repeat.

    A refusal or error inside the unit records the first failure, fails the queue so
    every other worker leaves, and ends this thread; the coordinator owns the
    cancellation, the join and the abort that follow.
    """
    while True:
        unit = queue.get()
        if unit is None:
            return
        table, payloads = unit
        state.enter()
        try:
            with connection.transaction():
                connection.execute('SELECT truss.runtime_bulk_worker_admit(%s)', (generation,),
                                   prepare=False)
                receipt = stream_segment(connection, table, payloads)
            state.record(receipt)
        except BaseException as error:  # noqa: BLE001 -- first failure travels by value
            state.fail(error)
            queue.fail()
        finally:
            state.leave()


def _validate_bounds(max_workers: int, max_queue_bytes: int, workers: list) -> int:
    if max_workers < 1 or max_queue_bytes < 1:
        raise BulkLoadRefused('BULK_PARALLEL_BOUNDS',
                              f'max_workers={max_workers} and max_queue_bytes={max_queue_bytes} '
                              'must both be positive')
    if not workers:
        raise BulkLoadRefused('BULK_PARALLEL_BOUNDS', 'at least one dedicated worker connection is required')
    seen = set()
    for worker in workers:
        if id(worker) in seen:
            raise BulkLoadRefused('BULK_PARALLEL_BOUNDS', 'worker connections must be distinct')
        seen.add(id(worker))
    return min(max_workers, len(workers))


def _settle_failed_publication(connection) -> None:
    """Roll back whatever a failed publication commit left open.

    When COMMIT itself fails psycopg raises out of the transaction block with the
    session still mid-transaction; the bookkeeping popped when the command was
    issued, so an explicit ``rollback()`` is allowed and clears the session -- the
    server keeps an aborted transaction open until told to roll back -- letting the
    abort run in its own committed transaction from this owning session. An idle or
    already-rolled-back session makes this a no-op; a connection in a worse state
    falls through to the abort attempt, which surfaces whatever remains.
    """
    try:
        if connection.info.transaction_status is not pq.TransactionStatus.IDLE:
            connection.rollback()
    except Exception:  # noqa: BLE001 -- best effort; the abort attempt reports the rest
        pass


def load_parallel(connection, worker_connections: Iterable,
                  segments_of: Callable[[str], Iterable[tuple[str, Iterable[str | bytes]]]],
                  *, max_workers: int = DEFAULT_MAX_WORKERS,
                  max_queue_bytes: int = DEFAULT_MAX_QUEUE_BYTES,
                  loader: LoaderBinding | None = None) -> ParallelLoadReport:
    """Run one bounded parallel bulk COPY load against the fenced fast-generation.

    ``connection`` is the controlling session: it takes the writer and ownership
    locks through ``runtime_graph_bulk_begin``, reserves the publishing xid and keeps
    its reservation transaction open across the workers' COPY until
    ``runtime_graph_bulk_end`` publishes. ``worker_connections`` are caller-owned
    dedicated connections (never closed here); at most ``min(max_workers, len(...))``
    of them stream concurrently, one COPY transaction per unit under the generation
    fence. ``segments_of(xid)`` renders the loader's ``(table, chunks)`` segments for
    the reserved publishing xid, exactly as :func:`load_single_transaction` takes
    them; a source carrying a parsed loader report gets both allocation sequences
    reserved past its high-water marks and its row total validated against the
    delivered receipts. Any failure cancels and joins every worker, aborts the
    generation -- restoring the exact prior surface and truncating the written tables
    -- and propagates; the store stays empty and inert either way.
    """
    require_idle_connection(connection)
    workers = list(worker_connections)
    concurrency = _validate_bounds(max_workers, max_queue_bytes, workers)
    for worker in workers:
        if worker is connection:
            raise BulkLoadRefused('BULK_PARALLEL_BOUNDS',
                                  'the controlling session cannot double as a worker connection')
    for worker in workers[:concurrency]:
        require_idle_connection(worker)

    # Preflight outside the fence, like the H1 driver's inside its locked transaction:
    # catalog digests, canary keys, installation marker and the compiled UMF pin, with
    # the loader's Rust encoder standing in for app-side key derivation. It runs in its
    # own committed transaction: on a non-autocommit controller a bare execute would
    # open an implicit transaction that turns every later transaction() block into a
    # savepoint, so `begin` would never commit, workers would never see the loading
    # row, and the session would hold its locks until the caller rolled back.
    with connection.transaction():
        preflight_installed_store(connection, loader)
        guard = connection.execute(
            'SELECT generation FROM truss.runtime_bulk_guard()').fetchone()
    expected_generation = 0 if guard is None else guard[0]
    with connection.transaction():
        generation = connection.execute('SELECT truss.runtime_graph_bulk_begin(%s)',
                                        (expected_generation,), prepare=False).fetchone()[0]

    queue = _UnitQueue(max_queue_bytes)
    state = _RunState()
    threads: list[threading.Thread] = []
    published = False
    error: BaseException | None = None
    try:
        with connection.transaction():
            reserved = connection.execute('SELECT truss.runtime_bulk_reserve_publishing()',
                                          prepare=False).fetchone()[0]
            try:
                for index in range(concurrency):
                    thread = threading.Thread(
                        target=_worker_thread,
                        args=(workers[index], queue, generation, state),
                        name=f'truss-bulk-copy-worker-{index}', daemon=True)
                    thread.start()
                    threads.append(thread)
                segments = segments_of(reserved)
                for table, chunks in segments:
                    payloads = _encode(chunks)
                    if not queue.put((table, payloads, sum(map(len, payloads)))):
                        break  # a worker already failed; stop feeding, join and abort
                queue.close()
            except BaseException as startup_or_producer_error:  # noqa: BLE001 -- first failure travels
                state.fail(startup_or_producer_error)
                queue.fail()
            if state.error is not None:
                # Cancel and join before the abort: a worker still mid-COPY learns its
                # statement was cancelled, rolls its transaction back and leaves.
                for worker in workers[:len(threads)]:
                    try:
                        worker.cancel()
                    except Exception:  # noqa: BLE001 -- cancellation is best-effort evidence
                        pass
            for thread in threads:
                thread.join()
            if state.error is not None:
                raise state.error
            # A segment source carrying a parsed loader report (slice D2's LoaderRun)
            # closes with its summary frame once fully consumed; validate the delivered
            # receipts against it and reserve both sequences past its high-water marks.
            closing = getattr(segments, 'report', None)
            total_rows = sum(receipt.rows for receipt in state.receipts.values())
            if closing is not None and total_rows != closing.rows:
                raise BulkLoadRefused(
                    'BULK_RECEIPT_MISMATCH',
                    f'the loader report summarizes {closing.rows} rows; the transport delivered {total_rows}')
            if closing is not None:
                reserve_loader_sequences(connection, closing)
            # The same catalog multiplicity gate H1 runs before copy_end; the fast
            # mode's surface is still down here, so the count query scans.
            verify_multiplicity(connection)
            connection.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,), prepare=False)
        # Only a COMMIT that landed publishes the generation: psycopg raises out of
        # the block when the commit itself fails, leaving `published` false so the
        # abort below runs. Marking published before the commit would skip the abort
        # and leave the generation loading with the indexes dropped.
        published = True
    except BaseException as load_error:  # noqa: BLE001 -- abort, then propagate the first cause
        error = state.error if state.error is not None else load_error
    finally:
        if not published:
            # The publication transaction above has either rolled back through its
            # failure or died at COMMIT with the session still open; settle it so the
            # abort runs in its own committed transaction. Abort from this session,
            # which owns the generation, after every worker is cancelled and joined.
            _settle_failed_publication(connection)
            with connection.transaction():
                connection.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,),
                                   prepare=False)
    if error is not None:
        raise error
    return ParallelLoadReport(xid=str(reserved), receipts=dict(state.receipts), generation=int(generation),
                              peak_workers=state.peak_active, peak_queued_bytes=queue.peak_bytes,
                              units=state.units)
