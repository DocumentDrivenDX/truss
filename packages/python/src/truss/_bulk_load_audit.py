# SPDX-License-Identifier: MIT OR Apache-2.0
"""Experimental bulk-load audit entry point (slice A1 of ``graph-bulk-load``).

:func:`audit_bulk_load` pages the records stored by a bulk load out of PostgreSQL
through Weft's ``records.read`` program and feeds every page into W3's record-audit
bridge (CONTRACT-020 sections 14.7 and 14.8), then compares the store against the
caller-held initial-load receipt the PR 99 driver produced at commit time. Alongside
the served-record half it projects the physical rows ``records.read`` cannot see --
the five written tables' raw columns -- into one closed ``weft-storage-facts/0.1``
document and hands it to Weft's storage-fact checker, whose findings join the pass
(see :mod:`truss._bulk_load_audit_storage`).

Everything here stays experimental with the gated bulk-load slice. The pinned
``umf-weft`` distribution (0.4.63) carries the ``records.read`` SQL program and the
record-audit bridge; the entry point still refuses with a named reason when an
installed bridge does not, before issuing any SQL.

Catalog and document context, record pages and storage facts all come from the audit's
read-only REPEATABLE READ transaction. Refusals (bridge missing, unsupported protocol,
unreadable snapshot, invalid options) raise :class:`~truss._bulk_load_catalog.BulkLoadRefused`;
dirty records are findings inside the returned report, never exceptions.

On F3 runtimes the audit takes the shared worker barrier at session scope before
opening its transaction and releases it afterwards. This orders the snapshot after
any begin already holding the exclusive barrier and blocks a new begin until the
audit finishes. After checking catalog access, the audit calls the F3 reader gate
in that snapshot. A ``loading`` generation refuses with ``BULK_READ_BUSY`` (SQLSTATE
55P03) before record or storage reads. Stores with neither the gate nor its state
table keep their pre-gate behavior. An installation missing either half refuses.

The receipt comparison applies to an unmodified load: it detects rows that appeared,
disappeared or moved since the loader committed, so a store mutated after its load
reports ``mismatched`` by design; items written under a later xid additionally surface
as ``extra_items_since_load`` and force :attr:`~BulkLoadAudit.clean` False even while
the five table totals still match. The comparison carries no state-table dependency and
no write-time check; the receipt is held by the caller (PR 99's ``LoadReport``) and
passed in.
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from truss import host_operations
from truss._bulk_load_audit_storage import project_storage_facts
from truss._bulk_load_catalog import (BulkLoadRefused, read_bulk_catalog,
                                     read_stored_document)
from truss._bulk_load_driver import LoadReport, WRITTEN_TABLES
from truss.host_operations import PROTOCOL_V3


def _missing_reader_gate() -> BulkLoadRefused:
    return BulkLoadRefused(
        'BULK_AUDIT_READER_GATE_MISSING',
        'the audit requires both truss.runtime_bulk_reader_admit() and truss.graph_bulk_load '
        'on a store with fast-load support')


def _admit_reader(cursor) -> None:
    """Check durable state in the snapshot opened under the session barrier."""
    try:
        cursor.execute('SELECT truss.runtime_bulk_reader_admit()').fetchone()
    except Exception as exc:
        state = getattr(exc, 'sqlstate', None)
        if state == '55P03':  # lock_not_available
            raise BulkLoadRefused('BULK_READ_BUSY', str(exc).strip()) from exc
        if state in ('42883', '42P01'):  # undefined_function, undefined_table
            raise _missing_reader_gate() from exc
        raise


def require_idle_connection(connection) -> None:
    """Raise unless the host-owned connection sits idle: the audit owns only its own
    transaction and never settles or joins one the host left open."""
    from psycopg.pq import TransactionStatus
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise BulkLoadRefused(
            'BULK_AUDIT_CONNECTION_NOT_IDLE',
            'the audit requires an idle connection; close or commit any open transaction first')

#: The ``records.read`` operation this entry point pages through.
RECORDS_OPERATION = 'records.read'

#: Page sizes admitted by Weft's reader: a bounded canonical decimal string, 1..=1024.
DEFAULT_LIMIT = '128'
MAX_LIMIT = '1024'
_MAX_LIMIT_VALUE = 1024

#: The five engine resources the pinned Weft revision prepares the audit against, in the
#: order ``weft_runtime::truss_graph::record_check::ENGINE_RESOURCES`` declares them.
#: Weft verifies each text's digest against its pinned revision; a mismatch refuses.
ENGINE_RESOURCES = (
    'spec/core/schema.json',
    'spec/core/semantic-type-reference.schema.json',
    'spec/core/extension-package.schema.json',
    'spec/metamodel/generated/core-constraints.json',
    'spec/metamodel/generated/domain-policy.json',
)

_RECEIPT_TABLES = frozenset(WRITTEN_TABLES)

#: The shared side of the worker barrier used by begin in graph-copy.sql.
_WORKER_BARRIER = (1953658227, 1735549298)

_READER_GATE_PROBE = """
SELECT to_regprocedure('truss.runtime_bulk_reader_admit()') IS NOT NULL,
       to_regclass('truss.graph_bulk_load') IS NOT NULL"""

NOT_SUPPLIED = 'not_supplied'
MATCHED = 'matched'
MISMATCHED = 'mismatched'


@dataclass(frozen=True, slots=True)
class BulkLoadAudit:
    """One completed audit pass over an installed bulk-loaded store.

    ``report`` is the parsed ``weft-record-audit/0.1`` finish report (policy, scanned,
    checked, skipped, findings); ``pages`` counts the ``records.read`` pages fed to the
    bridge; ``counts`` compares each written table's stored row count against the
    receipt (or reports ``None`` comparisons when no receipt was supplied);
    ``extra_items_since_load`` counts copy items whose xid differs from the receipt's
    (``None`` when no receipt was supplied). It stays independent of ``receipt_status``:
    the status compares the five table totals, which can still match while rows moved
    between transactions, yet any item written under a later xid forces :attr:`clean`
    False on its own.

    ``storage`` is the parsed storage-fact report of the physical-store projection
    (:mod:`truss._bulk_load_audit_storage`): receipt coverage state, per-relation
    companions, duplicates, guard hashes, metadata checks and findings. A receipt-less
    audit reports ``receiptCoverage='absent'`` and cannot verify whole-record removal;
    structural companion failures are findings in either case.

    :attr:`clean` is True only when every scanned record verified, the report rendered
    fully, and -- when a receipt was supplied -- the store still matches it. A refusal
    never produces a ``BulkLoadAudit``: it raises instead, so an incomplete pass can
    never read as clean.
    """

    report: dict[str, Any]
    pages: int
    receipt_status: str
    counts: dict[str, dict[str, Any]]
    extra_items_since_load: int | None
    storage: dict[str, Any]

    @property
    def clean(self) -> bool:
        return (self.report.get('verifiedFully') is True
                and self.report.get('findingsTotal') == 0
                and self.receipt_status != MISMATCHED
                and self.extra_items_since_load in (None, 0)
                and self.storage.get('findingsTotal') == 0)


def release_input_from_installed_catalog() -> dict[str, str]:
    """The exact release manifest bytes of the installed runtime, base64-encoded.

    This is the ``release`` input Weft's programs require; it comes from the same
    compiled catalog the connection serves, so the digest the read plans against is the
    digest the store was built with.
    """
    from truss.catalog_runtime import _verified_release

    original = _verified_release()[0]
    return {'manifest_base64': base64.b64encode(original).decode('ascii')}


def _check_limit(limit: str) -> None:
    if not isinstance(limit, str) or not limit.isdigit() or str(int(limit)) != limit:
        raise BulkLoadRefused('BULK_AUDIT_OPTION_INVALID',
                              f'limit must be a canonical decimal string, got {limit!r}')
    if not 1 <= int(limit) <= _MAX_LIMIT_VALUE:
        raise BulkLoadRefused('BULK_AUDIT_OPTION_INVALID',
                              f'limit must be between 1 and {MAX_LIMIT}, got {limit}')


def _validate_receipt(receipt: LoadReport | None) -> dict[str, Any] | None:
    """Shape-check the caller-held receipt before any SQL: every receipt table one of
    the five written tables, non-negative integer row counts, and a non-empty load xid.
    A written table the receipt does not carry was never COPYed, so its expected row
    count is zero."""
    if receipt is None:
        return None
    if not isinstance(receipt, LoadReport):
        raise BulkLoadRefused('BULK_AUDIT_RECEIPT_INVALID',
                              f'the receipt must be a LoadReport, got {type(receipt).__name__}')
    unexpected = sorted(set(receipt.receipts) - _RECEIPT_TABLES)
    if unexpected:
        raise BulkLoadRefused('BULK_AUDIT_RECEIPT_INVALID', f'receipt tables unexpected={unexpected}')
    counts = {}
    for table in sorted(_RECEIPT_TABLES):
        copy_receipt = receipt.receipts.get(table)
        rows = 0 if copy_receipt is None else copy_receipt.rows
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
            raise BulkLoadRefused('BULK_AUDIT_RECEIPT_INVALID',
                                  f'{table} receipt rows must be a non-negative integer, got {rows!r}')
        counts[table] = rows
    if not isinstance(receipt.xid, str) or not receipt.xid:
        raise BulkLoadRefused('BULK_AUDIT_RECEIPT_INVALID',
                              f'the receipt xid must be a non-empty string, got {receipt.xid!r}')
    return {'xid': receipt.xid, 'counts': counts}


def _require_bridge():
    """The installed Weft must carry the ``records.read`` program, the record-audit
    bridge and the pure storage-fact checker, at the protocols they require. Checked
    before any SQL is issued."""
    try:
        import weft
    except ImportError as exc:
        raise BulkLoadRefused('BULK_AUDIT_WEFT_BRIDGE_MISSING',
                              f'the umf-weft distribution is not installed: {exc}') from exc
    pair = host_operations._weft_pair(RECORDS_OPERATION)
    if pair is None:
        raise BulkLoadRefused(
            'BULK_AUDIT_WEFT_BRIDGE_MISSING',
            f'the installed umf-weft provides no {RECORDS_OPERATION} compile/check binding; '
            'the audit needs a distribution whose pinned UMF revision carries the record-audit bridge')
    reported = host_operations._reported_protocol(pair[0])
    if reported is not None and reported != PROTOCOL_V3:
        raise BulkLoadRefused('BULK_AUDIT_WEFT_BRIDGE_UNSUPPORTED_PROTOCOL',
                              f'{RECORDS_OPERATION} requires {PROTOCOL_V3}; the installed binding '
                              f'reports {reported}')
    prepare = getattr(weft, 'prepare_record_audit_json', None)
    if not callable(prepare):
        raise BulkLoadRefused('BULK_AUDIT_WEFT_BRIDGE_MISSING',
                              'the installed umf-weft provides no prepare_record_audit_json bridge')
    check_storage = getattr(weft, 'check_storage_facts', None)
    if not callable(check_storage):
        raise BulkLoadRefused(
            'BULK_AUDIT_WEFT_BRIDGE_MISSING',
            'the installed umf-weft provides no check_storage_facts bridge; the audit needs '
            'a distribution carrying W3s\' storage-fact checker')
    return prepare, check_storage


def _read_engine_resources(umf_root: str | None) -> list[str]:
    root = umf_root or os.environ.get('TRUSS_BULK_DIFF_UMF_REPO') \
        or os.environ.get('TRUSS_BULK_LOADER_UMF_ROOT')
    if not root:
        raise BulkLoadRefused(
            'BULK_AUDIT_UMF_ROOT_MISSING',
            'pass umf_root or set TRUSS_BULK_DIFF_UMF_REPO / TRUSS_BULK_LOADER_UMF_ROOT to the '
            'UMF checkout the loader compiles against')
    texts = []
    for relative in ENGINE_RESOURCES:
        path = Path(root) / relative
        if not path.is_file():
            raise BulkLoadRefused('BULK_AUDIT_UMF_RESOURCE_MISSING', f'{path} is missing')
        texts.append(path.read_text(encoding='utf-8'))
    return texts


def _refusal_from_weft(exc: ValueError) -> BulkLoadRefused:
    """Weft surfaces its refusals as ``CODE: detail`` value errors; keep the code and
    report it as Truss's own named refusal rather than letting it escape raw."""
    text = str(exc)
    code, _, detail = text.partition(':')
    code = code.strip()
    if not code or ' ' in code:
        return BulkLoadRefused('BULK_AUDIT_EVALUATION_REFUSED', text)
    return BulkLoadRefused(code, detail.strip() or text)


def _end(cursor, type_id: int) -> dict[str, str]:
    row = cursor.execute('SELECT module, element FROM truss.type_def WHERE type_id=%s',
                         (type_id,)).fetchone()
    if row is None:
        raise BulkLoadRefused('catalog_incomplete', f'type {type_id} is referenced but absent')
    return {'module': row[0], 'element': row[1]}


def _catalog_context(cursor) -> dict[str, Any]:
    """The Weft record-audit catalog context, read from the audit's own snapshot:
    every live record type with its canary key (primary, else lowest key number -- the
    same key the loader wrote bucket rows against), every relationship with its admitted
    endpoint pairs, and the digest-verified stored document of every referenced type."""
    catalog = read_bulk_catalog(cursor)
    types, sources = [], {}
    for selected in catalog.types:
        key = selected.canary_key()
        if key is None:
            raise BulkLoadRefused('catalog_incomplete',
                                  f'{selected.module}.{selected.element} declares no key')
        sources[selected.document_id] = read_stored_document(cursor, selected.document_id).decode('utf-8')
        types.append({'type_id': selected.type_id, 'document_id': selected.document_id,
                      'module': selected.module, 'element': selected.element,
                      'key': {'key_id': key.key_id, 'key_num': key.key_num,
                              'prop_ids': list(key.prop_ids)},
                      'props': [{'prop_id': prop.prop_id, 'element': prop.element, 'name': prop.name}
                                for prop in selected.properties]})
    rels = [{'rel_type_id': rel.rel_type_id, 'document_id': rel.document_id,
             'module': rel.module, 'element': rel.rel_id,
             'assoc': _end(cursor, rel.assoc_type_id) if rel.assoc_type_id is not None else None,
             'endpoints': [{'source': _end(cursor, source), 'target': _end(cursor, target)}
                           for source, target in rel.endpoints]}
            for rel in catalog.relationships]
    return {'types': types, 'rels': rels, 'sources': sources}


def _page_or_refuse(outcome: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """One ``run_operation`` outcome is either a page envelope or a named refusal.
    Refusals and native errors map to their own reasons, never to a dirty finding.
    Returns the parsed page and its wire text, which is what the bridge consumes:
    the executor hands the checked page back as JSON, so re-serializing canonically
    reproduces exactly the text Weft's checker produced."""
    value = outcome.get('value')
    if isinstance(value, str):
        try:
            page = json.loads(value)
        except ValueError as exc:
            raise BulkLoadRefused('BULK_AUDIT_PAGE_INVALID', f'the read returned non-JSON text: {exc}') from exc
    elif isinstance(value, dict):
        page = value
    else:
        detail = {key: outcome[key] for key in ('code', 'detail', 'class', 'sqlstate', 'message', 'error')
                  if key in outcome}
        raise BulkLoadRefused('BULK_AUDIT_READ_REFUSED', json.dumps(detail, sort_keys=True))
    if isinstance(page, dict) and isinstance(page.get('records'), list) and 'continuation' in page:
        return page, json.dumps(page, separators=(',', ':'), sort_keys=True)
    raise BulkLoadRefused('BULK_AUDIT_PAGE_INVALID', f'unexpected page shape: {str(page)[:200]}')


def audit_bulk_load(connection, *, release_input: dict[str, str],
                    receipt: LoadReport | None = None, limit: str = DEFAULT_LIMIT,
                    umf_root: str | None = None) -> BulkLoadAudit:
    """Audit one bulk-loaded store on an idle host-owned ``connection``.

    The connection must be idle (no open transaction) and may use either autocommit
    setting. The audit temporarily uses autocommit for its probe and session lock,
    restores the original setting and returns the connection idle. If barrier acquisition
    or release fails and its outcome is uncertain, the audit closes the session.
    This function opens one REPEATABLE READ READ ONLY transaction, reads the catalog
    and document context from it, follows opaque continuations through bounded
    ``records.read`` pages, feeds each page into the W3 record-audit bridge under the full policy,
    counts the five written tables in the same snapshot, projects the raw physical rows
    into the closed ``weft-storage-facts/0.1`` document W3s checks, and closes the
    transaction -- committed or rolled back, including under cancellation.

    Its ``records.read`` page calls go through the private module-level entry
    point ``host_operations._audit_records_read``: this entry point takes the session
    barrier itself at session scope before opening its transaction, and that entry
    point re-applies catalog-head authorization and reader admission inside the
    snapshot and refuses any connection not sitting inside such a transaction, so no
    SQL-settable state is consulted and no public signature carries a channel flag
    (CONTRACT-016).

    ``release_input`` is the installed runtime's exact release manifest bytes (see
    :func:`release_input_from_installed_catalog`). ``receipt`` is the caller-held PR 99
    ``LoadReport``; omit it to audit without the receipt comparison, or pass it to detect
    any row that appeared, disappeared or moved since the load committed -- which makes
    this meaningful only for an unmodified load. ``limit`` is the page size (1..=1024,
    default 128). ``umf_root`` locates the pinned UMF checkout's engine resources.

    Raises :class:`~truss._bulk_load_catalog.BulkLoadRefused` for any refusal, including
    an unsupported Weft bridge (checked before any SQL), a fast load observed ``loading``
    at the F3 reader gate (``BULK_READ_BUSY``, before record or storage reads) and
    an unreadable snapshot; dirty records surface as findings inside the returned report.
    """
    _check_limit(limit)
    expected = _validate_receipt(receipt)
    prepare_audit, check_storage_facts = _require_bridge()   # refuse an unsupported bridge before any SQL
    resources = _read_engine_resources(umf_root)
    if not isinstance(release_input, dict) or set(release_input) != {'manifest_base64'}:
        raise BulkLoadRefused('BULK_AUDIT_RELEASE_INVALID',
                              'release_input must carry exactly manifest_base64')
    manifest = release_input['manifest_base64']
    if not isinstance(manifest, str):
        raise BulkLoadRefused('BULK_AUDIT_RELEASE_INVALID', 'manifest_base64 must be ASCII text')
    try:
        decoded = base64.b64decode(manifest.encode('ascii'), validate=True)
    except Exception as exc:
        raise BulkLoadRefused('BULK_AUDIT_RELEASE_INVALID', f'manifest_base64 is not valid base64: {exc}') from exc
    if base64.b64encode(decoded).decode('ascii') != manifest:
        raise BulkLoadRefused('BULK_AUDIT_RELEASE_INVALID', 'manifest_base64 is not canonical')

    require_idle_connection(connection)
    autocommit = connection.autocommit
    try:
        if not autocommit:
            connection.autocommit = True
        gate, state_table = connection.execute(_READER_GATE_PROBE).fetchone()
        if gate != state_table:
            raise _missing_reader_gate()
        acquired = False
        try:
            if gate:
                connection.execute(
                    'SELECT pg_catalog.pg_advisory_lock_shared(%s, %s)', _WORKER_BARRIER)
                acquired = True
            return _audit_snapshot(
                connection, gate=gate, release_input=release_input, limit=limit,
                expected=expected, prepare_audit=prepare_audit, resources=resources,
                check_storage_facts=check_storage_facts)
        finally:
            if gate and not acquired:
                # A cancellation or transport error can hide a successful acquisition.
                connection.close()
            elif acquired and not connection.closed:
                try:
                    connection.execute(
                        'SELECT pg_catalog.pg_advisory_unlock_shared(%s, %s)', _WORKER_BARRIER)
                except BaseException:
                    connection.close()
                    raise
    finally:
        if not autocommit and not connection.closed:
            connection.autocommit = False


def _audit_snapshot(connection, *, gate, release_input, limit, expected, prepare_audit,
                    resources, check_storage_facts) -> BulkLoadAudit:
    with connection.transaction():
        # One snapshot for context, every page and every count: the isolation level and
        # read-only mode are set before any query, as Weft's snapshot gate requires.
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
        with connection.cursor() as cursor:
            if gate:
                # Match the catalog's first privilege check before the definer gate
                # can disclose a loading generation. This read also pins the snapshot.
                cursor.execute('SELECT rev FROM truss.schema_head WHERE id=1')
                _admit_reader(cursor)
            context = _catalog_context(cursor)
        context_text = json.dumps(context, separators=(',', ':'), sort_keys=True)
        try:
            prepared = prepare_audit(context_text, resources)
            scan = prepared.scan(None)
        except ValueError as exc:
            raise _refusal_from_weft(exc) from exc
        policy = json.loads(scan.policy())
        if policy.get('mode') != 'full':
            raise BulkLoadRefused('BULK_AUDIT_POLICY_UNEXPECTED', f'the bridge opened {policy}, not full')

        continuation, pages, seen = None, 0, 0
        while True:
            # The first page carries no continuation at all: Weft reads a missing field
            # as the start cursor and refuses an empty-string token as invalid.
            operation_input = {'release': release_input, 'limit': limit}
            if continuation is not None:
                operation_input['continuation'] = continuation
            # Private module-level entry point: only this audit reaches it. The
            # call runs inside the audit's own snapshot under the session barrier
            # hold above, and the entry point re-applies catalog-head authorization
            # and reader admission inside that snapshot (CONTRACT-016).
            outcome = host_operations._audit_records_read(connection, operation_input)
            page, raw = _page_or_refuse(outcome)
            try:
                scan.feed_page(raw)
            except ValueError as exc:
                # A page the bridge refuses maps like prepare and finish do, so no
                # Weft refusal escapes this entry point as a raw ValueError.
                raise _refusal_from_weft(exc) from exc
            pages += 1
            seen += len(page['records'])
            continuation = page['continuation']
            if continuation is None:
                break
            if not isinstance(continuation, str) or not continuation:
                raise BulkLoadRefused('BULK_AUDIT_PAGE_INVALID',
                                      f'continuation must be a non-empty token or null, got {continuation!r}')

        stored = {}
        extra = None
        facts = None
        with connection.cursor() as cursor:
            for table in sorted(_RECEIPT_TABLES):
                stored[table] = cursor.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0]
            if expected is not None:
                extra = cursor.execute(
                    'SELECT count(*) FROM truss.graph_copy_item WHERE xid <> %s::xid8',
                    (expected['xid'],)).fetchone()[0]
            facts = project_storage_facts(cursor, receipt_expected=expected)
        try:
            storage = json.loads(check_storage_facts(
                json.dumps(facts, separators=(',', ':'), sort_keys=True)))
        except ValueError as exc:
            # The checker is pure over the projected document: only a malformed
            # projection refuses here; dirty stores surface as findings, never exceptions.
            raise _refusal_from_weft(exc) from exc

        counts = {}
        mismatched = False
        for table in sorted(_RECEIPT_TABLES):
            if expected is None:
                counts[table] = {'receipt_rows': None, 'stored_rows': stored[table], 'match': None}
                continue
            receipt_rows = expected['counts'][table]
            match = receipt_rows == stored[table]
            mismatched = mismatched or not match
            counts[table] = {'receipt_rows': receipt_rows, 'stored_rows': stored[table], 'match': match}
        receipt_status = (NOT_SUPPLIED if expected is None
                          else (MISMATCHED if mismatched else MATCHED))

        try:
            report = json.loads(scan.finish())
        except ValueError as exc:
            raise _refusal_from_weft(exc) from exc

    return BulkLoadAudit(report=report, pages=pages, receipt_status=receipt_status,
                         counts=counts, extra_items_since_load=extra, storage=storage)
