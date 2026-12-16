# SPDX-License-Identifier: MIT OR Apache-2.0
"""Bulk-load slice D2: the process adapter around the ``truss-bulk-loader`` binary.

Spawns the binary (slice T1/H1 framing, ``loader/README.md``), writes the JSON load
request to its stdin, reads the framed stdout -- ``S`` segment frames carrying
``(table, COPY-text chunk)`` pairs the transport streams verbatim, closed by exactly
one ``R`` report frame -- and exposes the parsed report once the stream ends. The
driver iterates ``LoaderRun`` inside its locked transaction; after the COPY and
before ``copy_end`` it reserves both allocation sequences past the report's
high-water marks (:func:`reserve_loader_sequences`) so ordinary writes never redraw a
loaded id. A non-zero exit or a truncated/bad frame is a named :class:`BulkLoadRefused`
that fails the load and rolls the transaction back to the empty graph; the loader's
own refusal reasons pass through unchanged so one stderr line names the exact gate.
"""
from dataclasses import dataclass
from pathlib import Path
import json
import os
import struct
from subprocess import PIPE, Popen

from psycopg import sql

from truss._bulk_load_catalog import BulkLoadRefused

# Where a packaged payload build leaves the binary (setup.py ships the crate under
# truss/_bulk_loader); an explicit argument or this environment variable wins.
PAYLOAD_BINARY = Path(__file__).resolve().parent / '_bulk_loader' / 'target' / 'release' / 'truss-bulk-loader'


def resolve_loader_binary(binary=None) -> str:
    """The binary path: an explicit argument, ``TRUSS_BULK_LOADER_BIN``, then the payload."""
    candidates = [binary, os.environ.get('TRUSS_BULK_LOADER_BIN'), str(PAYLOAD_BINARY)]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise BulkLoadRefused(
        'LOADER_BINARY_MISSING',
        'no truss-bulk-loader binary found; pass one explicitly, set TRUSS_BULK_LOADER_BIN, '
        'or build the packaged loader payload')


@dataclass(frozen=True, slots=True)
class LoaderReport:
    """The final ``R`` frame: rendered row counts plus the two sequence high-water marks."""

    rows: int
    id_high_water: int
    key_storage_high_water: int
    tables: dict

    @classmethod
    def parse(cls, body: bytes) -> 'LoaderReport':
        try:
            report = json.loads(body)
            # The binary's report frame carries the totals and both marks; the per-table
            # counts ride along only when the host library renders them, so they stay optional.
            values = (int(report['rows']), int(report['id_high_water']),
                      int(report['key_storage_high_water']), dict(report.get('tables') or {}))
        except (ValueError, KeyError, TypeError) as error:
            raise BulkLoadRefused('LOADER_REPORT_INVALID', f'report frame is not a complete report: {error}') from error
        return cls(*values)


def _read_exactly(stream, count: int) -> bytes:
    buffer = bytearray()
    while len(buffer) < count:
        block = stream.read(count - len(buffer))
        if not block:
            break
        buffer.extend(block)
    return bytes(buffer)


def _refuse(reason: str, detail: str):
    raise BulkLoadRefused(reason, detail)


def iter_frames(stdout):
    """Yield ``('segment', table, chunk)`` then finally ``('report', LoaderReport)``.

    Each frame is ``[u32 BE body length][body]``; a short read mid-frame, an unknown
    tag or an EOF without the closing report is a named ``LOADER_FRAME_INVALID``.
    """
    while True:
        header = _read_exactly(stdout, 4)
        if not header:
            return  # clean EOF; the caller checks the report arrived
        if len(header) < 4:
            _refuse('LOADER_FRAME_INVALID', f'truncated frame header: {len(header)} trailing bytes')
        (length,) = struct.unpack('>I', header)
        body = _read_exactly(stdout, length)
        if len(body) < length:
            _refuse('LOADER_FRAME_INVALID', f'truncated frame body: declared {length}, {len(body)} present')
        tag, payload = body[0], body[1:]
        if tag == ord('S'):
            if not payload:
                _refuse('LOADER_FRAME_INVALID', 'segment frame without a table-name length')
            name_length = payload[0]
            if len(payload) < 1 + name_length:
                _refuse('LOADER_FRAME_INVALID', 'segment frame shorter than its table name')
            table = payload[1:1 + name_length].decode('utf-8')
            yield 'segment', table, payload[1 + name_length:]
        elif tag == ord('R'):
            if not payload.endswith(b'\n'):
                _refuse('LOADER_FRAME_INVALID', 'report frame is not LF-terminated')
            yield 'report', LoaderReport.parse(payload[:-1])
        else:
            _refuse('LOADER_FRAME_INVALID', f'unknown frame tag {tag:#x}')


def loader_request(umf_root: str, context: dict, sources: dict, xid: str, records: list) -> dict:
    """One batch's request object for the binary's stdin (``loader/README.md``)."""
    return {'umf_root': umf_root, 'context': context, 'sources': sources,
            'batches': [{'xid': xid, 'records': records}]}


class LoaderRun:
    """One spawn of the binary: an iterable of ``(table, chunks)`` segments whose
    ``report`` holds the parsed ``R`` frame once the stream has been consumed.

    Iterating starts the process, so the driver spawns it inside the load
    transaction; refusing mid-stream raises before any later chunk reaches STDIN and
    the transaction rolls back. Re-rendering means spawning again: a refused batch
    leaves the loader no state, so the whole run is retryable.
    """

    def __init__(self, request: dict, binary=None):
        self.binary = resolve_loader_binary(binary)
        self.request = request
        self.report: LoaderReport | None = None

    def __iter__(self):
        return self.segments()

    def segments(self):
        process = Popen([self.binary], stdin=PIPE, stdout=PIPE, stderr=PIPE)
        try:
            process.stdin.write(json.dumps(self.request).encode('utf-8'))
        except BrokenPipeError:
            pass  # the loader may refuse before reading; its exit codes below name it
        finally:
            process.stdin.close()
        for kind, *payload in iter_frames(process.stdout):
            if kind == 'segment':
                yield payload[0], [payload[1]]
            else:
                self.report = payload[0]
        code = process.wait()
        if code != 0:
            detail = process.stderr.read().decode('utf-8', 'replace').strip()
            try:
                refusal = json.loads(detail.splitlines()[-1])
                _refuse(refusal['error'], refusal.get('detail', ''))
            except (ValueError, KeyError, TypeError):
                _refuse('LOADER_BINARY_FAILED', f'exit {code}: {detail}')
        if self.report is None:
            _refuse('LOADER_FRAME_INVALID', 'the loader exited cleanly without a report frame')


def reserve_loader_sequences(connection, report: LoaderReport) -> None:
    """Advance ``truss.id_seq`` and ``truss.key_storage_row_seq`` past the run's
    high-water marks, inside the load transaction and before ``copy_end``.

    ``setval`` marks the value used, so the next draw lands one above the mark;
    ``GREATEST`` keeps a sequence that already runs ahead where it is. Sequences do
    not roll back with the transaction, but a skipped id is harmless and a redrawn
    loaded id would collide, so reservation only ever moves them forward.
    """
    for sequence, mark in (('truss.id_seq', report.id_high_water),
                           ('truss.key_storage_row_seq', report.key_storage_high_water)):
        if mark <= 0:
            continue
        name = sql.Identifier(*sequence.split('.'))
        connection.execute(
            sql.SQL('SELECT setval(%s::regclass, GREATEST(COALESCE((SELECT last_value FROM {name}), 0), %s))')
            .format(name=name), (sequence, mark), prepare=False)