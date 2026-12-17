# SPDX-License-Identifier: MIT OR Apache-2.0
"""A1 acceptance gate: the experimental bulk-load audit entry point on a private
native cluster (PostgreSQL 18.x over a Unix socket, TCP disabled).

Each test installs the store against the bulk-differential fixture catalog (four record
types, no relationships), loads the invented corpus's loader-accepted records through
the real ``truss-bulk-loader`` binary via PR 99's ``load_single_transaction``, and audits
the committed store through :func:`truss._bulk_load_audit.audit_bulk_load`: clean across
bounded pages, counted against the caller-held ``LoadReport`` receipt, refused before any
SQL when the Weft bridge is absent, and never clean when the stored records cannot be
read. Prerequisites follow the S1b gates -- cargo-built loader plus a qualified UMF
checkout (``TRUSS_BULK_DIFF_UMF_REPO`` / ``TRUSS_BULK_LOADER_UMF_ROOT``); missing
prerequisites fail unless ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out.
"""
import json
import os
import re
from pathlib import Path

import pytest

import test_graph_copy_store_native as store
from test_bulk_differential_gate_native import differential_prerequisites
from test_bulk_differential_loader_native import wire_record
from test_bulk_load_process_native import catalog_context
from test_graph_copy_store_native import database, postgres  # noqa: F401 -- pytest fixtures
from truss import Ok, _bulk_load_process, host_operations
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
def loaded(database, audit_env):
    """A freshly installed store holding the bulk-differential catalog and the
    loader-accepted invented records, with the PR 99 ``LoadReport`` the caller holds."""
    installed = store.install(database, key_reuse='allow')
    with store.login(database, installed.registrar_role) as registrar:
        result, native_error = store.accept(registrar, CATALOG)
        assert isinstance(result, Ok), (result, str(native_error))
    return load_corpus(database, audit_env)


def load_corpus(database, audit_env):
    """Load the invented corpus through the real loader binary and return the PR 99
    ``LoadReport`` -- the receipt the caller holds from the initial load."""
    records = [record for record in ALL_RECORDS if record['id'] in LOADED]
    assert len(records) == len(LOADED)
    id_base = database.execute("SELECT nextval('truss.id_seq')").fetchone()[0]
    bucket_base = database.execute("SELECT nextval('truss.key_storage_row_seq')").fetchone()[0]
    context = catalog_context(database, audit_env['commit'])
    context['bucket_id_base'] = bucket_base + 1
    context['edge_id_base'] = id_base + 1
    records = [wire_record(record, id_base + offset)
               for offset, record in enumerate(records, 1)]
    sources = {doc_id: text for doc_id, text in database.execute(
        'SELECT DISTINCT ON (doc_id) doc_id, document FROM truss.schema_doc ORDER BY doc_id, rev DESC')}

    def segments_of(xid):
        return LoaderRun(loader_request(audit_env['umf_root'], context, sources, xid, records),
                         binary=audit_env['binary'])

    # An explicit binding keeps the preflight's canary and pin legs on this checkout's
    # resources regardless of which environment variable named them.
    with database.cursor() as cursor:
        binding = LoaderBinding(umf_root=audit_env['umf_root'],
                                context=loader_context(cursor, read_bulk_catalog(cursor),
                                                       audit_env['commit']),
                                binary=audit_env['binary'])
    return load_single_transaction(database, segments_of, loader=binding)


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
    require_idle_connection(database)  # the read-only transaction rolled back