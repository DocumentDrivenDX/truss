# SPDX-License-Identifier: MIT OR Apache-2.0
from dataclasses import dataclass
import threading
from typing import Callable, Iterable

from psycopg import pq

from truss._bulk_load_catalog import BulkLoadRefused, LoaderBinding
from truss._bulk_load_driver import (preflight_installed_store, require_idle_connection,
                                     verify_multiplicity)
from truss._bulk_load_process import reserve_loader_sequences
from truss._bulk_load_transport import CopyReceipt, stream_segment

DEFAULT_MAX_QUEUE_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_WORKERS = 4


@dataclass(frozen=True, slots=True)
class ParallelLoadReport:

    xid: str
    receipts: dict[str, CopyReceipt]
    generation: int
    peak_workers: int
    peak_queued_bytes: int
    units: int


class _UnitQueue:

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
            self._pending -= nbytes if nbytes else 1
            self._condition.notify_all()
            return table, payloads


class _RunState:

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
    require_idle_connection(connection)
    workers = list(worker_connections)
    concurrency = _validate_bounds(max_workers, max_queue_bytes, workers)
    for worker in workers:
        if worker is connection:
            raise BulkLoadRefused('BULK_PARALLEL_BOUNDS',
                                  'the controlling session cannot double as a worker connection')
    for worker in workers[:concurrency]:
        require_idle_connection(worker)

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
                        break
                queue.close()
            except BaseException as startup_or_producer_error:  # noqa: BLE001 -- first failure travels
                state.fail(startup_or_producer_error)
                queue.fail()
            if state.error is not None:
                for worker in workers[:len(threads)]:
                    try:
                        worker.cancel()
                    except Exception:  # noqa: BLE001 -- cancellation is best-effort evidence
                        pass
            for thread in threads:
                thread.join()
            if state.error is not None:
                raise state.error
            closing = getattr(segments, 'report', None)
            total_rows = sum(receipt.rows for receipt in state.receipts.values())
            if closing is not None and total_rows != closing.rows:
                raise BulkLoadRefused(
                    'BULK_RECEIPT_MISMATCH',
                    f'the loader report summarizes {closing.rows} rows; the transport delivered {total_rows}')
            if closing is not None:
                reserve_loader_sequences(connection, closing)
            verify_multiplicity(connection)
            connection.execute('SELECT truss.runtime_graph_bulk_end(%s)', (generation,), prepare=False)
        published = True
    except BaseException as load_error:  # noqa: BLE001 -- abort, then propagate the first cause
        error = state.error if state.error is not None else load_error
    finally:
        if not published:
            _settle_failed_publication(connection)
            with connection.transaction():
                connection.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,),
                                   prepare=False)
    if error is not None:
        raise error
    return ParallelLoadReport(xid=str(reserved), receipts=dict(state.receipts), generation=int(generation),
                              peak_workers=state.peak_active, peak_queued_bytes=queue.peak_bytes,
                              units=state.units)
