# SPDX-License-Identifier: MIT OR Apache-2.0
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
    try:
        cursor.execute('SELECT truss.runtime_bulk_reader_admit()').fetchone()
    except Exception as exc:
        state = getattr(exc, 'sqlstate', None)
        if state == '55P03':
            raise BulkLoadRefused('BULK_READ_BUSY', str(exc).strip()) from exc
        if state in ('42883', '42P01'):
            raise _missing_reader_gate() from exc
        raise


def require_idle_connection(connection) -> None:
    from psycopg.pq import TransactionStatus
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise BulkLoadRefused(
            'BULK_AUDIT_CONNECTION_NOT_IDLE',
            'the audit requires an idle connection; close or commit any open transaction first')

RECORDS_OPERATION = 'records.read'

DEFAULT_LIMIT = '128'
MAX_LIMIT = '1024'
_MAX_LIMIT_VALUE = 1024

ENGINE_RESOURCES = (
    'spec/core/schema.json',
    'spec/core/semantic-type-reference.schema.json',
    'spec/core/extension-package.schema.json',
    'spec/metamodel/generated/core-constraints.json',
    'spec/metamodel/generated/domain-policy.json',
)

_RECEIPT_TABLES = frozenset(WRITTEN_TABLES)

_WORKER_BARRIER = (1953658227, 1735549298)

_READER_GATE_PROBE = """
SELECT to_regprocedure('truss.runtime_bulk_reader_admit()') IS NOT NULL,
       to_regclass('truss.graph_bulk_load') IS NOT NULL"""

NOT_SUPPLIED = 'not_supplied'
MATCHED = 'matched'
MISMATCHED = 'mismatched'


@dataclass(frozen=True, slots=True)
class BulkLoadAudit:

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
    _check_limit(limit)
    expected = _validate_receipt(receipt)
    prepare_audit, check_storage_facts = _require_bridge()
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
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY', prepare=False)
        with connection.cursor() as cursor:
            if gate:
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
            operation_input = {'release': release_input, 'limit': limit}
            if continuation is not None:
                operation_input['continuation'] = continuation
            # and reader admission inside that snapshot (CONTRACT-016).
            outcome = host_operations._audit_records_read(connection, operation_input)
            page, raw = _page_or_refuse(outcome)
            try:
                scan.feed_page(raw)
            except ValueError as exc:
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
