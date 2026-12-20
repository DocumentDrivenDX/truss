# SPDX-License-Identifier: MIT OR Apache-2.0
"""A1 acceptance gate: the experimental bulk-load audit entry point on a private
native cluster (PostgreSQL 18.x over a Unix socket, TCP disabled).

Each test installs the store against the bulk-differential fixture catalog (four record
types, no relationships), loads the invented corpus's loader-accepted records through
the real ``truss-bulk-loader`` binary via PR 99's ``load_single_transaction``, and audits
the committed store through :func:`truss._bulk_load_audit.audit_bulk_load`: clean across
bounded pages, counted against the caller-held ``LoadReport`` receipt, refused before any
SQL when the Weft bridge is absent, and never clean when the stored records cannot be
read. F3a covers both orderings of audit and begin, catalog access before disclosure,
partial installations, and barrier cleanup.
Prerequisites follow the S1b gates -- cargo-built loader plus a qualified UMF
checkout (``TRUSS_BULK_DIFF_UMF_REPO`` / ``TRUSS_BULK_LOADER_UMF_ROOT``); missing
prerequisites fail unless ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out.
"""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from psycopg import errors, sql

import test_graph_copy_store_native as store
from test_bulk_differential_gate_native import differential_prerequisites
from test_bulk_differential_loader_native import wire_record
from test_bulk_fast_control_native import other_connection, wait_until_blocked
from test_bulk_load_process_native import catalog_context
from test_graph_copy_store_native import database, postgres  # noqa: F401 -- pytest fixtures
from truss import Ok, _bulk_load_audit, _bulk_load_process, host_operations
from truss._bulk_load_audit import (MATCHED, MISMATCHED, NOT_SUPPLIED,
                                    audit_bulk_load, require_idle_connection,
                                    release_input_from_installed_catalog)
from truss._bulk_load_catalog import (BulkLoadRefused, LoaderBinding,
                                     loader_context, read_bulk_catalog)
from truss._bulk_load_driver import LoadReport, load_single_transaction
from truss._bulk_load_transport import CopyReceipt
from truss._bulk_load_process import LoaderRun, loader_request

REPO_ROOT = Path(__file__).resolve().parents[3]
PINNED_REV = re.compile(r'rev = "([0-9a-f]{7,40})"')
FIXTURES = Path(__file__).parent / 'fixtures' / 'bulk-differential'
CATALOG = json.loads((FIXTURES / 'catalog.json').read_text(encoding='utf-8'))
ALL_RECORDS = [json.loads(line)
               for line in (FIXTURES / 'records.jsonl').read_text(encoding='utf-8').splitlines()
               if line.strip()]
# The four records the loader accepts (the other five die in UMF evaluation or hit an
# unsupported cell family, exactly as the S1b differential gate pins them).
LOADED = ('rec_num_alpha', 'rec_num_boundary', 'rec_bool_true', 'rec_bool_false')


@pytest.fixture(scope='module')
def audit_env():
    """The release loader binary, the qualified UMF root and the pinned revision."""
    umf_root, _ = differential_prerequisites('the bulk-load audit gate')
    match = PINNED_REV.search((REPO_ROOT / 'loader' / 'Cargo.toml').read_text(encoding='utf-8'))
    assert match, 'loader/Cargo.toml pins no umf-core revision'
    try:
        binary = _bulk_load_process.resolve_loader_binary()
    except BulkLoadRefused as exc:
        pytest.fail(f'{exc.detail}; build loader/Cargo.toml or set TRUSS_BULK_LOADER_BIN')
    return {'binary': binary, 'umf_root': str(umf_root), 'commit': match.group(1)}


@pytest.fixture
def loaded(database, audit_env, audit_catalog):
    """The invented corpus and its caller-held PR 99 ``LoadReport``."""
    return load_corpus(database, audit_env)


@pytest.fixture
def audit_catalog(database):
    installed = store.install(database, key_reuse='allow')
    with store.login(database, installed.registrar_role) as registrar:
        result, native_error = store.accept(registrar, CATALOG)
        assert isinstance(result, Ok), (result, str(native_error))


def load_corpus(database, audit_env):
    """Load the invented corpus through the real loader binary and return the PR 99
    ``LoadReport`` -- the receipt the caller holds from the initial load."""
    segments_of, binding = prepare_node_corpus(database, **audit_env)
    return load_single_transaction(database, segments_of, loader=binding)


def prepare_node_corpus(database, *, binary, umf_root, commit):
    """Prepare the same complete node corpus for either bulk load driver."""
    records = [record for record in ALL_RECORDS if record['id'] in LOADED]
    assert len(records) == len(LOADED)
    id_base = database.execute("SELECT nextval('truss.id_seq')").fetchone()[0]
    bucket_base = database.execute("SELECT nextval('truss.key_storage_row_seq')").fetchone()[0]
    context = catalog_context(database, commit)
    context['bucket_id_base'] = bucket_base + 1
    context['edge_id_base'] = id_base + 1
    records = [wire_record(record, id_base + offset)
               for offset, record in enumerate(records, 1)]
    sources = {doc_id: text for doc_id, text in database.execute(
        'SELECT DISTINCT ON (doc_id) doc_id, document FROM truss.schema_doc ORDER BY doc_id, rev DESC')}

    def segments_of(xid):
        return LoaderRun(loader_request(umf_root, context, sources, xid, records), binary=binary)

    # An explicit binding keeps the preflight's canary and pin legs on this checkout's
    # resources regardless of which environment variable named them.
    with database.cursor() as cursor:
        binding = LoaderBinding(umf_root=umf_root,
                                context=loader_context(cursor, read_bulk_catalog(cursor), commit),
                                binary=binary)
    return segments_of, binding


def test_audit_clean_across_pages(database, audit_env, loaded):
    audit = audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            limit='1', umf_root=audit_env['umf_root'])
    # Four copy items, one record per page under limit 1: the loop followed opaque
    # continuations until null rather than trusting a single page to hold everything.
    assert audit.pages >= len(LOADED)
    assert audit.report['policy'] == {'mode': 'full'}
    assert audit.report['verifiedFully'] is True
    assert audit.report['findingsTotal'] == 0
    assert audit.report['scanned'] == len(LOADED)
    # An omitted receipt audits the store but compares nothing.
    assert audit.receipt_status == NOT_SUPPLIED
    assert all(entry['match'] is None for entry in audit.counts.values())
    assert audit.clean
    # The transaction closed and the host-owned connection is idle again.
    require_idle_connection(database)


def test_audit_counts_against_receipt(database, audit_env, loaded):
    release = release_input_from_installed_catalog()
    matched = audit_bulk_load(database, release_input=release, receipt=loaded,
                              umf_root=audit_env['umf_root'])
    assert matched.receipt_status == MATCHED
    assert matched.extra_items_since_load == 0
    assert all(entry['match'] is True for entry in matched.counts.values())
    assert matched.counts['object']['stored_rows'] == loaded.receipts['object'].rows == len(LOADED)
    assert matched.counts['graph_copy_item']['stored_rows'] == loaded.receipts['graph_copy_item'].rows == len(LOADED)
    assert matched.clean

    # A caller-held receipt from a different load breaks the comparison even though
    # every stored record still audits clean: the receipt applies to an unmodified
    # load, and drift stays distinct from dirty findings. The store itself is guarded
    # against raw writes, so the drift rides on the receipt the caller holds.
    shifted = LoadReport(xid=loaded.xid,
                         receipts={**loaded.receipts,
                                   'graph_copy_item': CopyReceipt(table='graph_copy_item',
                                                                 rows=loaded.receipts['graph_copy_item'].rows - 1,
                                                                 nbytes=loaded.receipts['graph_copy_item'].nbytes)})
    tampered = audit_bulk_load(database, release_input=release, receipt=shifted,
                               umf_root=audit_env['umf_root'])
    assert tampered.receipt_status == MISMATCHED
    assert tampered.counts['graph_copy_item']['match'] is False
    assert tampered.counts['object']['match'] is True
    assert tampered.report['findingsTotal'] == 0
    assert not tampered.clean


def test_audit_bridge_required(database, audit_env, loaded, monkeypatch):
    # Stand in for a umf-weft distribution without the records.read binding: the audit
    # must refuse with its named reason before issuing any SQL.
    with monkeypatch.context() as patched:
        patched.setattr(host_operations, '_weft_pair', lambda operation: None)
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_WEFT_BRIDGE_MISSING'
    # And for one whose compiled bindings exist but whose audit bridge does not.
    import weft
    with monkeypatch.context() as patched:
        patched.setattr(weft, 'prepare_record_audit_json', None, raising=False)
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_WEFT_BRIDGE_MISSING'
    require_idle_connection(database)  # no transaction was ever opened
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone()[0] == len(LOADED)


def test_audit_read_failure_is_not_clean(database, audit_env, loaded):
    # Make the snapshot unreadable for the reader: the records.read program fails at
    # its first statement, and the failure maps to a named refusal -- never a report,
    # never a clean verdict.
    database.execute('ALTER TABLE truss.graph_copy_item RENAME TO gone_graph_copy_item')
    with pytest.raises(BulkLoadRefused) as refused:
        audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                        umf_root=audit_env['umf_root'])
    assert refused.value.reason == 'BULK_AUDIT_READ_REFUSED'
    assert '42P01' in refused.value.detail
    _assert_reader_released(database, database)

# --------------------------------------------------------------------------- A1s storage half

_GUARD_TRIGGER_TABLES = ('object', 'edge', 'object_key_bucket', 'key_bucket_guard',
                         'graph_copy_item')


def _inject_defect(database, statements):
    """Inject defects into the committed store, adapted from
    ``scripts/measure-bulk-load/audit-inject.sh`` for this fixture corpus.

    The scratch script bypasses guards with ``session_replication_role = replica``; a
    probe on this cluster showed that does not work here: ``truss.runtime_copy_guard()``
    is installed ``ENABLE ALWAYS``, so it fires under any role and refuses with
    ``copy-store writes require a guarded graph writer``. The working recipe instead
    disables every ``runtime_*`` trigger on the guarded tables in its own transaction
    (ALTER TABLE cannot share a transaction with pending trigger events on the same
    table), runs each defect statement, then restores the triggers. The database fixture
    is private per test, so the window without guards never leaves this test. Returns
    ``(statement, rowcount)`` pairs so callers pin which injections actually fired.

    Unlike the scratch script's offset-500 targets (written against a large measured
    load), every statement here targets the first/minimal row so the four-record
    fixture corpus is actually modified.
    """
    import psycopg
    results = []
    with psycopg.connect(database.info.dsn, autocommit=True) as injector:
        disabled = []
        for table in _GUARD_TRIGGER_TABLES:
            rows = injector.execute(
                'SELECT tgname FROM pg_trigger WHERE NOT tgisinternal '
                f'AND tgrelid = %s::regclass', (f'truss.{table}',)).fetchall()
            for (trigger_name,) in rows:
                injector.execute(f'ALTER TABLE truss.{table} '
                                 f'DISABLE TRIGGER "{trigger_name}"')
                disabled.append((table, trigger_name))
        try:
            for statement in statements:
                # FK enforcement rides on internal RI triggers, so bypass it with the
                # replica role inside the DML transaction -- exactly what lets the
                # prototype defects create the orphans the audit must see.
                with injector.transaction():
                    injector.execute('SET LOCAL session_replication_role = replica')
                    cursor = injector.execute(statement)
                results.append((statement, cursor.rowcount))
        finally:
            for table, trigger_name in disabled:
                injector.execute(f'ALTER TABLE truss.{table} '
                                 f'ENABLE TRIGGER "{trigger_name}"')
    return results


_FIRST_NODE = ("(SELECT object_id FROM truss.graph_copy_item "
               "WHERE kind = 'node' ORDER BY object_id LIMIT 1)")
_MIN_NODE = "(SELECT min(object_id) FROM truss.graph_copy_item WHERE kind = 'node')"
_MAX_NODE = "(SELECT max(object_id) FROM truss.graph_copy_item WHERE kind = 'node')"
_ANY_GUARD = ("(SELECT ctid FROM truss.key_bucket_guard "
              "ORDER BY namespace_sha256, key_sha256 LIMIT 1)")

_ORPHAN = 'STORAGE_FACT_ORPHAN'
_DUPLICATE = 'STORAGE_FACT_DUPLICATE'
_GUARD_HASH = 'STORAGE_FACT_GUARD_HASH'
_METADATA = 'STORAGE_FACT_METADATA'
_COUNT_MISMATCH = 'STORAGE_FACT_COUNT_MISMATCH'
_RECEIPT_MISMATCH = 'STORAGE_FACT_RECEIPT_MISMATCH'

# Sentinel: the record-side read refuses before any report can render, so the defect
# surfaces as BULK_AUDIT_READ_REFUSED -- a missing-companion failure that can never
# look clean, in either direction.
_READ_REFUSED = 'refused'

# The eleven prototype defects from scripts/measure-bulk-load/audit-inject.sh, re-targeted
# at the first row of the four-record corpus. Each entry pins what the bounded structural
# projection sees; degenerate cases are documented, not hidden.
_DEFECT_CASES = [
    pytest.param('delete_object_row',
                 [f'DELETE FROM truss.object WHERE id = {_FIRST_NODE}'],
                 _READ_REFUSED, True, None,
                 'The record-side read hits the missing companion and refuses: a '
                 'missing-companion failure never renders a report, clean or otherwise.'),
    pytest.param('delete_bucket_row',
                 [f'DELETE FROM truss.object_key_bucket WHERE object_id = {_FIRST_NODE}'],
                 _READ_REFUSED, True, None,
                 'Same refusal path as delete_object_row: the lost key bucket makes the '
                 'stored record unreadable rather than silently audited.'),
    pytest.param('delete_item_row',
                 [f'DELETE FROM truss.graph_copy_item WHERE object_id = {_FIRST_NODE}'],
                 {_ORPHAN, _RECEIPT_MISMATCH}, True, 'absent',
                 'The object lost its only carrier and the receipt no longer matches.'),
    pytest.param('delete_guard_row',
                 [f'DELETE FROM truss.key_bucket_guard WHERE ctid = {_ANY_GUARD}'],
                 {_ORPHAN}, True, 'complete',
                 'One bucket lost its guard digest.'),
    pytest.param('delete_edge_row',
                 ['DELETE FROM truss.edge WHERE id = (SELECT min(id) FROM truss.edge)'],
                 set(), False, 'complete',
                 'Degenerate on this corpus: the fixture catalog declares no relations, '
                 'so the injection fires on zero rows and the edge companion arms stay '
                 'armed at zero. Edge detection needs a relation-bearing corpus.'),
    pytest.param('wrong_guard_hash',
                 ["UPDATE truss.key_bucket_guard SET key_sha256 = sha256('x'::bytea) "
                  f'WHERE ctid = {_ANY_GUARD}'],
                 {_ORPHAN, _GUARD_HASH}, True, 'complete',
                 'The tampered digest matches neither direction and fails the hash arm.'),
    pytest.param('duplicate_object_and_bucket',
                 ['INSERT INTO truss.object SELECT id + 900000000, type_id, props, '
                  'retained, root_id, root_type, rev, ver, created_at, updated_at '
                  f'FROM truss.object WHERE id = {_FIRST_NODE}',
                  'INSERT INTO truss.object_key_bucket(storage_row_id,type_id,key_num,'
                  'object_id,namespace_bytes,key_bytes,original_context_bytes) '
                  'SELECT storage_row_id + 900000000, type_id, key_num, '
                  'object_id + 900000000, namespace_bytes, key_bytes, '
                  'original_context_bytes FROM truss.object_key_bucket '
                  f'WHERE object_id = {_FIRST_NODE}'],
                 {_ORPHAN, _DUPLICATE, _COUNT_MISMATCH}, True, 'complete',
                 'The cloned bucket repeats a key group, the clone names no item, and '
                 'the extra bucket has no guard counterpart, breaking the bucket/guard '
                 'closure count.'),
    pytest.param('swap_two_edge_targets',
                 ['UPDATE truss.edge SET target_id = s.source_id, target_type = s.source_type '
                  'FROM truss.edge s WHERE truss.edge.id = (SELECT min(id) FROM truss.edge) '
                  'AND s.id = (SELECT max(id) FROM truss.edge)'],
                 set(), False, 'complete',
                 'Degenerate on this corpus like delete_edge_row: no relations exist, so '
                 'the swap fires on zero rows.'),
    pytest.param('swap_ids_of_two_documents',
                 [f'UPDATE truss.object SET id = CASE id WHEN {_MIN_NODE} THEN {_MAX_NODE} '
                  f'WHEN {_MAX_NODE} THEN {_MIN_NODE} ELSE id END',
                  f'UPDATE truss.graph_copy_item SET object_id = CASE object_id '
                  f'WHEN {_MIN_NODE} THEN {_MAX_NODE} '
                  f'WHEN {_MAX_NODE} THEN {_MIN_NODE} ELSE object_id END',
                  f'UPDATE truss.object_key_bucket SET object_id = CASE object_id '
                  f'WHEN {_MIN_NODE} THEN {_MAX_NODE} '
                  f'WHEN {_MAX_NODE} THEN {_MIN_NODE} ELSE object_id END'],
                 set(), True, 'complete',
                 'A consistent permutation of generated ids preserves every structural '
                 'invariant: all companions still join, keys and counts do not move. '
                 'Bounded normalized facts never quote id identities beyond digests of '
                 'unchanged keys, so catching an identity permutation needs whole-store '
                 'dump comparison -- the separate A2 gate, not this audit.'),
    pytest.param('delete_whole_record_all_tables',
                 ["WITH o AS (SELECT object_id FROM truss.graph_copy_item "
                  "WHERE kind = 'node' ORDER BY object_id LIMIT 1), "
                  'd1 AS (DELETE FROM truss.graph_copy_item WHERE object_id IN '
                  '(SELECT object_id FROM o)), '
                  'd2 AS (DELETE FROM truss.object_key_bucket WHERE object_id IN '
                  '(SELECT object_id FROM o)), '
                  'd3 AS (DELETE FROM truss.key_bucket_guard WHERE (namespace_sha256, '
                  'key_sha256) IN (SELECT sha256(namespace_bytes), sha256(key_bytes) '
                  'FROM truss.object_key_bucket WHERE object_id IN '
                  '(SELECT object_id FROM o))) '
                  'DELETE FROM truss.object WHERE id IN (SELECT object_id FROM o);'],
                 {_RECEIPT_MISMATCH}, True, 'absent',
                 'Removing every companion of one record leaves the store internally '
                 'consistent; only the receipt cross-check sees the removed record.'),
    pytest.param('change_item_value_not_props',
                 ["UPDATE truss.graph_copy_item SET item = replace(item, "
                  "'invented payload', 'tampered note body') "
                  f"WHERE ctid = (SELECT ctid FROM truss.graph_copy_item "
                  "WHERE kind = 'node' ORDER BY object_id LIMIT 1)"],
                 set(), True, 'complete',
                 'Payload text is deliberately outside the bounded projection: the storage '
                 'half normalizes structure and key material only, never quotes values. '
                 'Value drift inside an otherwise valid cell is the record-side scan\'s '
                 'and the A2 gate\'s territory; this audit reports the gap rather than '
                 'claiming coverage.'),
]


def _defect_statements(name):
    """The injected statements of one named prototype defect."""
    for case in _DEFECT_CASES:
        if case.values[0] == name:
            return case.values[1]
    raise AssertionError(f'no defect case named {name}')


@pytest.mark.parametrize(('name', 'statements', 'expected_codes', 'fires',
                          'expected_coverage', 'rationale'),
                         _DEFECT_CASES,
                         ids=[case.values[0] for case in _DEFECT_CASES])
def test_audit_storage_defects(database, audit_env, loaded, name, statements,
                               expected_codes, fires, expected_coverage, rationale):
    # The eleven prototype defects, each injected through the guard-disable recipe and
    # audited with the caller-held receipt. What the structural half must see is pinned
    # per defect; what it must not claim is pinned just as firmly.
    results = _inject_defect(database, statements)
    affected = sum(rowcount for _, rowcount in results)
    assert (affected > 0) is fires, f'{name}: injection changed {affected} rows'

    if expected_codes == _READ_REFUSED:
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database,
                            release_input=release_input_from_installed_catalog(),
                            receipt=loaded, umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_READ_REFUSED'
        require_idle_connection(database)  # the read-only transaction rolled back
        return

    audit = audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            receipt=loaded, umf_root=audit_env['umf_root'])
    codes = {finding['code'] for finding in audit.storage['findings']}
    assert codes == expected_codes, f'{name}: {rationale}'
    assert audit.storage['receiptCoverage'] == expected_coverage
    if expected_codes:
        assert not audit.clean
        assert audit.storage['verified'] is False
        assert audit.storage['findingsTotal'] >= len(expected_codes)
    elif not fires:
        # Degenerate injections leave the store untouched: the audit stays clean and the
        # zero-row companion arms are the honest result, documented in the case tuple.
        assert audit.clean
        assert audit.storage['verified'] is True
    else:
        # Fires but invisible to bounded structural facts (identity permutation, payload
        # text): the report says so through its coverage state instead of claiming more.
        assert audit.storage['findingsTotal'] == 0
    require_idle_connection(database)  # audits stayed read-only


def test_audit_receiptless_coverage(database, audit_env, loaded):
    # Whole-record removal is detected with a receipt; without one the coverage limit is
    # reported, never laundered into a complete-looking verdict. And a missing companion
    # never looks clean whether or not a receipt was supplied.
    release = release_input_from_installed_catalog()
    umf_root = audit_env['umf_root']

    _inject_defect(database, _defect_statements('delete_whole_record_all_tables'))
    receiptless = audit_bulk_load(database, release_input=release, umf_root=umf_root)
    assert receiptless.receipt_status == NOT_SUPPLIED
    assert receiptless.counts['graph_copy_item']['receipt_rows'] is None
    assert receiptless.extra_items_since_load is None
    # Documented coverage limit: one record was removed, the store is internally
    # consistent, and no receipt exists to cross-check against. The report states the
    # absence -- it does not report completeness.
    assert receiptless.storage['receiptCoverage'] == 'absent'
    assert receiptless.storage['verified'] is False
    assert receiptless.storage['findingsTotal'] == 0

    # Structural companions fail loudly even without a receipt: a missing guard digest
    # leaves every record readable, so the report renders -- with findings, never clean.
    _inject_defect(database, _defect_statements('delete_guard_row'))
    companionless = audit_bulk_load(database, release_input=release, umf_root=umf_root)
    codes = {finding['code'] for finding in companionless.storage['findings']}
    assert _ORPHAN in codes
    assert not companionless.clean
    assert companionless.storage['receiptCoverage'] == 'absent'
    require_idle_connection(database)


# The literal-bytes orphan bucket for test_sample_keeps_structural_checks. A deleted
# guard row cannot carry a reproducible digest: namespace_bytes embeds the install's
# random installationId, so the digest changes with every store install. This bucket's
# bytes are chosen by the test instead, and both anti-joins that name an unguarded,
# objectless bucket then report sha256(namespace_bytes || key_bytes) of these literals --
# a value computed offline (printf '%s%s' <namespace> <key> | sha256sum), never by
# running the production projection's SQL against the store.
_ORPHAN_BUCKET_NAMESPACE = 'truss/a1s-sample-test/orphan-namespace/v1'
_ORPHAN_BUCKET_KEY = 'umf-key-tuple-v1:hex:a1ssampletestorphanbucket'
_ORPHAN_BUCKET_CONTEXT = 'truss a1s sample-test original context'
#: Offline sha256sum of the two literals above: lowercase hex, even length, at most 64
#: characters, per the wire spec's example-digest shape.
_ORPHAN_BUCKET_DIGEST = '8812be15e3d5a136b2fc6ec605fbd3302fd3ad40cab909b8437ca6fac4055808'
_ORPHAN_BUCKET_INSERT = (
    'INSERT INTO truss.object_key_bucket '
    '(type_id, key_num, object_id, namespace_bytes, key_bytes, original_context_bytes) '
    f"VALUES (999999, 7, -1, convert_to('{_ORPHAN_BUCKET_NAMESPACE}', 'UTF8'), "
    f"convert_to('{_ORPHAN_BUCKET_KEY}', 'UTF8'), "
    f"convert_to('{_ORPHAN_BUCKET_CONTEXT}', 'UTF8'))")


def test_sample_keeps_structural_checks(database, audit_env, loaded):
    # Bounded pages sample the record stream; the structural projection is whole-store by
    # construction. A paged audit and a full-window audit over the same damaged store must
    # agree exactly on storage facts, and tiny pages must not shrink any check.
    release = release_input_from_installed_catalog()
    umf_root = audit_env['umf_root']
    results = _inject_defect(database, [_ORPHAN_BUCKET_INSERT])
    assert sum(rowcount for _, rowcount in results) == 1

    paged = audit_bulk_load(database, release_input=release, receipt=loaded,
                            limit='1', umf_root=umf_root)
    full = audit_bulk_load(database, release_input=release, receipt=loaded,
                           umf_root=umf_root)
    assert paged.pages >= len(LOADED)
    assert full.pages == 1
    assert paged.storage == full.storage
    findings = paged.storage['findings']
    codes = {finding['code'] for finding in findings}
    assert codes == {_ORPHAN}
    # Independent expected value: the offline-computed digest of the test-chosen bucket
    # bytes -- not a re-run of the production anti-join and digest SQL, which would only
    # agree with the projection by sharing its bugs. Every orphan finding names exactly
    # this identity, so the structural projection saw the whole store, not the sampled
    # record window; each reported digest also keeps the wire-spec shape.
    identities = {finding['identity'] for finding in findings
                  if finding['code'] == _ORPHAN}
    assert identities == {_ORPHAN_BUCKET_DIGEST}
    for digest in identities:
        assert re.fullmatch(r'[0-9a-f]+', digest)
        assert len(digest) % 2 == 0 and len(digest) <= 64
    assert not paged.clean and not full.clean
    require_idle_connection(database)


def test_clean_bulk_audit_with_receipt(database, audit_env, loaded):
    # The positive control: an untouched load audited with its caller-held receipt is
    # verified complete on both halves -- every record scanned clean and every structural
    # invariant holding against the receipt.
    audit = audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            receipt=loaded, umf_root=audit_env['umf_root'])
    assert audit.receipt_status == MATCHED
    assert audit.clean
    assert audit.extra_items_since_load == 0
    assert all(entry['match'] is True for entry in audit.counts.values())
    assert audit.storage['verified'] is True
    assert audit.storage['receiptCoverage'] == 'complete'
    assert audit.storage['audit'] == 'weft-storage-facts/0.1'
    assert audit.storage['findingsTotal'] == 0
    assert audit.storage['findings'] == []
    assert audit.storage['findingsOmitted'] == 0
    require_idle_connection(database)


# The fabricated state row exercises the gate's state check. The concurrency tests
# below use the installed begin control to exercise the real barrier and DDL.

_LOADING_ROW = ("INSERT INTO truss.graph_bulk_load(singleton_id,state,generation,owner_pid,"
                "owner_backend_start,trigger_surface,constraint_surface,index_surface) "
                "VALUES (1,'loading',7,4242,now(),'[]'::jsonb,'[]'::jsonb,'[]'::jsonb)")

def _assert_reader_released(observer, reader):
    require_idle_connection(reader)
    assert not observer.execute("""
        SELECT EXISTS (
            SELECT FROM pg_catalog.pg_locks
            WHERE pid = %s AND locktype = 'advisory'
              AND classid = 1953658227 AND objid = 1735549298 AND objsubid = 2)
        """, (reader.info.backend_pid,)).fetchone()[0]


def test_audit_loading_refused_before_scan(database, audit_env, loaded, monkeypatch):
    release = release_input_from_installed_catalog()
    umf_root = audit_env['umf_root']
    database.execute(_LOADING_ROW)
    with monkeypatch.context() as patched:
        def unexpected_catalog(cursor):
            pytest.fail('audit reached catalog context before checking the loading state')

        patched.setattr(_bulk_load_audit, '_catalog_context', unexpected_catalog)
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database, release_input=release, receipt=loaded, umf_root=umf_root)
        assert refused.value.reason == 'BULK_READ_BUSY'
        assert 'generation 7' in refused.value.detail
        _assert_reader_released(database, database)

    # A fabricated settled row can coexist with a clean audit of this unchanged corpus.
    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    audit = audit_bulk_load(database, release_input=release, receipt=loaded, umf_root=umf_root)
    assert audit.clean
    assert audit.receipt_status == MATCHED
    assert audit.report['scanned'] == len(LOADED)
    _assert_reader_released(database, database)


def test_audit_snapshot_stays_coherent(database, audit_env, audit_catalog, monkeypatch):
    """Begin waits for the real audit even before its transaction-level gate runs."""
    release = release_input_from_installed_catalog()
    admit_reader = _bulk_load_audit._admit_reader
    with (other_connection(database) as owner, other_connection(database) as observer,
          ThreadPoolExecutor(max_workers=1) as pool):
        begin = None

        def begin_before_admission(cursor):
            nonlocal begin
            begin = pool.submit(owner.execute, 'SELECT truss.runtime_graph_bulk_begin(0)')
            wait_until_blocked(observer, owner.info.backend_pid, database.info.backend_pid)
            admit_reader(cursor)

        monkeypatch.setattr(_bulk_load_audit, '_admit_reader', begin_before_admission)
        audit = audit_bulk_load(database, release_input=release, umf_root=audit_env['umf_root'])
        assert audit.clean and audit.report['scanned'] == 0
        assert begin is not None
        assert begin.result().fetchone() == (1,)
        assert owner.execute("SELECT state, generation FROM truss.graph_bulk_load "
                             "WHERE singleton_id=1").fetchone() == ('loading', 1)
        owner.execute('SELECT truss.runtime_graph_bulk_abort(1)')
        _assert_reader_released(observer, database)


def test_audit_waiting_for_begin_observes_loading(database, audit_env, audit_catalog):
    """Commit a real begin while the audit is queued behind its exclusive barrier."""
    release = release_input_from_installed_catalog()
    with (other_connection(database) as owner, other_connection(database) as reader,
          ThreadPoolExecutor(max_workers=1) as pool):
        with owner.transaction():
            generation, = owner.execute('SELECT truss.runtime_graph_bulk_begin(0)').fetchone()
            audit = pool.submit(audit_bulk_load, reader, release_input=release,
                                umf_root=audit_env['umf_root'])
            wait_until_blocked(database, reader.info.backend_pid, owner.info.backend_pid)
        try:
            with pytest.raises(BulkLoadRefused) as refused:
                audit.result()
            assert refused.value.reason == 'BULK_READ_BUSY'
            assert f'generation {generation}' in refused.value.detail
            _assert_reader_released(database, reader)
        finally:
            owner.execute('SELECT truss.runtime_graph_bulk_abort(%s)', (generation,))


def test_audit_execute_alone_cannot_observe_loading(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    with store.login(database) as reader:
        role, = reader.execute('SELECT current_user').fetchone()
        database.execute(sql.SQL('GRANT EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() TO {}')
                         .format(sql.Identifier(role)))
        try:
            for loading in (False, True):
                if loading:
                    database.execute(_LOADING_ROW)
                with pytest.raises(errors.InsufficientPrivilege, match='permission denied for table schema_head'):
                    audit_bulk_load(reader, release_input=release, umf_root=audit_env['umf_root'])
                _assert_reader_released(database, reader)
        finally:
            database.execute(sql.SQL('REVOKE EXECUTE ON FUNCTION truss.runtime_bulk_reader_admit() FROM {}')
                             .format(sql.Identifier(role)))


def test_audit_default_connection_returns_idle(database, audit_env, loaded):
    release = release_input_from_installed_catalog()
    with other_connection(database) as reader:
        reader.autocommit = False
        audit = audit_bulk_load(reader, release_input=release, receipt=loaded,
                                umf_root=audit_env['umf_root'])
        assert audit.clean and audit.receipt_status == MATCHED
        assert reader.autocommit is False
        _assert_reader_released(database, reader)


def test_audit_incomplete_gate_installation(database, audit_env, audit_catalog):
    release = release_input_from_installed_catalog()
    for kind, name in (('TABLE', 'graph_bulk_load'),
                       ('FUNCTION', 'runtime_bulk_reader_admit()')):
        database.execute(f'ALTER {kind} truss.{name} RENAME TO missing_gate_part')
        try:
            with pytest.raises(BulkLoadRefused) as refused:
                audit_bulk_load(database, release_input=release, umf_root=audit_env['umf_root'])
            assert refused.value.reason == 'BULK_AUDIT_READER_GATE_MISSING'
            _assert_reader_released(database, database)
        finally:
            original = name.removesuffix('()')
            suffix = '()' if kind == 'FUNCTION' else ''
            database.execute(f'ALTER {kind} truss.missing_gate_part{suffix} RENAME TO {original}')
