# SPDX-License-Identifier: MIT OR Apache-2.0
"""M1a smoke test: the shipped-driver bench runner converts its invented corpus to the
loader ABI and drives one full ``load_single_transaction`` trial into an installed copy
store, then checks all five table counts against the corpus formula. Small on purpose:
no performance measurement here."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from truss import LocalPostgres

REPO_ROOT = Path(__file__).resolve().parents[3]
BENCH_SCRIPT = REPO_ROOT / 'scripts' / 'measure-bulk-load' / 'bench-shipped.py'
PINNED_REV = re.compile(r'rev = "([0-9a-f]{7,40})"')


def _load_bench():
    spec = importlib.util.spec_from_file_location('bench_shipped', BENCH_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope='module')
def bench():
    return _load_bench()


def _umf_root(bench) -> str | None:
    """A UMF checkout whose HEAD matches the loader pin, accepting git worktrees."""
    pinned = bench.pinned_revision()
    candidates = []
    if os.environ.get('TRUSS_UMF_ROOT'):
        candidates.append(Path(os.environ['TRUSS_UMF_ROOT']))
    workspace = REPO_ROOT.parent.parent
    candidates += sorted(workspace.glob('umf')) + sorted(workspace.glob('umf/*'))
    for candidate in candidates:
        if not (candidate / 'spec' / 'core' / 'schema.json').exists():
            continue
        done = subprocess.run(['git', '-C', str(candidate), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True)
        if done.returncode == 0 and done.stdout.strip() == pinned:
            return str(candidate)
    return None


@pytest.fixture(scope='module')
def loader_binary(bench):
    """The release binary built from this checkout plus its matching UMF root; skips when
    cargo or a pinned UMF checkout is unavailable."""
    if shutil.which('cargo') is None:
        pytest.skip('cargo is not installed; truss-bulk-loader cannot be built here')
    umf_root = _umf_root(bench)
    if umf_root is None:
        pytest.skip('no UMF checkout at the pinned revision; the loader renders against it')
    target = os.environ.get('CARGO_TARGET_DIR')
    build = subprocess.run(['cargo', 'build', '-j', '4', '--release'], cwd=REPO_ROOT / 'loader',
                           capture_output=True, text=True)
    assert build.returncode == 0, f'cargo build failed:\n{build.stderr[-2000:]}'
    binary = Path(target) / 'release' / 'truss-bulk-loader' if target \
        else REPO_ROOT / 'loader' / 'target' / 'release' / 'truss-bulk-loader'
    assert binary.exists(), f'no binary at {binary}'
    return str(binary), umf_root


@contextmanager
def scratch_database(uri, name):
    with psycopg.connect(uri, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(uri, dbname=name, autocommit=True,
                                 options='-c statement_timeout=60000') as connection:
                yield connection
        finally:
            control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def test_bench_corpus_named_counts(bench, tmp_path):
    documents, folders = 37, 5
    first_dir = tmp_path / 'corpus-a'
    stats = bench.generate_corpus(first_dir, documents, folders)
    expected_links = bench.expected_link_records(documents, folders)
    assert stats == {'documents': documents, 'folders': folders, 'link_records': expected_links}
    assert (first_dir / 'folders.jsonl').exists()
    assert list(first_dir.glob('docs.*.jsonl')) and list(first_dir.glob('links.*.jsonl'))

    records = list(bench.read_corpus(first_dir))
    named = bench.corpus_named_counts(records)
    assert named['named'] == {'Document': documents, 'Folder': folders,
                              'Link': expected_links - documents, 'Membership': documents}
    assert named['kinds'] == {'doc': documents, 'folder': folders,
                              'links': expected_links - documents, 'in': documents}

    # Seeded generation: repeated invocations produce identical invented data.
    second_dir = tmp_path / 'corpus-b'
    bench.generate_corpus(second_dir, documents, folders)
    for name in ('folders.jsonl', *sorted(p.name for p in first_dir.glob('docs.*.jsonl')),
                 *sorted(p.name for p in first_dir.glob('links.*.jsonl'))):
        assert (first_dir / name).read_bytes() == (second_dir / name).read_bytes(), name

    # Topology spot checks against the generator's formulas.
    by_id = {record['i']: record for record in records if record['k'] == 'doc'}
    assert by_id[bench.doc_id(5)]['t'].startswith('Field note 000005: ')
    assert len(by_id[bench.doc_id(5)]['n']) >= 2300
    folder_ids = {record['i'] for record in records if record['k'] == 'folder'}
    assert folder_ids == {f'f{i:04d}' for i in range(folders)}
    doc_links = [record for record in records if record['k'] == 'links']
    memberships = [record for record in records if record['k'] == 'in']
    assert {record['si'] for record in doc_links} <= set(by_id)
    assert {record['ti'] for record in doc_links} <= set(by_id)
    for index in (0, 1, 6, 36):
        want = {bench.doc_id(t) for t in bench.link_targets(index, documents)}
        got = {record['ti'] for record in doc_links if record['si'] == bench.doc_id(index)}
        assert got == want
    membership_by_src = {record['si']: record for record in memberships}
    for index in range(documents):
        assert membership_by_src[bench.doc_id(index)]['ti'] == f'f{index % folders:04d}'

    # Converter: contiguous ids from the base, carriers in key order, absent states kept.
    authored = bench.loader_records_from_corpus(records, first_id=900000)
    assert [entry['id'] for entry in authored] == list(range(900000, 900000 + len(records)))
    folder_entry = authored[0]
    assert folder_entry['element'] == 'Folder'
    assert folder_entry['values'][0] == {'field': {'module': 'docs', 'element': 'Folder-project'},
                                         'state': 'present', 'value': {'string': 'scope-00'}}
    link_entry = next(entry for entry in authored if entry['element'] == 'Link')
    assert link_entry['values'][1] == {'field': {'module': 'docs', 'element': 'Link-kind'},
                                       'state': 'absent'}
    assert len(link_entry['source']) == 2 and len(link_entry['target']) == 2
    assert all(set(cell) == {'string'} for cell in link_entry['source'] + link_entry['target'])

    expected = bench.expected_table_counts(documents, folders)
    assert expected['object'] == expected['graph_copy_item'] == expected['key_bucket_guard'] \
        == expected['object_key_bucket'] == documents + folders + expected_links
    assert expected['edge'] == expected_links


@pytest.mark.parametrize(
    ('scan_seconds', 'expected_pause'), [(0.001, 0.02), (0.01, 0.09), (0.1, 0.25)])
def test_root_tracker_backs_off_and_reports_a_missed_loader(
        bench, monkeypatch, scan_seconds, expected_pause):
    tracker = bench._RootTracker()
    process = SimpleNamespace(children=lambda: [])
    monkeypatch.setattr(tracker, '_psutil', SimpleNamespace(Process=lambda: process))
    monkeypatch.setattr(tracker, '_measure', lambda _: 4096)
    clock = iter([0.0, scan_seconds])
    monkeypatch.setattr(bench, 'time', SimpleNamespace(perf_counter=lambda: next(clock)))

    def stop_after_sample(pause):
        tracker._stop.set()
        assert pause == pytest.approx(expected_pause)

    monkeypatch.setattr(tracker._stop, 'wait', stop_after_sample)
    tracker._sample()
    assert tracker.samples == 1
    assert tracker.peaks()['peak_driver_bytes'] == 4096
    assert tracker.peaks()['peak_loader_bytes'] == 'unavailable'
    assert tracker.loader_pids == set()


@pytest.mark.slow  # builds the release loader binary and runs one full trial; nightly job
def test_bench_shipped_smoke(bench, loader_binary, tmp_path):
    binary, umf_root = loader_binary
    documents, folders = 25, 5
    corpus_dir = tmp_path / 'corpus'
    bench.generate_corpus(corpus_dir, documents, folders)
    records = list(bench.read_corpus(corpus_dir))

    with LocalPostgres(tmp_path / 'pg-data') as server:
        uri = server.info.connection_uri
        postmaster_pid = int((Path(server.info.data_directory) / 'postmaster.pid')
                             .read_text().splitlines()[0])
        with psycopg.connect(uri, autocommit=True) as control:
            facts = bench.server_facts(control)
            assert facts['fsync'] == 'on' and facts['synchronous_commit'] == 'on'
            assert 180006 <= facts["server_version_num"] < 190000
        name = 'bench_smoke_' + os.urandom(4).hex()
        with scratch_database(uri, name) as database:
            bench.install_catalog(database)
            plan = bench.prepare_plan(database, umf_root, binary, records)
            outcome = bench.timed_trial(database, plan, postmaster_pid=postmaster_pid)
            counts = bench.table_counts(database)

    expected = bench.expected_table_counts(documents, folders)
    assert counts == expected, (counts, expected)
    assert {table: receipt['rows'] for table, receipt in outcome['receipts'].items()} == expected
    # The loader report's row count equals the sum over all five COPY tables: every
    # logical object contributes rows to four of them (object, key_bucket_guard,
    # object_key_bucket, graph_copy_item) and every edge record to the fifth (edge),
    # so each rendered row landed in exactly one written table.
    assert outcome['loader_report']['rows'] == sum(expected.values())
    # Clock fields present and honest: total positive, phases covering it exactly.
    assert outcome['seconds'] > 0
    assert set(outcome['phases']) == {'lock_preflight_drop_first_batch_render', 'copy_stream_and_later_render',
                                      'rebuild_analyze_cleanup_commit'}
    assert sum(outcome['phases'].values()) == pytest.approx(outcome['seconds'], rel=1e-6, abs=1e-9)
    assert all(seconds >= 0 for seconds in outcome['phases'].values())
    # The persistent roots can be sampled throughout the trial. The loader can
    # exit between samples, in which case its peak is unavailable.
    roots = outcome['roots']
    assert roots['driver_pid'] == os.getpid()
    assert roots['postmaster_pid'] == postmaster_pid
    assert isinstance(roots['loader_pids'], list)
    assert roots['memory_metric'] in ('pss', 'rss')
    assert roots['samples'] > 0
    for key in ('peak_driver_bytes', 'peak_postmaster_process_bytes', 'peak_postmaster_tree_bytes'):
        assert isinstance(roots[key], int) and roots[key] > 0, (key, roots[key])
    loader_peak = roots['peak_loader_bytes']
    if loader_peak != 'unavailable':
        assert isinstance(loader_peak, int) and loader_peak > 0
        assert roots['loader_pids']
    # The tree peak is a per-sample sum across the whole postmaster tree, so it must be at
    # least as large as the largest single process sampled from that tree.
    assert roots['peak_postmaster_tree_bytes'] >= roots['peak_postmaster_process_bytes']
