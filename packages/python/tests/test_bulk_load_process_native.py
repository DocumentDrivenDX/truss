# SPDX-License-Identifier: MIT OR Apache-2.0
"""Bulk-load slice D2: the process adapter end-to-end on a private native cluster.

Builds ``truss-bulk-loader`` from the repository's loader crate, loads an invented
corpus into an installed copy store through :func:`load_single_transaction`, and
verifies the framed stdout round-trips through the COPY transport, the report's
row counts match the committed rows, and both allocation sequences were reserved
past their high-water marks -- so a subsequent ApplyBatch draws non-colliding ids
even though the corpus deliberately started where the sequences currently sit. A
truncated frame or a non-zero loader exit is a named refusal that rolls the
transaction back to the empty graph.
"""
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

import pytest

import test_graph_copy_store_native as store
from test_graph_copy_store_native import database, postgres  # noqa: F401 -- pytest fixtures
from test_graph_replace_check_native import node, string, wire
from truss import _bulk_load_process
from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_driver import load_single_transaction
from truss._bulk_load_process import LoaderRun, loader_request
from truss._bulk_load_transport import stream_load

REPO_ROOT = Path(__file__).resolve().parents[3]
UMF_CHECKOUT = Path(os.environ.get('TRUSS_UMF_ROOT', str(REPO_ROOT.parent.parent / 'umf')))
PINNED_REV = re.compile(r'rev = "([0-9a-f]{7,40})"')
WRITTEN = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')


@pytest.fixture(scope='module')
def loader_binary():
    """The release binary built from this checkout, plus the runtime UMF root."""
    if shutil.which('cargo') is None:
        pytest.skip('cargo is not installed; truss-bulk-loader cannot be built here')
    match = PINNED_REV.search((REPO_ROOT / 'loader' / 'Cargo.toml').read_text(encoding='utf-8'))
    assert match, 'loader/Cargo.toml pins no umf-core revision'
    if not (UMF_CHECKOUT / '.git').is_dir():
        pytest.skip(f'the UMF checkout {UMF_CHECKOUT} is missing; the loader renders against it')
    build = subprocess.run(['cargo', 'build', '--release'], cwd=REPO_ROOT / 'loader',
                           capture_output=True, text=True)
    assert build.returncode == 0, f'cargo build failed:\n{build.stderr[-2000:]}'
    return str(REPO_ROOT / 'loader' / 'target' / 'release' / 'truss-bulk-loader'), str(UMF_CHECKOUT), match.group(1)


def catalog_context(database, commit):
    """The loader context read from the installed catalog: every live record type
    with its primary key and namespace bytes, every relationship with its admitted
    endpoint pairs, and the installation marker pinning the compiled UMF revision."""
    def end(type_id):
        module, element = database.execute('SELECT module, element FROM truss.type_def WHERE type_id=%s',
                                           (type_id,)).fetchone()
        return {'module': module, 'element': element}

    types = []
    for type_id, document_id, module, element in database.execute(
            "SELECT type_id, document_id, module, element FROM truss.type_def "
            "WHERE kind='record' AND retired_rev IS NULL ORDER BY type_id").fetchall():
        key_id, key_num, prop_ids = database.execute(
            'SELECT key_id, key_num, prop_ids FROM truss.key_def '
            'WHERE type_id=%s AND is_primary AND retired_rev IS NULL', (type_id,)).fetchone()
        namespace = database.execute('SELECT truss.runtime_graph_copy_key_namespace(%s,%s)',
                                     (type_id, key_num)).fetchone()[0]
        props = [{'prop_id': pid, 'element': element_name, 'name': name} for pid, element_name, name
                 in database.execute('SELECT prop_id, element, name FROM truss.prop_def '
                                     'WHERE type_id=%s AND retired_rev IS NULL ORDER BY prop_id',
                                     (type_id,)).fetchall()]
        types.append({'type_id': type_id, 'document_id': document_id, 'module': module, 'element': element,
                      'namespace_hex': bytes(namespace).hex(),
                      'key': {'key_id': key_id, 'key_num': key_num, 'prop_ids': list(prop_ids)},
                      'props': props})
    rels = []
    for rel_type_id, document_id, module, rel_id, assoc_type_id in database.execute(
            'SELECT rel_type_id, document_id, module, rel_id, assoc_type_id FROM truss.rel_def '
            'WHERE retired_rev IS NULL ORDER BY rel_type_id').fetchall():
        rels.append({'rel_type_id': rel_type_id, 'document_id': document_id, 'module': module, 'element': rel_id,
                     'assoc': end(assoc_type_id),
                     'endpoints': [{'source': end(source), 'target': end(target)} for source, target
                                   in database.execute('SELECT source_type, target_type FROM truss.rel_endpoint '
                                                       'WHERE rel_type_id=%s ORDER BY source_type, target_type',
                                                       (rel_type_id,)).fetchall()]})
    rev = database.execute('SELECT rev FROM truss.schema_head').fetchone()[0]
    return {'rev': rev, 'timestamp': '2026-02-14T09:00:00+00:00',
            'bucket_id_base': None, 'edge_id_base': None,  # filled by the caller with probed bases
            'types': types, 'rels': rels, 'umf_marker': {'commit': commit}}


def corpus(record_id, edge_base):
    """Two documents and a link between them, with ids starting exactly where the
    sequences' next draws land so any missed reservation collides downstream."""
    def present(element, text):
        return {'field': {'module': 'docs', 'element': element}, 'state': 'present', 'value': {'string': text}}

    def absent(element):
        return {'field': {'module': 'docs', 'element': element}, 'state': 'absent'}

    def document(offset, doc_id, title):
        return {'id': record_id + offset, 'module': 'docs', 'element': 'Document',
                'values': [present('Document-project', 'd2-proj'), present('Document-id', doc_id)]
                          + ([present('Document-title', title)] if title else [absent('Document-title')])}

    return [document(0, 'doc-1', 'first'), document(1, 'doc-2', None),
            {'id': record_id + 2, 'module': 'docs', 'element': 'Link',
             'values': [present('Link-id', 'link-1'), absent('Link-kind')],
             'source': [{'string': 'd2-proj'}, {'string': 'doc-1'}],
             'target': [{'string': 'd2-proj'}, {'string': 'doc-2'}]}], edge_base


def assert_empty_graph(database):
    for table in WRITTEN:
        assert database.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0] == 0
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone()[0] is False


def test_loader_request_splits_large_runs_into_ordered_render_batches():
    records = [{'id': index} for index in range(10_001)]
    request = loader_request('umf', {}, {}, 'tx-1', records)
    batches = request['batches']
    assert [len(batch['records']) for batch in batches] == [5_000, 5_000, 1]
    assert [record['id'] for batch in batches for record in batch['records']] == list(range(10_001))
    assert all(batch['xid'] == 'tx-1' for batch in batches)


def test_loader_run_drains_large_stderr_and_reaps_abandoned_child(monkeypatch):
    segment = b'S\x06object1\t1\n'
    frame = struct.pack('>I', len(segment)) + segment
    children = []

    def spawn(argv, **kwargs):
        if not children:
            code = ("import json,sys; sys.stdin.buffer.read(); "
                    f"sys.stdout.buffer.write({frame!r}); sys.stdout.buffer.flush(); "
                    "sys.stderr.write(json.dumps({'error':'LOADER_RECORD_INVALID',"
                    "'detail':'x'*1000053})+'\\n'); sys.stderr.flush(); sys.exit(1)")
        else:
            code = ("import sys,time; sys.stdin.buffer.read(); "
                    f"sys.stdout.buffer.write({frame!r}); sys.stdout.buffer.flush(); time.sleep(30)")
        child = subprocess.Popen([sys.executable, '-c', code], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(_bulk_load_process, 'Popen', spawn)
    run = LoaderRun({}, binary='synthetic-loader')
    iterator = iter(run)
    assert next(iterator) == ('object', [b'1\t1\n'])
    with pytest.raises(BulkLoadRefused) as refused:
        next(iterator)
    assert refused.value.reason == 'LOADER_RECORD_INVALID'
    assert len(refused.value.detail) == 1_000_053

    abandoned = LoaderRun({}, binary='synthetic-loader').segments()
    assert next(abandoned) == ('object', [b'1\t1\n'])
    abandoned.close()
    assert children[-1].returncode is not None


def test_stream_load_drains_loader_after_copy_error_to_preserve_refusal(monkeypatch):
    def fail_copy(connection, table, chunks):
        raise RuntimeError('synthetic COPY constraint failure')

    def segments():
        yield 'object', [b'first\n']
        raise BulkLoadRefused('LOADER_UNKNOWN_TYPE', 'later record')

    monkeypatch.setattr('truss._bulk_load_transport.stream_segment', fail_copy)
    with pytest.raises(BulkLoadRefused) as refused:
        stream_load(None, segments())
    assert refused.value.reason == 'LOADER_UNKNOWN_TYPE'


def test_bulk_load_round_trips_a_corpus_and_reserves_sequences(database, loader_binary):
    binary, umf_root, commit = loader_binary
    store.install_copy_store(database)
    # Start both domains exactly where their next draws land: without a reservation
    # the following ApplyBatch redraws loaded ids and collides instead of succeeding.
    id_base = database.execute("SELECT nextval('truss.id_seq')").fetchone()[0]
    bucket_base = database.execute("SELECT nextval('truss.key_storage_row_seq')").fetchone()[0]
    records, edge_base = corpus(id_base + 1, id_base + 4)
    context = catalog_context(database, commit)
    context['bucket_id_base'] = bucket_base + 1
    context['edge_id_base'] = edge_base
    sources = {doc_id: text for doc_id, text in database.execute(
        'SELECT DISTINCT ON (doc_id) doc_id, document FROM truss.schema_doc ORDER BY doc_id, rev DESC')}
    runs = []

    def segments_of(xid):
        run = LoaderRun(loader_request(umf_root, context, sources, xid, records), binary=binary)
        runs.append(run)
        return run

    load = load_single_transaction(database, segments_of)
    report = runs[0].report
    assert report.rows == 13
    assert report.id_high_water == edge_base and report.key_storage_high_water == bucket_base + 3
    expected = {'object': 3, 'edge': 1, 'key_bucket_guard': 3, 'object_key_bucket': 3, 'graph_copy_item': 3}
    for table, count in expected.items():
        assert load.receipts[table].rows == count
        assert database.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0] == count
    assert set(load.receipts) == set(WRITTEN)

    reader, writer = store.module_roles(database)
    body = wire({'interfaceVersion': 'truss-graph-apply-batch/0.1.0',
                 'putNodes': [node('d2-proj', 'doc-9', title=string('later'))],
                 'putLinks': [], 'deleteNodes': [], 'deleteLinks': []})
    with store.login(database, writer) as person:
        outcome = json.loads(person.execute('SELECT truss.person_graph_apply_batch(%s,%s,%s)',
                                            (body, *store.release_args()), prepare=False).fetchone()[0])
    assert outcome['outcome'] == 'applied' and outcome['created'] == '1'
    drawn = database.execute(
        'SELECT o.id, b.storage_row_id FROM truss.object o JOIN truss.object_key_bucket b '
        'ON b.object_id=o.id AND b.type_id=o.type_id WHERE o.id > %s', (report.id_high_water,)).fetchall()
    assert len(drawn) == 1 and drawn[0][0] > report.id_high_water
    assert drawn[0][1] > report.key_storage_high_water


class _CapturedStdin(io.BytesIO):
    """A scripted stdin that keeps its bytes: the loader may close before reading."""

    def __init__(self):
        super().__init__()
        self.captured = b''

    def close(self):
        if not self.closed:
            self.captured = self.getvalue()
        super().close()


class _ScriptedLoader:
    """Stands in for the spawned binary: canned stdout/stderr, fixed exit code.

    The preflight's canary spawn shares this fake, so a canary request is answered by
    the real binary instead -- the scripted framing stays the only synthetic part of
    the run and the canary leg keeps checking real agreement.
    """

    def __init__(self, argv, *, stdout, stderr, code, canary_binary):
        self.stdin, self.stderr = _CapturedStdin(), io.BytesIO(stderr)
        self.code, self._canned, self._canary_binary = code, stdout, canary_binary
        self._stdout = None

    @property
    def stdout(self):
        # Resolved on first read: the caller has written and closed its request by then.
        if self._stdout is None:
            request = self.stdin.captured
            if b'"kind": "canary"' in request:
                answer = subprocess.run([self._canary_binary], input=request, capture_output=True)
                # The real binary owns this spawn's outcome: its exit code and stderr.
                self.code, self.stderr = answer.returncode, io.BytesIO(answer.stderr)
                self._stdout = io.BytesIO(answer.stdout)
            else:
                self._stdout = io.BytesIO(self._canned)
        return self._stdout

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


def test_truncated_frame_is_named_and_rolls_back(database, monkeypatch, loader_binary):
    store.install_copy_store(database)
    truncated = struct.pack('>I', 80) + b'S\x06object\ncut-mid-frame'  # declares 80, carries 21
    monkeypatch.setattr(_bulk_load_process, 'Popen',
                        lambda argv, **kw: _ScriptedLoader(argv, stdout=truncated, stderr=b'', code=0,
                                                           canary_binary=loader_binary[0]))
    with pytest.raises(BulkLoadRefused) as refused:
        load_single_transaction(database, lambda xid: LoaderRun({}, binary=__file__))
    assert refused.value.reason == 'LOADER_FRAME_INVALID'
    assert 'truncated frame body' in refused.value.detail
    assert_empty_graph(database)


def test_nonzero_exit_passes_the_loader_reason_through(database, monkeypatch, loader_binary):
    store.install_copy_store(database)
    refusal = json.dumps({'error': 'LOADER_RECORD_INVALID', 'detail': 'synthetic refusal'}).encode() + b'\n'
    monkeypatch.setattr(_bulk_load_process, 'Popen',
                        lambda argv, **kw: _ScriptedLoader(argv, stdout=b'', stderr=refusal, code=1,
                                                           canary_binary=loader_binary[0]))
    with pytest.raises(BulkLoadRefused) as refused:
        load_single_transaction(database, lambda xid: LoaderRun({}, binary=__file__))
    assert refused.value.reason == 'LOADER_RECORD_INVALID'
    assert refused.value.detail == 'synthetic refusal'
    assert_empty_graph(database)
