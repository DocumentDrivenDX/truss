# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice H1: the single-transaction load driver against an installed copy store,
with invented rows only. Locks, refuses open transactions, non-empty graphs,
tampered sources and missing markers, commits a small graph with its indexes and
constraints restored."""
from hashlib import sha256
import json
import struct

import psycopg
import pytest

import test_bulk_load_process_native as process_native
from truss import _bulk_load_process
from truss._bulk_load_catalog import (BulkLoadRefused, LoaderBinding, read_bulk_catalog,
                                      read_stored_document)
from truss._bulk_load_driver import (WRITER_LOCK_KEY, LoadReport, load_single_transaction)
from truss._bulk_load_process import default_loader_binding, probe_loader_pin
from test_graph_copy_store_native import copy_model, database, install_copy_store, postgres  # noqa: F401  (pytest fixtures)
from test_bulk_load_process_native import loader_binary  # noqa: F401 -- builds the crate; skips without it

NS_BYTES = bytes.fromhex('aa' * 32)
KEY_BYTES = bytes.fromhex('bb' * 32)
# Hoisted out of the COPY-text f-strings below: a backslash inside an f-string
# expression part is a syntax error before Python 3.12, and CI tests on 3.11.
SCOPE_PROPS = b'{"project": "scope"}'
CREATED = '2026-02-01T00:00:00Z'


def _bytea(raw: bytes) -> str:
    return '\\\\x' + raw.hex()  # COPY text unescapes \\x to the bytea hex marker


def object_line(object_id: int, type_id: int, rev: int, title: str) -> str:
    return (f'{object_id}\t{type_id}\t{{"title": "{title}"}}\t\\N\t\\N\t\\N\t{rev}\t1\t'
            f'{CREATED}\t{CREATED}\n')


def segments_for(database, xid):
    """One invented graph: two documents, one link between them, one keyed bucket."""
    type_id = database.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    rev = database.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    key_num = database.execute('SELECT min(key_num) FROM truss.key_def WHERE type_id=%s', (type_id,)).fetchone()[0]
    rel_type_id = database.execute("SELECT rel_type_id FROM truss.rel_def WHERE rel_id='links'").fetchone()[0]
    guard_ns, guard_key = sha256(NS_BYTES).hexdigest(), sha256(KEY_BYTES).hexdigest()
    return [
        ('object', [object_line(900001, type_id, rev, 'first'), object_line(900002, type_id, rev, 'second')]),
        ('key_bucket_guard', [f'{_bytea(bytes.fromhex(guard_ns))}\t{_bytea(bytes.fromhex(guard_key))}\t0\n']),
        ('object_key_bucket', [f'920001\t{type_id}\t{key_num}\t900001\t{_bytea(NS_BYTES)}\t'
                               f'{_bytea(KEY_BYTES)}\t{_bytea(SCOPE_PROPS)}\n']),
        ('graph_copy_item', [f'node\t{type_id}\t{_bytea(KEY_BYTES)}\tt\t900001\t\\N\t1\t{xid}\t'
                             '{"node": {"type": ["docs", "docs", "Document"], "key": ["d-1"]}}\n']),
        ('edge', [f'910001\t{rel_type_id}\t900001\t{type_id}\t900002\t{type_id}\to-1\t{rev}\n']),
    ]


def _docs_model_with_target_multiplicity(multiplicity):
    """The invented docs fixture whose links relationship carries one target
    multiplicity, installed through the ordinary catalog path."""
    model = copy_model()
    for module in model['modules']:
        for rel in module.get('relationships', []):
            if rel['id'] == 'links':
                rel['targetMultiplicity'] = multiplicity
    return model


def multiplicity_segments(database, xid, case):
    """The base graph plus a third document and a second link: ``fan_out`` leaves
    one source with two targets, ``fan_in`` gives one target two sources."""
    type_id = database.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    rel_type_id = database.execute("SELECT rel_type_id FROM truss.rel_def WHERE rel_id='links'").fetchone()[0]
    rev = database.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    source, target = {'fan_out': (900001, 900003), 'fan_in': (900003, 900002)}[case]
    extra = {'object': object_line(900003, type_id, rev, 'third'),
             'edge': f'910002\t{rel_type_id}\t{source}\t{type_id}\t{target}\t{type_id}\to-2\t{rev}\n'}
    return [(table, chunks + [extra[table]] if table in extra else chunks)
            for table, chunks in segments_for(database, xid)]


@pytest.mark.parametrize('case', ('fan_out', 'fan_in', 'zero_edge_minimum'))
def test_bulk_multiplicity_gate_is_orientation_asymmetric(
        database, loader_binary, case):
    """The gate must bound outgoing edges by the TARGET multiplicity and
    incoming edges by the SOURCE one, exactly as Replace and ApplyBatch do:
    under target max 1, two links from one node to distinct targets refuse
    BULK_MULTIPLICITY and roll back, while two links into one node from distinct
    sources commit. A swap of the two bounds passes exactly one of these cases,
    so neither alone proves the orientation. Under target min 1, a node with no
    outgoing edge refuses too.
    """
    multiplicity = {'min': 1, 'max': '*'} if case == 'zero_edge_minimum' else {'min': 0, 'max': 1}
    install_copy_store(database, _docs_model_with_target_multiplicity(multiplicity))

    def loader(xid):
        if case == 'zero_edge_minimum':
            return segments_for(database, xid)
        return multiplicity_segments(database, xid, case)

    if case == 'fan_in':
        load_single_transaction(database, loader)
        assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (3,)
        assert database.execute('SELECT count(*) FROM truss.edge').fetchone() == (2,)
    else:
        with pytest.raises(BulkLoadRefused) as caught:
            load_single_transaction(database, loader)
        assert caught.value.reason == 'BULK_MULTIPLICITY'
        assert all(database.execute(f'SELECT count(*) FROM truss.{t}').fetchone() == (0,)
                   for t in ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item'))
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)


def surface_shape(connection):
    """The full write surface, compared by definition, not just name or kind:
    every index definition, every constraint definition, the named triggers with
    their enablement, and the backing triggers of each constraint. A rebuild that
    restored only the shapes would not compare equal."""
    written = "('truss.object','truss.edge','truss.key_bucket_guard','truss.object_key_bucket','truss.graph_copy_item')"
    indexes = sorted(row[0] for row in connection.execute(
        'SELECT pg_catalog.pg_get_indexdef(i.indexrelid) FROM pg_index i '
        'JOIN pg_class tc ON tc.oid=i.indrelid '
        'JOIN pg_namespace n ON n.oid=tc.relnamespace '
        f'WHERE n.nspname=$$truss$$ AND tc.oid::regclass::text IN {written}').fetchall())
    constraints = sorted(tuple(row) for row in connection.execute(
        'SELECT c.conrelid::regclass::text, c.conname, c.contype, '
        'pg_catalog.pg_get_constraintdef(c.oid) FROM pg_constraint c '
        f'WHERE c.contype IN ($$p$$,$$u$$,$$f$$) AND (c.conrelid::regclass::text IN {written} '
        f'OR c.confrelid::regclass::text IN {written})').fetchall())
    triggers = sorted(tuple(row) for row in connection.execute(
        'SELECT c.relname, t.tgname, t.tgenabled FROM pg_trigger t '
        'JOIN pg_class c ON c.oid=t.tgrelid '
        'JOIN pg_namespace n ON n.oid=c.relnamespace '
        f'WHERE n.nspname=$$truss$$ AND NOT t.tgisinternal AND c.relname IN '
        "('object','edge','key_bucket_guard','object_key_bucket','graph_copy_item')").fetchall())
    # Internal row-security and referential-integrity triggers carry machine-chosen
    # names, so compare their presence and enablement per table, not their names.
    constraint_triggers = sorted(tuple(row) for row in connection.execute(
        'SELECT c.relname, t.tgenabled FROM pg_trigger t '
        'JOIN pg_class c ON c.oid=t.tgrelid '
        'JOIN pg_namespace n ON n.oid=c.relnamespace '
        f'WHERE n.nspname=$$truss$$ AND t.tgisinternal AND c.relname IN '
        "('object','edge','key_bucket_guard','object_key_bucket','graph_copy_item')").fetchall())
    return {'indexes': indexes, 'constraints': constraints,
            'triggers': triggers, 'constraint_triggers': constraint_triggers}


def test_single_transaction_load_commits_the_graph_with_its_surface_restored(database, loader_binary):
    install_copy_store(database)
    before = surface_shape(database)
    report = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert isinstance(report, LoadReport) and report.receipts['object'].rows == 2
    assert database.execute('SELECT props->\'title\' FROM truss.object ORDER BY id').fetchall() \
        == [('first',), ('second',)]
    counts = {table: database.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0]
              for table in ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')}
    assert counts == {'object': 2, 'edge': 1, 'key_bucket_guard': 1, 'object_key_bucket': 1, 'graph_copy_item': 1}
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item WHERE xid=%s::xid8', (report.xid,)).fetchone() == (1,)
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before  # every dropped index and constraint came back


def test_a_non_empty_graph_refuses_before_any_streaming(database, loader_binary):
    install_copy_store(database)
    first = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert first.receipts['edge'].rows == 1
    called = []

    def refused_loader(xid):
        called.append(xid)
        raise AssertionError('the loader must not run on a non-empty graph')

    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, refused_loader)
    assert caught.value.reason == 'BULK_GRAPH_NOT_EMPTY' and not called
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)


def test_another_writer_holding_the_lock_refuses_the_load(database, loader_binary):
    install_copy_store(database)
    rival = psycopg.connect(database.info.dsn)
    try:
        rival.execute('SELECT pg_advisory_xact_lock(%s, %s)', WRITER_LOCK_KEY)
        with pytest.raises(BulkLoadRefused) as caught:
            load_single_transaction(database, lambda xid: [])
        assert caught.value.reason == 'BULK_WRITER_BUSY'
    finally:
        rival.close()  # rolls the rival's transaction back, releasing the lock
    assert load_single_transaction(database, lambda xid: []).receipts == {}


def test_a_mid_stream_refusal_rolls_the_whole_load_back(database, loader_binary):
    install_copy_store(database)
    before = surface_shape(database)
    clean = object_line(900001, database.execute("SELECT type_id FROM truss.type_def "
                                                "WHERE element='Document'").fetchone()[0], 0, 'doomed')

    def doomed_loader(xid):
        yield 'object', [clean, 'nul\u0000line\n']

    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, doomed_loader)
    assert caught.value.reason == 'LOADER_NUL_REFUSED'
    assert all(database.execute(f'SELECT count(*) FROM truss.{t}').fetchone() == (0,)
               for t in ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item'))
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before


def test_an_open_transaction_refuses_before_the_load_starts(database, loader_binary):
    install_copy_store(database)
    called = []

    def spy(xid):
        called.append(xid)
        return []

    # psycopg nests this block into a savepoint; the load must not report a commit
    # that would only land when the outer transaction ends.
    with database.transaction():
        with pytest.raises(BulkLoadRefused) as caught:
            load_single_transaction(database, spy)
        assert caught.value.reason == 'BULK_CONNECTION_IN_TRANSACTION'
    assert not called
    assert load_single_transaction(database, spy).receipts == {}  # idle again: loads cleanly


def test_a_tampered_source_digest_refuses_inside_the_locked_transaction(database):
    install_copy_store(database)
    # Catalog history is immutable, so stand in for a corrupted store by adding a
    # newer revision whose document no longer matches its recorded digest.
    database.execute('INSERT INTO truss.schema_rev (rev) VALUES (99)')
    database.execute("""
        INSERT INTO truss.schema_doc (rev, ord, doc_id, doc_revision, umf_version,
                                      content_sha256, document, validation)
        SELECT 99, ord, doc_id, doc_revision, umf_version, repeat('0', 64), document, validation
        FROM truss.schema_doc""")
    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, lambda xid: [])
    assert caught.value.reason == 'stored_document_digest_mismatch'
    assert caught.value.detail == database.execute(
        'SELECT doc_id FROM truss.schema_doc WHERE rev <> 99').fetchone()[0]
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)  # nothing streamed


def test_a_divergent_canary_encoder_refuses_before_copy_begin(database, tmp_path):
    install_copy_store(database)
    # A loader binary answering a key tuple the installed catalog derivation cannot reproduce.
    divergent = tmp_path / 'divergent-loader'
    divergent.write_text('#!/bin/sh\nprintf \'{"key_hex": "ffff"}\\n\'\n')
    divergent.chmod(0o755)
    binding = LoaderBinding(umf_root='', context={}, binary=str(divergent))
    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, lambda xid: [], loader=binding)
    assert caught.value.reason == 'canary_key_mismatch'
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)


def test_a_missing_installation_marker_refuses_the_load(database):
    install_copy_store(database)
    # The installation record sits behind the catalog immutability guard; stand the
    # triggers down to fabricate a store whose installation attestation is gone.
    with database.cursor() as cursor:
        cursor.execute('ALTER TABLE truss.runtime_initialization_custody '
                       'DISABLE TRIGGER runtime_initialization_custody_immutable')
        cursor.execute('ALTER TABLE truss.catalog_registration_request DISABLE TRIGGER catalog_immutable')
        cursor.execute('ALTER TABLE truss.catalog_runtime_installation DISABLE TRIGGER catalog_immutable')
        cursor.execute('DELETE FROM truss.runtime_initialization_custody')
        cursor.execute('DELETE FROM truss.catalog_registration_request')
        cursor.execute('DELETE FROM truss.catalog_runtime_installation')
    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, lambda xid: [])
    assert caught.value.reason == 'BULK_INSTALLATION_MARKER_INVALID'
    assert 'installed catalog runtime' in caught.value.detail
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)


def test_the_probe_answers_the_compiled_pin_and_resource_digests(database, loader_binary):
    install_copy_store(database)
    # The batch-less probe runs every open gate and answers with the dependency this
    # binary compiled: its embedded revision and the resource digests it checks against.
    binary, umf_root, rev = loader_binary
    with database.cursor() as cursor:
        catalog = read_bulk_catalog(cursor)
        documents = {selected.document_id: read_stored_document(cursor, selected.document_id).decode('utf-8')
                     for selected in catalog.types}
        binding = default_loader_binding(cursor, catalog)
    assert binding.binary is None or binding.binary == binary
    report = probe_loader_pin(binding, documents)
    assert (report.rows, report.id_high_water, report.key_storage_high_water) == (0, 0, 0)
    assert report.tables == {}
    assert report.umf_rev == rev
    assert len(report.resource_digests) == 5 * 64
    assert all(character in '0123456789abcdef' for character in report.resource_digests)


def test_a_binary_reporting_another_compiled_pin_refuses_before_copy_begin(
        database, monkeypatch, loader_binary):
    install_copy_store(database)
    # A loader whose report frame names another revision than the installation marker
    # this load's context records refuses inside the locked transaction, before any
    # segment renders and before copy_begin drops the write surface.
    body = b'R' + json.dumps({'rows': 0, 'id_high_water': 0, 'key_storage_high_water': 0,
                              'tables': {}, 'umf_rev': '0' * 40,
                              'resource_digests': '0' * (5 * 64)}).encode('utf-8') + b'\n'
    canned = struct.pack('>I', len(body)) + body
    monkeypatch.setattr(_bulk_load_process, 'Popen',
                        lambda argv, **kw: process_native._ScriptedLoader(
                            argv, stdout=canned, stderr=b'', code=0, canary_binary=loader_binary[0]))
    called = []

    def spy(xid):
        called.append(xid)
        return []

    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, spy)
    assert caught.value.reason == 'BULK_UMF_PIN_SKEW'
    assert 'installation marker pins' in caught.value.detail and '0' * 40 in caught.value.detail
    assert not called  # nothing streamed, so copy_begin never ran
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)