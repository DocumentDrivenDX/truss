# SPDX-License-Identifier: MIT OR Apache-2.0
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
LOADED = ('rec_num_alpha', 'rec_num_boundary', 'rec_bool_true', 'rec_bool_false')


@pytest.fixture(scope='module')
def audit_env():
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
    return load_corpus(database, audit_env)


@pytest.fixture
def audit_catalog(database):
    installed = store.install(database, key_reuse='allow')
    with store.login(database, installed.registrar_role) as registrar:
        result, native_error = store.accept(registrar, CATALOG)
        assert isinstance(result, Ok), (result, str(native_error))


def load_corpus(database, audit_env):
    segments_of, binding = prepare_node_corpus(database, **audit_env)
    return load_single_transaction(database, segments_of, loader=binding)


def prepare_node_corpus(database, *, binary, umf_root, commit):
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

    with database.cursor() as cursor:
        binding = LoaderBinding(umf_root=umf_root,
                                context=loader_context(cursor, read_bulk_catalog(cursor), commit),
                                binary=binary)
    return segments_of, binding


def test_audit_clean_across_pages(database, audit_env, loaded):
    audit = audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            limit='1', umf_root=audit_env['umf_root'])
    assert audit.pages >= len(LOADED)
    assert audit.report['policy'] == {'mode': 'full'}
    assert audit.report['verifiedFully'] is True
    assert audit.report['findingsTotal'] == 0
    assert audit.report['scanned'] == len(LOADED)
    assert audit.receipt_status == NOT_SUPPLIED
    assert all(entry['match'] is None for entry in audit.counts.values())
    assert audit.clean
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
    with monkeypatch.context() as patched:
        patched.setattr(host_operations, '_weft_pair', lambda operation: None)
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_WEFT_BRIDGE_MISSING'
    import weft
    with monkeypatch.context() as patched:
        patched.setattr(weft, 'prepare_record_audit_json', None, raising=False)
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                            umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_WEFT_BRIDGE_MISSING'
    require_idle_connection(database)
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone()[0] == len(LOADED)


def test_audit_read_failure_is_not_clean(database, audit_env, loaded):
    database.execute('ALTER TABLE truss.graph_copy_item RENAME TO gone_graph_copy_item')
    with pytest.raises(BulkLoadRefused) as refused:
        audit_bulk_load(database, release_input=release_input_from_installed_catalog(),
                        umf_root=audit_env['umf_root'])
    assert refused.value.reason == 'BULK_AUDIT_READ_REFUSED'
    assert '42P01' in refused.value.detail
    _assert_reader_released(database, database)


_GUARD_TRIGGER_TABLES = ('object', 'edge', 'object_key_bucket', 'key_bucket_guard',
                         'graph_copy_item')


def _inject_defect(database, statements):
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

_READ_REFUSED = 'refused'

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
    results = _inject_defect(database, statements)
    affected = sum(rowcount for _, rowcount in results)
    assert (affected > 0) is fires, f'{name}: injection changed {affected} rows'

    if expected_codes == _READ_REFUSED:
        with pytest.raises(BulkLoadRefused) as refused:
            audit_bulk_load(database,
                            release_input=release_input_from_installed_catalog(),
                            receipt=loaded, umf_root=audit_env['umf_root'])
        assert refused.value.reason == 'BULK_AUDIT_READ_REFUSED'
        require_idle_connection(database)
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
        assert audit.clean
        assert audit.storage['verified'] is True
    else:
        assert audit.storage['findingsTotal'] == 0
    require_idle_connection(database)


def test_audit_receiptless_coverage(database, audit_env, loaded):
    release = release_input_from_installed_catalog()
    umf_root = audit_env['umf_root']

    _inject_defect(database, _defect_statements('delete_whole_record_all_tables'))
    receiptless = audit_bulk_load(database, release_input=release, umf_root=umf_root)
    assert receiptless.receipt_status == NOT_SUPPLIED
    assert receiptless.counts['graph_copy_item']['receipt_rows'] is None
    assert receiptless.extra_items_since_load is None
    assert receiptless.storage['receiptCoverage'] == 'absent'
    assert receiptless.storage['verified'] is False
    assert receiptless.storage['findingsTotal'] == 0

    _inject_defect(database, _defect_statements('delete_guard_row'))
    companionless = audit_bulk_load(database, release_input=release, umf_root=umf_root)
    codes = {finding['code'] for finding in companionless.storage['findings']}
    assert _ORPHAN in codes
    assert not companionless.clean
    assert companionless.storage['receiptCoverage'] == 'absent'
    require_idle_connection(database)


_ORPHAN_BUCKET_NAMESPACE = 'truss/a1s-sample-test/orphan-namespace/v1'
_ORPHAN_BUCKET_KEY = 'umf-key-tuple-v1:hex:a1ssampletestorphanbucket'
_ORPHAN_BUCKET_CONTEXT = 'truss a1s sample-test original context'
_ORPHAN_BUCKET_DIGEST = '8812be15e3d5a136b2fc6ec605fbd3302fd3ad40cab909b8437ca6fac4055808'
_ORPHAN_BUCKET_INSERT = (
    'INSERT INTO truss.object_key_bucket '
    '(type_id, key_num, object_id, namespace_bytes, key_bytes, original_context_bytes) '
    f"VALUES (999999, 7, -1, convert_to('{_ORPHAN_BUCKET_NAMESPACE}', 'UTF8'), "
    f"convert_to('{_ORPHAN_BUCKET_KEY}', 'UTF8'), "
    f"convert_to('{_ORPHAN_BUCKET_CONTEXT}', 'UTF8'))")


def test_sample_keeps_structural_checks(database, audit_env, loaded):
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
    identities = {finding['identity'] for finding in findings
                  if finding['code'] == _ORPHAN}
    assert identities == {_ORPHAN_BUCKET_DIGEST}
    for digest in identities:
        assert re.fullmatch(r'[0-9a-f]+', digest)
        assert len(digest) % 2 == 0 and len(digest) <= 64
    assert not paged.clean and not full.clean
    require_idle_connection(database)


def test_clean_bulk_audit_with_receipt(database, audit_env, loaded):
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

    database.execute("UPDATE truss.graph_bulk_load SET state='loaded', finished_at=now()")
    audit = audit_bulk_load(database, release_input=release, receipt=loaded, umf_root=umf_root)
    assert audit.clean
    assert audit.receipt_status == MATCHED
    assert audit.report['scanned'] == len(LOADED)
    _assert_reader_released(database, database)


def test_audit_snapshot_stays_coherent(database, audit_env, audit_catalog, monkeypatch):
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
