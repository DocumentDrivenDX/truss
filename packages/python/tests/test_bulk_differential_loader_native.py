# SPDX-License-Identifier: MIT OR Apache-2.0
"""S1b acceptance gate, record path (ADR-014 Part A): every S1a corpus record
through the ``truss-bulk-loader`` binary against ``person_graph_apply_batch``.

The value gate compares evaluators case by case; this gate compares stores. Each
records.jsonl instance goes through the real loader binary in its own installed
database and through ApplyBatch separately. Every measured outcome of both sides is
pinned per record (:data:`PINNED_LOADER_OUTCOMES`), so a flipped verdict, a changed
refusal code or detail, a record that starts loading, or a record ApplyBatch stops
accepting fails here -- the divergence table stays a measurement, never a guess.
For the records both paths accept, the loader-loaded store and a freshly applied
store must agree row for row on the content projections: object props, key bucket
guards, key buckets and copy-store items, keyed only by content columns.
Per-installation columns (namespace epochs, xids, object ids) differ by
construction and are deliberately not compared.

Prerequisites follow the value gate: cargo plus a UMF checkout
(``TRUSS_BULK_DIFF_UMF_REPO``) whose resources supply the runtime evaluation; when
the checkout is a git work tree its HEAD must be the pinned revision, so neither
path can silently measure unqualified resources. Missing prerequisites fail unless
``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out; CI runs this gate in full.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from truss import LocalPostgres, ModuleAccessGrant, Ok

from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_driver import load_single_transaction
from truss._bulk_load_process import LoaderRun, loader_request

from test_bulk_differential_gate_native import differential_prerequisites
from test_bulk_load_process_native import WRITTEN, catalog_context
import test_graph_copy_store_native as store

FIXTURES = Path(__file__).parent / 'fixtures' / 'bulk-differential'
CATALOG = json.loads((FIXTURES / 'catalog.json').read_text())
RECORDS = [json.loads(line) for line in (FIXTURES / 'records.jsonl').read_text().splitlines() if line.strip()]
PINNED_REV = re.compile(r'rev = "([0-9a-f]{7,40})"')

ONE_ROW_EACH = {'object': 1, 'key_bucket_guard': 1, 'object_key_bucket': 1, 'graph_copy_item': 1}
# Measured per-record outcomes (probe-verified, not guessed): the loader loads only
# scalar-carrier records; temporal cells die in UMF record evaluation and collection
# carriers hit LOADER_CELL_FAMILY_UNSUPPORTED, while ApplyBatch accepts all nine.
PINNED_LOADER_OUTCOMES = {
    'rec_num_alpha': ('loaded', ONE_ROW_EACH),
    'rec_num_boundary': ('loaded', ONE_ROW_EACH),
    'rec_bool_true': ('loaded', ONE_ROW_EACH),
    'rec_bool_false': ('loaded', ONE_ROW_EACH),
    'rec_cell_full': ('refused', 'LOADER_RECORD_REFUSED', 'the UMF evaluator rejected the record'),
    'rec_cell_explicit_nulls': ('refused', 'LOADER_CELL_FAMILY_UNSUPPORTED', 'array'),
    'rec_cell_minimal': ('refused', 'LOADER_CELL_FAMILY_UNSUPPORTED', 'array'),
    'rec_tbin_alpha': ('refused', 'LOADER_RECORD_REFUSED', 'the UMF evaluator rejected the record'),
    'rec_tbin_beta': ('refused', 'LOADER_RECORD_REFUSED', 'the UMF evaluator rejected the record'),
}
REFUSED_BY_LOADER = frozenset(cid for cid, outcome in PINNED_LOADER_OUTCOMES.items() if outcome[0] == 'refused')
BOTH_ACCEPTED = ('rec_num_alpha', 'rec_num_boundary', 'rec_bool_true', 'rec_bool_false')


@pytest.fixture(scope='module')
def cluster():
    """One private cluster hosting every database this gate installs."""
    root = Path(tempfile.mkdtemp(prefix='truss-s1b-loader-'))
    runtime = LocalPostgres(root / 'data')
    runtime.__enter__()
    try:
        yield runtime.info.connection_uri
    finally:
        runtime.__exit__(None, None, None)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope='module')
def loader_env():
    """The release binary built from this checkout, plus the qualified UMF root."""
    umf_repo, _script = differential_prerequisites('the S1b record-path gate')
    repo_root = Path(__file__).resolve().parents[3]
    match = PINNED_REV.search((repo_root / 'loader' / 'Cargo.toml').read_text(encoding='utf-8'))
    assert match, 'loader/Cargo.toml pins no umf-core revision'
    head = subprocess.run(['git', '-C', str(umf_repo), 'rev-parse', 'HEAD'], capture_output=True, text=True)
    if head.returncode == 0:
        assert head.stdout.strip() == match.group(1), (
            f'the umf checkout {umf_repo} is at {head.stdout.strip()}, not the pinned '
            f'{match.group(1)}; the loader would evaluate against unqualified resources')
    build = subprocess.run(['cargo', 'build', '--release'], cwd=repo_root / 'loader',
                           capture_output=True, text=True)
    assert build.returncode == 0, f'cargo build failed:\n{build.stderr[-2000:]}'
    target = Path(os.environ.get('CARGO_TARGET_DIR', 'target'))
    return {'binary': str(repo_root / 'loader' / target / 'release' / 'truss-bulk-loader'),
            'umf_root': str(umf_repo), 'commit': match.group(1)}


def provision(uri, name):
    """A freshly installed database holding the bulkdiff catalog and the four
    module-access roles; returns the owner connection and the role map."""
    with psycopg.connect(uri, autocommit=True) as control:
        control.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
    connection = psycopg.connect(uri, dbname=name, autocommit=True, options='-c statement_timeout=10000')
    installed = store.install(connection, key_reuse='allow')
    with store.login(connection, installed.registrar_role) as registrar:
        result, native_error = store.accept(registrar, CATALOG)
        assert isinstance(result, Ok), (result, str(native_error))
    roles = {suffix: name + '_' + suffix for suffix in ('bdiff_r', 'bdiff_w', 'items_r', 'items_w')}
    for role in roles.values():
        connection.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
    with store.adopted(connection) as (assembly, tx):
        result = assembly.configure_module_access_in_transaction(
            tx, (ModuleAccessGrant('bulkdiff', 'bdiff', roles['bdiff_r'], roles['bdiff_w']),
                 ModuleAccessGrant('bulkdiff', 'bdiff_items', roles['items_r'], roles['items_w'])))
        assert isinstance(result, Ok) and not hasattr(result.value, 'errors'), result
    return connection, roles


def drop_database(uri, name):
    with psycopg.connect(uri, autocommit=True) as control:
        control.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(name)))


def literal(cell):
    """Mirror scripts/bulk-diff-evaluator literal(): truss cell -> UMF value carrier."""
    kind = cell['kind']
    if kind == 'null':
        return None
    if kind == 'boolean':
        return {'boolean': cell['value']}
    if kind in ('string', 'integer', 'decimal', 'date', 'time', 'timestamp'):
        key = {'integer': 'integerToken', 'decimal': 'decimalToken'}.get(kind, kind)
        return {key: cell['text']}
    if kind == 'binary':
        return {'binaryHex': base64.b64decode(cell['text']).hex()}
    if kind == 'sequence':
        return {'array': [literal(item) for item in cell['items']]}
    if kind == 'map':
        return {'map': {entry['key']: literal(entry['value']) for entry in cell['entries']}}
    raise AssertionError(kind)


def wire_record(record, record_id):
    values = [{'field': {'module': 'bdiff', 'element': f"{record['type']}-{name}"},
               'state': 'present', 'value': literal(cell)}
              for name, cell in record['values'].items()]
    return {'id': record_id, 'module': 'bdiff', 'element': record['type'], 'values': values}


def apply_node(record):
    element_type = next(el for m in CATALOG['modules'] for el in m['elements'] if el['id'] == record['type'])
    names = [field['element'].rsplit('-', 1)[1] for field in element_type['keys'][0]['fields']]
    key_props = set(names)
    return {'type': ['bulkdiff', 'bdiff', record['type']],
            'key': [record['values'][name] for name in names],
            'values': {name: cell for name, cell in record['values'].items() if name not in key_props}}


def apply_batch(connection, roles, records):
    body = json.dumps({'interfaceVersion': 'truss-graph-apply-batch/0.1.0',
                       'putNodes': [apply_node(record) for record in records],
                       'putLinks': [], 'deleteNodes': [], 'deleteLinks': []},
                      ensure_ascii=False, separators=(',', ':')).encode()
    with store.login(connection, roles['bdiff_w'], roles['items_r']) as person:
        return json.loads(person.execute('SELECT truss.person_graph_apply_batch(%s,%s,%s)',
                                         (body, *store.release_args()), prepare=False).fetchone()[0])


def load_records(connection, env, records):
    id_base = connection.execute("SELECT nextval('truss.id_seq')").fetchone()[0]
    bucket_base = connection.execute("SELECT nextval('truss.key_storage_row_seq')").fetchone()[0]
    context = catalog_context(connection, env['commit'])
    context['bucket_id_base'] = bucket_base + 1
    context['edge_id_base'] = id_base
    sources = {doc_id: text for doc_id, text in connection.execute(
        'SELECT DISTINCT ON (doc_id) doc_id, document FROM truss.schema_doc ORDER BY doc_id, rev DESC')}

    def segments(xid):
        return LoaderRun(loader_request(env['umf_root'], context, sources, xid,
                                        [wire_record(record, id_base + offset)
                                         for offset, record in enumerate(records, 1)]),
                         binary=env['binary'])

    return load_single_transaction(connection, segments).receipts


def dump_rows(connection):
    """The content projections only: no namespace epoch, xid or object id."""
    return {
        'objects': connection.execute(
            'SELECT t.element, o.props::text FROM truss.object o JOIN truss.type_def t USING(type_id) ORDER BY 1,2').fetchall(),
        'guard_keys': connection.execute(
            "SELECT encode(key_sha256,'hex'), generation FROM truss.key_bucket_guard ORDER BY 1,2").fetchall(),
        'bucket_keys': connection.execute(
            'SELECT t.element, b.key_num, encode(b.key_bytes,\'hex\') FROM truss.object_key_bucket b '
            'JOIN truss.type_def t ON t.type_id=b.type_id ORDER BY 1,2').fetchall(),
        'items': connection.execute(
            'SELECT i.kind, t.element, encode(i.key_bytes,\'hex\'), i.live, i.version, i.item '
            'FROM truss.graph_copy_item i JOIN truss.type_def t ON t.type_id=i.type_id ORDER BY 1,2').fetchall(),
    }


@pytest.mark.parametrize('record', RECORDS, ids=[record['id'] for record in RECORDS])
def test_loader_binary_outcome_is_pinned_per_record(cluster, loader_env, record):
    name = 'g3_loader_' + uuid.uuid4().hex[:16]
    connection, _roles = provision(cluster, name)
    try:
        try:
            receipts = load_records(connection, loader_env, [record])
            measured = ('loaded', {table: receipt.rows for table, receipt in receipts.items()})
        except BulkLoadRefused as refused:
            # A refusal rolls the transaction back to the empty graph; nothing half-written survives.
            for table in WRITTEN:
                assert connection.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0] == 0
            assert connection.execute('SELECT writing FROM truss.graph_copy_state').fetchone()[0] is False
            measured = ('refused', refused.reason, refused.detail)
        expected = PINNED_LOADER_OUTCOMES[record['id']]
        assert measured == expected, f"{record['id']}: loader drifted from {expected} to {measured}"
    finally:
        connection.close()
        drop_database(cluster, name)


def test_apply_batch_accepts_every_record_and_keeps_the_divergence(cluster):
    name = 'g3_apply_' + uuid.uuid4().hex[:16]
    connection, roles = provision(cluster, name)
    try:
        accepted = set()
        for record in RECORDS:
            outcome = apply_batch(connection, roles, [record])
            assert outcome['outcome'] == 'applied' and outcome['created'] == '1' and outcome['unchanged'] == '0', \
                (record['id'], outcome)
            accepted.add(record['id'])
        # The recorded divergences must still diverge: every record the loader refuses
        # is one ApplyBatch accepts. A loader that starts loading one fails its pin;
        # an ApplyBatch that drops one fails here instead of going stale silently.
        assert REFUSED_BY_LOADER <= accepted, sorted(REFUSED_BY_LOADER - accepted)
    finally:
        connection.close()
        drop_database(cluster, name)


def test_both_accepted_records_agree_row_for_row(cluster, loader_env):
    shared = [record for record in RECORDS if record['id'] in BOTH_ACCEPTED]
    assert len(shared) == len(BOTH_ACCEPTED) == 4
    loader_name = 'g3_loader_batch_' + uuid.uuid4().hex[:16]
    apply_name = 'g3_apply_batch_' + uuid.uuid4().hex[:16]
    loader_store, _loader_roles = provision(cluster, loader_name)
    apply_store, apply_roles = provision(cluster, apply_name)
    try:
        receipts = load_records(loader_store, loader_env, shared)
        assert {table: receipt.rows for table, receipt in receipts.items()} == {
            'object': 4, 'key_bucket_guard': 4, 'object_key_bucket': 4, 'graph_copy_item': 4}
        outcome = apply_batch(apply_store, apply_roles, shared)
        assert outcome['outcome'] == 'applied' and outcome['created'] == '4' and outcome['unchanged'] == '0', outcome
        loader_rows, apply_rows = dump_rows(loader_store), dump_rows(apply_store)
        # Content equality is order-free: the SQL ORDER BY leaves ties (same type
        # element and key_num), so canonicalise through sorted representations.
        def canonical(rows):
            return sorted(repr(row) for row in rows)

        for section in ('objects', 'guard_keys', 'bucket_keys', 'items'):
            assert len(loader_rows[section]) == len(apply_rows[section]) == 4, section
            loader_canonical, apply_canonical = canonical(loader_rows[section]), canonical(apply_rows[section])
            assert loader_canonical == apply_canonical, (
                f'{section} rows differ between the loader store and the applied store:\n'
                f'loader-only: {[row for row in loader_canonical if row not in apply_canonical][:2]}\n'
                f'apply-only: {[row for row in apply_canonical if row not in loader_canonical][:2]}')
    finally:
        loader_store.close()
        apply_store.close()
        drop_database(cluster, loader_name)
        drop_database(cluster, apply_name)
