#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""M1a: a measurement-only bench of the shipped bulk-load driver path.

This runner times the production path end to end -- ``truss._bulk_load_driver``'s
``load_single_transaction``, the release ``truss-bulk-loader`` binary built from this
checkout's ``loader/`` crate, and the installed copy-store catalog -- against an invented
corpus this script generates itself. The corpus generator is a faithful port of the
reference generator in ``bulk-client/main.go`` (``gen``), so the data is seeded and repeatable
without needing Go; a corpus produced by ``go run . gen`` converts identically because the
converter reads the same JSONL record fields (``s k p i t n sp si tp ti l``).

Measurement only: it never touches the Git tree except reading it, writes every artifact under
``--work`` (outside version control), and reports for each trial what it measured rather than
asserting any performance claim. Support claims need a CI test; see README.md.

Usage (Linux host; PostgreSQL 18.x through LocalPostgres' private Unix socket, never TCP):

    export CARGO_TARGET_DIR=/mnt/scratch/cargo-target/$(basename "$PWD") \\
           CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
    cargo build -j 4 --release --manifest-path loader/Cargo.toml
    python scripts/measure-bulk-load/bench-shipped.py \\
        --work /tmp/truss-bench-work --documents 25 --folders 5 --runs 1

Catalog setup: the store is installed from ``catalog/docs.umf.json`` (the four-record-type,
two-relationship model built by ``scripts/build-go-catalog.py``) through the same adoption,
prepare and accept flow the native tests use; ``bun`` must be on PATH (or set
``TRUSS_BUN_EXECUTABLE``). Catalog installation, corpus generation, the corpus-to-authored-
ABI conversion, sequence probing and the post-load count check are all outside the clock;
the clock covers exactly one ``load_single_transaction`` call -- writer lock, preflight
canary and pin probes, copy_begin, surface capture and drop, loader rendering overlapped
with draining table-grouped COPY batches, constraint/index rebuild, ANALYZE, staging cleanup
and commit. The first phase ends at the first COPY segment; the next phase includes later
batch rendering. Only encoding each request's JSON payload happens inside that call.

The timed trial is reusable (F4m entry point): :func:`prepare_plan` builds everything outside
the clock and :func:`timed_trial(connection, plan)` runs exactly the timed region, returning a
dict of phase seconds, receipts, the loader report and root observations: peak driver, loader
and postmaster-tree memory (PSS where the kernel exposes it, otherwise RSS -- the metric used
is reported; roots with no clean sample say ``unavailable`` rather than pretending zero).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
CATALOG_MODEL_PATH = SCRIPT_DIR / 'catalog' / 'docs.umf.json'
SHARDS = 24
WRITTEN_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')

# ---------------------------------------------------------------------------
# Corpus generation: a direct port of bulk-client/main.go's `gen`. Same seed
# derivation, same word list, same layout, so repeated runs produce identical
# invented data and a Go-generated corpus interchanges with this one.
# ---------------------------------------------------------------------------

MASK64 = (1 << 64) - 1
WORDS = ('anchor basin cedar dune estuary fen granite hollow inlet juniper kettle lichen '
         'marsh notch outlook peat quartz ridge slack tide upstream valley weir willow brook '
         'cairn drift ember floe gale heather knoll loch moor niche otter prow quill surf tarn '
         'venture').split()


class SplitmixRng:
    """Go's rng: splitmix64-family step, state seeded per document."""

    def __init__(self, state: int):
        self.state = state & MASK64

    def next(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & MASK64
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK64
        return (z ^ (z >> 31)) & MASK64


def _word(rng: SplitmixRng) -> str:
    return WORDS[rng.next() % len(WORDS)]


def _cap1(text: str) -> str:
    return text[:1].upper() + text[1:]


def scope(i: int) -> str:
    return f'scope-{i % 16:02d}'


def doc_id(i: int) -> str:
    return f'{i:06d}'


def make_doc(i: int) -> tuple[str, str]:
    rng = SplitmixRng(i * 0x2545F4914F6CDD1D + 1)
    did = doc_id(i)
    title = f'Field note {did}: {_word(rng)} {_word(rng)}'
    target = 2300 + (i * 61) % 1500
    parts: list[str] = []
    length = 0
    while length < target:
        header = f'## {_cap1(_word(rng))} {_cap1(_word(rng))}\n\n'
        parts.append(header)
        length += len(header)
        for _ in range(4 + rng.next() % 5):
            sentence_words = [_word(rng) for _ in range(7 + rng.next() % 6)]
            sentence = _cap1(' '.join(sentence_words)) + '. '
            parts.append(sentence)
            length += len(sentence)
            if rng.next() % 4 == 0:
                parts.append('\n\n')
                length += 2
        parts.append('\n')
        length += 1
    return title, ''.join(parts).strip()


def link_targets(i: int, documents: int) -> list[int]:
    """The deduplicated document-to-document targets of document i, minus self."""
    t1, t2 = (i + 1) % documents, (i * 7 + 3) % documents
    targets = [t1] if t2 == t1 else [t1, t2]
    return [t for t in targets if t != i]


def expected_link_records(documents: int, folders: int) -> int:
    """The link and membership records `gen` emits: two document links per document
    (deduplicated, minus self) plus one folder membership per document."""
    total = sum(len(link_targets(i, documents)) for i in range(documents))
    return total + documents  # the membership link is emitted even at folder 0


def generate_corpus(directory: Path, documents: int, folders: int) -> dict[str, int]:
    """Write the corpus JSONL files exactly as `bulk-client gen` lays them out:
    ``folders.jsonl``, sharded ``docs.N.jsonl`` and sharded ``links.N.jsonl``."""
    directory.mkdir(parents=True, exist_ok=True)

    def put(name: str, record: dict) -> None:
        with (directory / name).open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, separators=(',', ':')) + '\n')

    for stale in directory.iterdir():
        stale.unlink()

    for i in range(folders):
        put('folders.jsonl', {'s': i + 1, 'k': 'folder', 'p': scope(i),
                              'i': f'f{i:04d}', 't': f'Folder {i}'})
    lseq = 0
    for i in range(documents):
        title, note = make_doc(i)
        put(f'docs.{i % SHARDS}.jsonl',
            {'s': i + 1, 'k': 'doc', 'p': scope(i), 'i': doc_id(i), 't': title, 'n': note})
        for target in link_targets(i, documents):
            lseq += 1
            put(f'links.{lseq % SHARDS}.jsonl',
                {'s': lseq, 'k': 'links', 'p': scope(i), 'i': doc_id(i),
                 'sp': scope(i), 'si': doc_id(i),
                 'tp': scope(target), 'ti': doc_id(target), 'l': f'{i}-{target}'})
        lseq += 1
        fi = i % folders
        put(f'links.{lseq % SHARDS}.jsonl',
            {'s': lseq, 'k': 'in', 'p': scope(i), 'i': doc_id(i),
             'sp': scope(i), 'si': doc_id(i),
             'tp': scope(fi), 'ti': f'f{fi:04d}', 'l': f'm{i}'})
    return {'documents': documents, 'folders': folders, 'link_records': lseq}


def read_corpus(corpus_dir: Path):
    """Yield the corpus records in load order: folders, then documents, then links
    (endpoints before the associations that reference them). Shard file order is
    sorted, so the order does not depend on directory iteration."""
    def rows(path: Path):
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)

    yield from rows(corpus_dir / 'folders.jsonl')
    for path in sorted(corpus_dir.glob('docs.*.jsonl')):
        yield from rows(path)
    for path in sorted(corpus_dir.glob('links.*.jsonl')):
        yield from rows(path)


def corpus_named_counts(records) -> dict[str, int]:
    """Named record counts keyed by UMF record type, plus raw generator kinds."""
    named = {'Document': 0, 'Folder': 0, 'Link': 0, 'Membership': 0}
    kinds = {'doc': 0, 'folder': 0, 'links': 0, 'in': 0}
    element_of = {'doc': 'Document', 'folder': 'Folder', 'links': 'Link', 'in': 'Membership'}
    for record in records:
        kind = record['k']
        kinds[kind] += 1
        named[element_of[kind]] += 1
    return {'named': named, 'kinds': kinds}


def expected_table_counts(documents: int, folders: int) -> dict[str, int]:
    """The five table counts the corpus must produce: one object, key bucket row,
    guard row and copy item per logical record (documents, folders and association
    records alike) and one edge per association record."""
    links = expected_link_records(documents, folders)
    logical = documents + folders + links
    return {'object': logical, 'object_key_bucket': logical, 'key_bucket_guard': logical,
            'graph_copy_item': logical, 'edge': links}


# ---------------------------------------------------------------------------
# Converter: generator records to the loader's authored ABI records.
# ---------------------------------------------------------------------------

def _present(field_element: str, text: str) -> dict:
    return {'field': {'module': 'docs', 'element': field_element},
            'state': 'present', 'value': {'string': text}}


def _absent(field_element: str) -> dict:
    return {'field': {'module': 'docs', 'element': field_element}, 'state': 'absent'}


def loader_records_from_corpus(records, first_id: int) -> list[dict]:
    """Convert generator records into the loader request's record objects, assigning
    object ids contiguously from ``first_id`` in read order. Association records carry
    their relationship endpoints as source/target key-cell carriers; the Link-kind and
    Membership members follow the catalog model's admitted states."""
    out: list[dict] = []
    next_id = first_id
    for record in records:
        kind = record['k']
        if kind == 'folder':
            element = 'Folder'
            values = [_present('Folder-project', record['p']),
                      _present('Folder-id', record['i']),
                      _present('Folder-name', record['t'])]
        elif kind == 'doc':
            element = 'Document'
            values = [_present('Document-project', record['p']), _present('Document-id', record['i']),
                      _present('Document-title', record['t']), _present('Document-note', record['n'])]
        elif kind == 'links':
            element = 'Link'
            values = [_present('Link-id', record['l']), _absent('Link-kind')]
        elif kind == 'in':
            element = 'Membership'
            values = [_present('Membership-id', record['l'])]
        else:
            raise ValueError(f'unknown corpus record kind {kind!r}')
        entry = {'id': next_id, 'module': 'docs', 'element': element, 'values': values}
        next_id += 1
        if kind in ('links', 'in'):
            entry['source'] = [{'string': record['sp']}, {'string': record['si']}]
            entry['target'] = [{'string': record['tp']}, {'string': record['ti']}]
        out.append(entry)
    return out


# ---------------------------------------------------------------------------
# Server facts: verify what actually runs, never assume the shipped profile.
# ---------------------------------------------------------------------------

MIN_SUPPORTED_VERSION_NUM = 180006  # ADR-012: any PostgreSQL 18.x >= 18.6
MAX_SUPPORTED_VERSION_NUM = 190000


def server_facts(connection) -> dict:
    """Read and verify the running server's identity, durability settings and buffers.
    Raises RuntimeError when the server is outside the supported band or not durable."""
    row = connection.execute(
        "SELECT version(), current_setting('server_version_num')::int, current_setting('fsync'), "
        "current_setting('synchronous_commit'), current_setting('wal_level'), "
        "current_setting('shared_buffers'), current_setting('max_wal_size'), current_setting('io_method')"
    ).fetchone()
    version, version_num, fsync, sync_commit, wal_level, shared_buffers, max_wal_size, io_method = row
    facts = {'version': version, 'server_version_num': version_num, 'fsync': fsync,
             'synchronous_commit': sync_commit, 'wal_level': wal_level,
             'shared_buffers': shared_buffers, 'max_wal_size': max_wal_size, 'io_method': io_method}
    problems = []
    if not MIN_SUPPORTED_VERSION_NUM <= version_num < MAX_SUPPORTED_VERSION_NUM:
        problems.append(f'version {version} is outside the supported 18.6+ band (ADR-012)')
    if fsync != 'on' or sync_commit != 'on':
        problems.append(f'durability off: fsync={fsync} synchronous_commit={sync_commit}')
    if wal_level == 'minimal':
        problems.append('wal_level=minimal cannot guarantee durability')
    if problems:
        raise RuntimeError('unsupported server: ' + '; '.join(problems))
    return facts


# ---------------------------------------------------------------------------
# Scratch store: catalog installation mirroring the native test fixtures.
# ---------------------------------------------------------------------------

def install_catalog(connection, model_path: Path = CATALOG_MODEL_PATH) -> None:
    """Install the empty copy store and accept the bench catalog, the same flow the
    native fixtures run (install with key reuse allowed, then a login role granted the
    registrar role prepares and accepts through it)."""
    import os as _os
    import psycopg
    from psycopg import sql
    from truss import CatalogDocument, Ok, adopt_psycopg_host, create_reference_assembly
    from truss import CatalogRuntimeConfiguration
    from truss.catalog_runtime import _release

    model_bytes = model_path.read_bytes()
    model = json.loads(model_bytes)

    @contextmanager
    def adopted(conn):
        with conn.transaction():
            host = adopt_psycopg_host(conn, statement_timeout_ms=60000, operation_timeout_ms=60000)
            try:
                tx = host.adopt_transaction()
                assert isinstance(tx, Ok), tx
                yield create_reference_assembly(CatalogRuntimeConfiguration(), host).value, tx.value
            finally:
                host.detach()

    with adopted(connection) as (assembly, tx):
        installed = assembly.install_in_transaction(tx, key_reuse='allow')
        assert isinstance(installed, Ok), installed
        registrar_role = installed.value.registrar_role
    person = 'bench_' + uuid4().hex[:16]
    connection.execute(sql.SQL('CREATE ROLE {} LOGIN').format(sql.Identifier(person)))
    try:
        connection.execute(sql.SQL('GRANT {} TO {} WITH SET FALSE').format(
            sql.Identifier(registrar_role), sql.Identifier(person)))
        _, digest, _ = _release()
        with psycopg.connect(connection.info.dsn, user=person, autocommit=True,
                             options=f'-c statement_timeout=60000 -c truss.runtime_digest={digest}') as registrar:
            with adopted(registrar) as (assembly, tx):
                prepared = assembly.prepare_catalog(
                    (CatalogDocument(model['id'], 'bench-r1', model_bytes),),
                    bun_executable=_os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
                result = assembly.accept_in_transaction(tx, prepared, request_key='bench-model')
                assert isinstance(result, Ok) and hasattr(result.value, 'report_bytes'), result
    finally:
        connection.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(person)))


# ---------------------------------------------------------------------------
# Loader binding resolution.
# ---------------------------------------------------------------------------

PINNED_REV = re.compile(r'rev = "([0-9a-f]{7,40})"')


def pinned_revision() -> str:
    match = PINNED_REV.search((REPO_ROOT / 'loader' / 'Cargo.toml').read_text(encoding='utf-8'))
    assert match, 'loader/Cargo.toml pins no umf-core revision'
    return match.group(1)


def resolve_binary(binary: str | None = None) -> str:
    from truss._bulk_load_catalog import BulkLoadRefused
    from truss._bulk_load_process import resolve_loader_binary
    candidates = []
    if binary:
        candidates.append(binary)
    if os.environ.get('TRUSS_BULK_LOADER_BIN'):
        candidates.append(os.environ['TRUSS_BULK_LOADER_BIN'])
    target = os.environ.get('CARGO_TARGET_DIR')
    if target:
        candidates.append(str(Path(target) / 'release' / 'truss-bulk-loader'))
    for candidate in candidates:
        if Path(candidate).exists():
            return str(candidate)
    try:
        resolved = resolve_loader_binary(None)
    except BulkLoadRefused:
        resolved = None
    if resolved and Path(resolved).exists():
        return resolved
    raise SystemExit(
        'no truss-bulk-loader binary found; build it first:\n'
        '  export CARGO_TARGET_DIR=/mnt/scratch/cargo-target/$(basename "$PWD") '
        'CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4\n'
        '  cargo build -j 4 --release --manifest-path loader/Cargo.toml\n'
        'or pass --loader-bin / set TRUSS_BULK_LOADER_BIN.')


def _git_head(root: Path) -> str | None:
    try:
        done = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                              capture_output=True, text=True, timeout=10)
        return done.stdout.strip() if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def resolve_umf_root(explicit: str | None = None) -> str:
    """Find a UMF checkout whose HEAD matches the loader's pinned revision. Explicit path
    wins; otherwise probe TRUSS_BULK_LOADER_UMF_ROOT and the sibling workspaces layout,
    accepting git worktrees (whose .git is a file)."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get('TRUSS_BULK_LOADER_UMF_ROOT')
    if env:
        candidates.append(Path(env))
    workspace = REPO_ROOT.parent.parent  # .../workspaces
    candidates += sorted(workspace.glob('umf')) + sorted(workspace.glob('umf/*'))
    pinned = pinned_revision()
    checked: list[tuple[Path, bool]] = []
    for candidate in candidates:
        if not (candidate / 'spec' / 'core' / 'schema.json').exists():
            continue
        head = _git_head(candidate)
        checked.append((candidate, head == pinned))
    if explicit:
        root = Path(explicit)
        head = _git_head(root)
        if head is not None and head != pinned:
            print(f'warning: {root} is at {head}, but loader/Cargo.toml pins {pinned}', file=sys.stderr)
        return str(root)
    matching = [str(root) for root, ok in checked if ok]
    if len(matching) == 1:
        return matching[0]
    seen = ', '.join(str(root) for root, _ in checked) or 'none found'
    raise SystemExit(
        f'cannot pick a UMF root ({len(matching)} match the pinned revision); '
        f'checked: {seen}. Pass --umf-root pointing at a checkout of {pinned}.')


# ---------------------------------------------------------------------------
# Plan preparation (outside the clock) and the timed trial (the F4m entry point).
# ---------------------------------------------------------------------------

class _PreparedPlan:
    """Everything the timed region needs, already prepared outside the clock: the authored
    ABI records (only each request's JSON payload encoding happens inside the call), the
    stored source documents, and the loader context with probed id bases."""

    def __init__(self, umf_root: str, binary: str, records: list[dict], sources: dict,
                 context: dict, records_count: int):
        self.umf_root = umf_root
        self.binary = binary
        self.records = records
        self.sources = sources
        self.context = context
        self.records_count = records_count


def prepare_plan(connection, umf_root: str, binary: str, records) -> _PreparedPlan:
    """Probe both allocation sequences, read the installed catalog and stored documents,
    and derive the loader context. All of this happens before the clock starts."""
    from truss._bulk_load_catalog import loader_context, read_bulk_catalog

    id_base = connection.execute("SELECT nextval('truss.id_seq')").fetchone()[0]
    bucket_base = connection.execute("SELECT nextval('truss.key_storage_row_seq')").fetchone()[0]
    authored = loader_records_from_corpus(records, first_id=id_base + 1)
    edge_id_base = id_base + len(authored) + 1  # edges draw past every object id
    with connection.cursor() as cursor:
        catalog = read_bulk_catalog(cursor)
        context = loader_context(cursor, catalog, pinned_revision())
        sources = {doc_id: text for doc_id, text in connection.execute(
            'SELECT DISTINCT ON (doc_id) doc_id, document FROM truss.schema_doc '
            'ORDER BY doc_id, rev DESC')}
    context['bucket_id_base'] = bucket_base + 1
    context['edge_id_base'] = edge_id_base
    return _PreparedPlan(umf_root, binary, authored, sources, context, len(authored))


class _RootTracker:
    """Sample the roots around the timed region: this driver process, the loader spawns
    (direct children of the driver) and the postmaster tree. Memory is PSS where the
    kernel exposes it and RSS otherwise; the metric actually sampled is reported, and a
    root that never got a clean sample stays ``'unavailable'`` instead of a fake zero.
    The postmaster-tree peaks are per-sample sums across the whole tree (postmaster plus
    every descendant), which is what attributes shared pages proportionally; alongside
    them the largest single process in the tree is tracked so a test can check the sum
    really is a sum. Best effort by design: short-lived processes between samples can be
    missed."""

    SAMPLE_INTERVAL = 0.02  # minimum pause in seconds
    SAMPLE_DUTY_CYCLE = 0.1

    def __init__(self, postmaster_pid: int | None = None):
        import psutil
        self._psutil = psutil
        self.loader_pids: set[int] = set()
        self._peaks = {'driver': None, 'loader': None,
                       'postmaster_process': None, 'postmaster_tree': None}
        self.metric: str | None = None  # 'pss' or 'rss', whichever the samples used
        self.samples = 0
        self.sample_errors = 0
        self.postmaster_pid = postmaster_pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _measure(self, proc):
        """One metric for every sample, decided on the first: PSS where the kernel
        exposes it (a PSS sum attributes shared pages proportionally; an RSS sum would
        count them once per process), otherwise plain RSS."""
        psutil = self._psutil
        if self.metric is None:
            try:
                pss = getattr(proc.memory_full_info(), 'pss', None)
                self.metric = 'pss' if pss is not None else 'rss'
            except psutil.Error:
                self.metric = 'rss'
        if self.metric == 'pss':
            return int(proc.memory_full_info().pss)
        return proc.memory_info().rss

    def _observe(self, name: str, proc) -> None:
        value = self._measure(proc)
        peak = self._peaks[name]
        self._peaks[name] = value if peak is None else max(peak, value)

    def _sample(self) -> None:
        psutil = self._psutil
        me = psutil.Process()
        while not self._stop.is_set():
            sample_started = time.perf_counter()
            try:
                self._observe('driver', me)
                for child in me.children():
                    try:
                        cmdline = child.cmdline()
                    except psutil.Error:
                        continue
                    if any('truss-bulk-loader' in arg for arg in cmdline):
                        self.loader_pids.add(child.pid)
                        self._observe('loader', child)
                if self.postmaster_pid:
                    tree = psutil.Process(self.postmaster_pid)
                    total, measured = 0, False
                    for member in [tree, *tree.children(recursive=True)]:
                        try:
                            value = self._measure(member)
                        except psutil.Error:
                            self.sample_errors += 1
                            continue
                        measured = True
                        total += value
                        peak = self._peaks['postmaster_process']
                        self._peaks['postmaster_process'] = \
                            value if peak is None else max(peak, value)
                    if measured:
                        tree_peak = self._peaks['postmaster_tree']
                        self._peaks['postmaster_tree'] = \
                            total if tree_peak is None else max(tree_peak, total)
                self.samples += 1
            except psutil.Error:
                self.sample_errors += 1
            # PSS scans can dominate a large load when the benchmark polls constantly.
            sample_seconds = time.perf_counter() - sample_started
            pause = sample_seconds / self.SAMPLE_DUTY_CYCLE - sample_seconds
            self._stop.wait(max(self.SAMPLE_INTERVAL, pause))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop sampling and join the thread; called after the clock stops."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def peaks(self) -> dict:
        def resolved(name: str):
            return self._peaks[name] if self._peaks[name] is not None else 'unavailable'
        return {'peak_driver_bytes': resolved('driver'),
                'peak_loader_bytes': resolved('loader'),
                'peak_postmaster_process_bytes': resolved('postmaster_process'),
                'peak_postmaster_tree_bytes': resolved('postmaster_tree')}


def timed_trial(connection, plan: _PreparedPlan, postmaster_pid: int | None = None) -> dict:
    """The timed region: exactly one ``load_single_transaction`` call, fully prepared
    beforehand (bindings built, sampler started before the clock; the clock stops the
    instant the call returns, before joining the sampler). Returns the phase seconds,
    the driver's per-table receipts, the loader report and the root observations.

    Phase names follow where work actually lands: the first phase carries lock,
    preflight, surface drop and rendering through the first batch's first segment;
    the second overlaps COPY draining with rendering later batches; the third is the
    rebuild tail.
    This is the callable F4m reuses; keep everything expensive outside it."""
    from truss._bulk_load_catalog import LoaderBinding
    from truss._bulk_load_driver import load_single_transaction
    from truss._bulk_load_process import LoaderRun, loader_request

    marks: dict[str, float] = {}
    runs: list = []

    class SegmentStream:
        """Wraps the loader run to mark first/last segment while keeping the driver's
        ``getattr(segments, 'report')`` contract intact."""

        def __init__(self, run):
            self._run = run

        @property
        def report(self):
            return self._run.report

        def __iter__(self):
            for segment in self._run:
                marks.setdefault('first_segment', time.perf_counter())
                yield segment
            marks['last_segment'] = time.perf_counter()

    def segments_of(xid: str):
        run = LoaderRun(loader_request(plan.umf_root, plan.context, plan.sources, xid,
                                       plan.records), binary=plan.binary)
        runs.append(run)
        return SegmentStream(run)

    binding = LoaderBinding(umf_root=plan.umf_root, context=plan.context, binary=plan.binary)
    tracker = _RootTracker(postmaster_pid=postmaster_pid)
    tracker.start()
    started = time.perf_counter()
    try:
        report = load_single_transaction(connection, segments_of, loader=binding)
        finished = time.perf_counter()
    finally:
        tracker.stop()  # joined even when the load raises; the clock already stopped

    first = marks.get('first_segment', started)
    last = marks.get('last_segment', finished)
    phases = {'lock_preflight_drop_first_batch_render': first - started,
              'copy_stream_and_later_render': last - first,
              'rebuild_analyze_cleanup_commit': finished - last}
    loader_report = runs[0].report if runs else None
    return {'seconds': finished - started, 'phases': phases,
            'receipts': {table: {'rows': receipt.rows, 'nbytes': receipt.nbytes}
                         for table, receipt in report.receipts.items()},
            'loader_report': ({'rows': loader_report.rows,
                               'id_high_water': loader_report.id_high_water,
                               'key_storage_high_water': loader_report.key_storage_high_water,
                               'umf_rev': loader_report.umf_rev}
                              if loader_report is not None else None),
            'xid': report.xid,
            'roots': {'driver_pid': os.getpid(), 'postmaster_pid': postmaster_pid,
                      'loader_pids': sorted(tracker.loader_pids),
                      'memory_metric': tracker.metric,
                      'samples': tracker.samples, 'sample_errors': tracker.sample_errors,
                      **tracker.peaks()}}


# ---------------------------------------------------------------------------
# Counts check after the clock.
# ---------------------------------------------------------------------------

def table_counts(connection) -> dict[str, int]:
    return {table: connection.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0]
            for table in WRITTEN_TABLES}


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------

def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog='bench-shipped.py',
        description=__doc__.splitlines()[0],
        epilog=(
            'Catalog setup: each run installs the empty copy store and accepts '
            'scripts/measure-bulk-load/catalog/docs.umf.json (built by '
            'scripts/build-go-catalog.py) via the same adoption/prepare/accept flow as the '
            'native tests; bun must be on PATH (TRUSS_BUN_EXECUTABLE overrides). The corpus '
            'is generated here unless --corpus-dir points at one made by '
            '`(cd scripts/measure-bulk-load/bulk-client && TRUSS_BATCH_SCALE=1 go run . gen '
            '-dir DIR -docs N -folders M)`; both forms convert identically.\n\n'
            'Build the loader first:\n'
            '  export CARGO_TARGET_DIR=/mnt/scratch/cargo-target/$(basename "$PWD") '
            'CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4\n'
            '  cargo build -j 4 --release --manifest-path loader/Cargo.toml'))
    parser.add_argument('--work', required=True, type=Path,
                        help='scratch work directory (outside the repo): corpus, PG data, results')
    parser.add_argument('--documents', default=100000, type=int, help='document records (default 100000)')
    parser.add_argument('--folders', default=500, type=int, help='folder records (default 500)')
    parser.add_argument('--runs', default=3, type=int, help='timed trials per invocation (default 3)')
    parser.add_argument('--corpus-dir', type=Path, default=None,
                        help='existing corpus directory (default: WORK/corpus-documents-N-folders-M)')
    parser.add_argument('--umf-root', default=None, help='UMF checkout pinned by loader/Cargo.toml')
    parser.add_argument('--loader-bin', default=None,
                        help='truss-bulk-loader binary (default: $TRUSS_BULK_LOADER_BIN, '
                             '$CARGO_TARGET_DIR/release or loader/target/release)')
    parser.add_argument('--catalog', default=CATALOG_MODEL_PATH, type=Path,
                        help='UMF catalog model to install (default: catalog/docs.umf.json)')
    parser.add_argument('--keep', action='store_true', help='keep the scratch PG data directory')
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    args.work.mkdir(parents=True, exist_ok=True)
    from psycopg import sql
    import psycopg
    from truss import LocalPostgres

    binary = resolve_binary(args.loader_bin)
    umf_root = resolve_umf_root(args.umf_root)
    corpus_dir = args.corpus_dir or args.work / f'corpus-documents-{args.documents}-folders-{args.folders}'
    if not corpus_dir.exists():
        print(f'generating corpus at {corpus_dir} (seeded; repeatable)', flush=True)
        stats = generate_corpus(corpus_dir, args.documents, args.folders)
        print(f"  gen documents={stats['documents']} folders={stats['folders']} "
              f"link_records={stats['link_records']}", flush=True)
    records = list(read_corpus(corpus_dir))
    named = corpus_named_counts(records)
    expected = expected_table_counts(args.documents, args.folders)
    if named['kinds']['doc'] != args.documents or named['kinds']['folder'] != args.folders:
        raise SystemExit(f'corpus at {corpus_dir} does not match --documents/--folders: {named}')
    if named['kinds']['links'] + named['kinds']['in'] != expected['edge']:
        raise SystemExit(f'corpus link count differs from the expected formula: {named}')

    print(f'bench shipped-driver  documents={args.documents} folders={args.folders} '
          f'runs={args.runs}', flush=True)
    print(f'loader={binary}\numf_root={umf_root}\ncatalog={args.catalog}', flush=True)

    with LocalPostgres(args.work / 'pg-data') as server:
        uri = server.info.connection_uri
        data_directory = Path(server.info.data_directory)
        postmaster_pid_file = data_directory / 'postmaster.pid'
        with psycopg.connect(uri, autocommit=True) as control:
            facts = server_facts(control)
            print('server: ' + '  '.join(f'{key}={facts[key]}' for key in
                  ('version', 'shared_buffers', 'max_wal_size', 'fsync', 'synchronous_commit',
                   'wal_level', 'io_method')), flush=True)
            results = []
            all_match = True
            for run_index in range(args.runs):
                dbname = f'bench_{run_index}_{uuid4().hex[:8]}'
                control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(dbname)))
                try:
                    with psycopg.connect(uri, dbname=dbname, autocommit=True,
                                         options='-c statement_timeout=60000') as install_conn:
                        print(f'run {run_index + 1}: installing catalog ...', flush=True)
                        install_catalog(install_conn, args.catalog)
                        plan = prepare_plan(install_conn, umf_root, binary, records)
                    with psycopg.connect(uri, dbname=dbname, autocommit=True) as load_conn:
                        postmaster_pid = int(postmaster_pid_file.read_text().splitlines()[0]) \
                            if postmaster_pid_file.exists() else None
                        outcome = timed_trial(load_conn, plan, postmaster_pid=postmaster_pid)
                        counts = table_counts(load_conn)
                    ok = counts == expected
                    print(f'  load {outcome["seconds"]:.3f}s   ' + '  '.join(
                        f'{name} {seconds:.3f}s' for name, seconds in outcome['phases'].items()),
                        flush=True)
                    print(f'  counts {"OK" if ok else "MISMATCH"}: ' +
                          '  '.join(f'{table}={counts[table]} (expected {expected[table]})'
                                    for table in WRITTEN_TABLES), flush=True)
                    results.append({'run': run_index + 1, **outcome, 'db_counts': counts,
                                    'expected_counts': expected, 'counts_match': ok})
                    if not ok:
                        all_match = False
                        break
                finally:
                    control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(
                        sql.Identifier(dbname)))
    stamp = time.strftime('%Y%m%d-%H%M%S')
    results_path = args.work / f'bench-results-{stamp}-documents-{args.documents}-folders-{args.folders}.json'
    results_path.write_text(json.dumps({'server': facts, 'corpus': str(corpus_dir),
                                        'named_counts': named, 'all_counts_match': all_match,
                                        'results': results}, indent=1) + '\n',
                            encoding='utf-8')
    print(f'results written to {results_path}', flush=True)
    return 0 if all_match else 1


if __name__ == '__main__':
    sys.exit(main())
