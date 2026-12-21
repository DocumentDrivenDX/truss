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
from subprocess import PIPE, Popen, TimeoutExpired
from threading import Thread

from psycopg import sql

from truss._bulk_load_catalog import BulkLoadRefused, LoaderBinding, loader_context

# Where a packaged payload build leaves the binary (setup.py ships the crate under
# truss/_bulk_loader); an explicit argument or this environment variable wins.
PAYLOAD_BINARY = Path(__file__).resolve().parent / '_bulk_loader' / 'target' / 'release' / 'truss-bulk-loader'

# A repository checkout builds beside the crate instead; installed wheels only carry
# the payload sources, so this candidate is absent there and the named refusal stands.
_PARENTS = Path(__file__).resolve().parents
REPO_BINARY = (_PARENTS[4] / 'loader' / 'target' / 'release' / 'truss-bulk-loader'
               if len(_PARENTS) > 4 else None)


def resolve_loader_binary(binary=None) -> str:
    """The binary path: an explicit argument, ``TRUSS_BULK_LOADER_BIN``, the payload,
    then a repository checkout build."""
    candidates = [binary, os.environ.get('TRUSS_BULK_LOADER_BIN'), str(PAYLOAD_BINARY),
                  str(REPO_BINARY) if REPO_BINARY else None]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise BulkLoadRefused(
        'LOADER_BINARY_MISSING',
        'no truss-bulk-loader binary found; pass one explicitly, set TRUSS_BULK_LOADER_BIN, '
        'or build the packaged loader payload')


_REV_MARKER = 'rev = "'


def pinned_umf_revision() -> str:
    """The UMF rev the loader crate compiles against, read from its Cargo.toml: the
    packaged payload beside this module first, then the repository checkout."""
    candidates = [Path(__file__).resolve().parent / '_bulk_loader' / 'Cargo.toml']
    if REPO_BINARY is not None:
        candidates.append(_PARENTS[4] / 'loader' / 'Cargo.toml')
    for candidate in candidates:
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding='utf-8')
        at = text.find(_REV_MARKER)
        while at >= 0:
            rev = text[at + len(_REV_MARKER):].split('"', 1)[0]
            if len(rev) >= 7 and all(character in '0123456789abcdef' for character in rev):
                return rev
            at = text.find(_REV_MARKER, at + 1)
    raise BulkLoadRefused('LOADER_UMF_SKEW', 'no loader Cargo.toml found to read the compiled UMF pin from')


def _default_umf_root() -> str:
    """``TRUSS_BULK_LOADER_UMF_ROOT`` when set, otherwise the nearest ancestor's sibling
    ``umf`` git checkout (the repository layout's own convention), and finally the
    loader's own ``../umf`` default, which its named refusals police."""
    configured = os.environ.get('TRUSS_BULK_LOADER_UMF_ROOT')
    if configured:
        return configured
    for parent in _PARENTS:
        candidate = parent.parent / 'umf'
        if (candidate / '.git').is_dir():
            return str(candidate)
    return '../umf'


def default_loader_binding(cursor, catalog) -> LoaderBinding:
    """The binding the preflight builds when the host supplies none: the UMF root from
    the environment (the loader's own default otherwise), the context read from the
    installed catalog, and the pin from the loader crate's Cargo.toml."""
    return LoaderBinding(umf_root=_default_umf_root(),
                         context=loader_context(cursor, catalog, pinned_umf_revision()))


def run_loader_canary(binding: LoaderBinding, sources: dict, module: str, element: str,
                      key_values: list) -> bytes:
    """Spawn the loader binary with one canary request and answer its exactly-one JSON
    line ``{"key_hex": "<hex>"}`` as the key bytes (``loader/README.md``) -- the same Rust
    encoder that writes the rows' key bytes.

    A non-zero exit passes the loader's named refusal reason through unchanged -- the
    same stderr-and-nonzero-exit rule as the load path above; stdout that is not that one
    line is a named ``LOADER_CANARY_INVALID``.
    """
    request = {'kind': 'canary', 'umf_root': binding.umf_root, 'context': binding.context,
               'sources': sources, 'type': {'module': module, 'element': element},
               'key_values': key_values}
    process = Popen([resolve_loader_binary(binding.binary)], stdin=PIPE, stdout=PIPE, stderr=PIPE)
    try:
        process.stdin.write(json.dumps(request).encode('utf-8'))
    except BrokenPipeError:
        pass  # the loader may refuse before reading; its exit codes below name it
    finally:
        process.stdin.close()
    line = process.stdout.readline()
    code = process.wait()
    if code != 0:
        detail = process.stderr.read().decode('utf-8', 'replace').strip()
        try:
            refusal = json.loads(detail.splitlines()[-1])
            _refuse(refusal['error'], refusal.get('detail', ''))
        except (ValueError, KeyError, TypeError):
            _refuse('LOADER_BINARY_FAILED', f'exit {code}: {detail}')
    try:
        return bytes.fromhex(json.loads(line)['key_hex'])
    except (ValueError, KeyError, TypeError) as error:
        raise BulkLoadRefused('LOADER_CANARY_INVALID', f'canary answer is not one key_hex line: {error}') from error


@dataclass(frozen=True, slots=True)
class LoaderReport:
    """The final ``R`` frame: rendered row counts, both sequence high-water marks, and
    the dependency this binary compiled -- the UMF revision embedded at build time and
    the SHA-256 digests its engine resources were checked against."""

    rows: int
    id_high_water: int
    key_storage_high_water: int
    tables: dict
    umf_rev: str
    resource_digests: str

    @classmethod
    def parse(cls, body: bytes) -> 'LoaderReport':
        try:
            report = json.loads(body)
            # The binary's report frame carries the totals, both marks and the compiled
            # dependency's pin and resource digests; the per-table counts ride along only
            # when the host library renders them, so they stay optional.
            values = (int(report['rows']), int(report['id_high_water']),
                      int(report['key_storage_high_water']), dict(report.get('tables') or {}),
                      str(report['umf_rev']), str(report['resource_digests']))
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
    """Request object for the binary's stdin, split into bounded render batches.

    Each completed batch emits its table-grouped segments immediately. A 5,000-record
    batch keeps COPY commands coarse while allowing the driver to drain COPY as later
    batches render; the entire load still shares the caller's transaction.
    """
    batch_size = 5_000
    batches = [{'xid': xid, 'records': records[start:start + batch_size]}
               for start in range(0, len(records), batch_size)]
    return {'umf_root': umf_root, 'context': context, 'sources': sources, 'batches': batches}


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
        stderr = []
        stderr_reader = Thread(target=lambda: stderr.append(process.stderr.read()), daemon=True)
        stderr_reader.start()
        try:
            try:
                process.stdin.write(json.dumps(self.request).encode('utf-8'))
            except BrokenPipeError:
                pass  # the loader may refuse before reading; its exit codes below name it
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            for kind, *payload in iter_frames(process.stdout):
                if kind == 'segment':
                    yield payload[0], [payload[1]]
                else:
                    self.report = payload[0]
            code = process.wait()
            stderr_reader.join()
            if code != 0:
                detail = (stderr[0] if stderr else b'').decode('utf-8', 'replace').strip()
                try:
                    refusal = json.loads(detail.splitlines()[-1])
                    _refuse(refusal['error'], refusal.get('detail', ''))
                except (ValueError, KeyError, TypeError, IndexError):
                    _refuse('LOADER_BINARY_FAILED', f'exit {code}: {detail}')
            if self.report is None:
                _refuse('LOADER_FRAME_INVALID', 'the loader exited cleanly without a report frame')
        finally:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except TimeoutExpired:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    process.wait()
            process.stdout.close()
            process.stderr.close()
            stderr_reader.join(timeout=5)


def probe_loader_pin(binding: LoaderBinding, sources: dict) -> LoaderReport:
    """Spawn the binary with the preflight's context and stored documents but no batches,
    and answer with its closing report frame. ``RecordLoader::open`` runs every gate first
    (marker skew, resource digests, NUL scan), so the report names the UMF revision and
    resource digests the binary actually compiled -- the pin a host binds its installation
    record to, never one copied from a manifest (``loader/README.md``'s report frame).
    """
    request = {'umf_root': binding.umf_root, 'context': binding.context,
               'sources': sources, 'batches': []}
    run = LoaderRun(request, binary=binding.binary)
    list(run)  # no batches render no segments; the stream closes with the report
    return run.report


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
