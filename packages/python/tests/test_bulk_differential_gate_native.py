# SPDX-License-Identifier: MIT OR Apache-2.0
"""S1b acceptance gate (ADR-014 Part A): UMF's record-value evaluator against the
installed PL/pgSQL (``truss.runtime_graph_batch_values``) on every S1a corpus case.

Both evaluators receive the same complete record: the case's probed cell plus
deterministic filler cells for every required member the case does not probe (empty
string, empty sequence, empty map), so each implementation measures the probed value
family instead of short-circuiting on absent required members. PL/pgSQL is invoked with
an empty key-props array: this gate compares value validity only; key derivation itself
belongs to ApplyBatch (ADR-014) and is outside this slice. Cells the Truss wire parser
refuses (duplicate map keys) never reach either evaluator and are recorded as
wire-level refusals on both paths, per the corpus README.

Measured divergences between the two implementations are recorded below, not guessed;
a new divergence fails the gate until its cause is understood and documented here. Every
recorded divergence additionally pins the measured verdict *and* error carrier of both
sides (``PINNED_DIVERGENCE_OUTCOMES``), so a flipped verdict or a changed error fails the
gate even while the two sides still disagree; keyed negative tests prove that drift is
caught. The gate requires cargo and a UMF checkout (``TRUSS_BULK_DIFF_UMF_REPO``,
defaulting to the sibling ``umf``): the evaluator compiles from the pinned git revision,
while the checkout supplies the runtime spec resources. Missing prerequisites fail the
gate instead of skipping silently -- a skipped gate on CI leaves ADR-014 Part A
unqualified -- unless ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` opts out deliberately; the CI
``bulk-differential`` job runs both differential gates against cargo's checkout of the
pinned revision.
"""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import psycopg
import pytest

from truss import (CatalogDocument, CatalogRuntimeConfiguration, LocalPostgres, Ok,
                   adopt_psycopg_host, create_reference_assembly, prepare_catalog)
from truss._import_runtime import _cell

FIXTURES = Path(__file__).parent / 'fixtures' / 'bulk-differential'
CATALOG_BYTES = (FIXTURES / 'catalog.json').read_bytes()
CATALOG = json.loads(CATALOG_BYTES)
CASE_LINES = [line for line in (FIXTURES / 'cases.jsonl').read_text().splitlines() if line.strip()]
CASES = [json.loads(line) for line in CASE_LINES]
RECORD = 'CellSample'
MODULE = next(m['id'] for m in CATALOG['modules']
              if any(el.get('id') == RECORD for el in m['elements']))

# Divergences measured by this gate, with their measured cause (corpus README probe
# semantics: measure both sides and record, do not guess). An entry that stops
# diverging also fails the gate, so stale records cannot accumulate.
RECORDED_DIVERGENCES = {
    'str_nul': 'PostgreSQL text cannot carry U+0000 (the jsonb conversion refuses the '
               'cell), while UMF\'s string family accepts it; the loader refuses such rows '
               'before any storage work (README LOADER_NUL_REFUSED).',
    'ts_zulu': 'UMF record-value refinements for the temporal domain are undefined upstream '
               '(domain-policy refinements error); PL/pgSQL validates generic temporal text. '
               'Upstream gap, reported rather than papered over.',
    'ts_offset_fraction': 'See ts_zulu: same undefined temporal refinement semantics.',
    'date_plain': 'See ts_zulu: same undefined temporal refinement semantics.',
    'date_leap': 'See ts_zulu: same undefined temporal refinement semantics.',
}


def _temporal_refusal(element):
    """The measured UMF refusal shared by every temporal-domain case."""
    return ('refused', (f'CORE_SCHEMA_PROPERTIES@/members/bdiff/CellSample-{element} '
                        'Value/default semantics for float/temporal domain are not defined',))


# Verdict and error carrier pinned per side for every recorded divergence, measured against
# the pinned evaluator build and the installed PL/pgSQL. Drift on either side (a flipped
# verdict or a changed error, disagreement remaining) fails the gate through
# ``outcome_problems``; the keyed negative test below proves exactly that.
PINNED_DIVERGENCE_OUTCOMES = {
    'str_nul': {'umf': ('valid', ()),
                'plpgsql': ('refused', ('storage-error: unsupported Unicode escape sequence',))},
    'ts_zulu': {'umf': _temporal_refusal('t_instant'), 'plpgsql': ('valid', ())},
    'ts_offset_fraction': {'umf': _temporal_refusal('t_instant'), 'plpgsql': ('valid', ())},
    'date_plain': {'umf': _temporal_refusal('t_day'), 'plpgsql': ('valid', ())},
    'date_leap': {'umf': _temporal_refusal('t_day'), 'plpgsql': ('valid', ())},
}

FIELDS = {el['id']: el for m in CATALOG['modules'] for el in m['elements'] if el.get('kind') == 'field'}
MEMBERS = [mem['element'] for m in CATALOG['modules'] for el in m['elements']
           if el.get('kind') == 'record' and el['id'] == RECORD for mem in el.get('members', [])]


def differential_prerequisites(label):
    """Shared S1b prerequisite check for the differential gates (value and record path).

    Returns ``(umf_repo, script_dir)``. Missing cargo or checkout fails the gate rather
    than skipping silently: the gates back an acceptance claim, so a deliberate opt-out
    requires ``TRUSS_ALLOW_SKIP_DIFFERENTIAL=1`` (CI sets neither and runs them fully).
    """
    repo_root = Path(__file__).resolve().parents[3]
    umf_repo = Path(os.environ.get('TRUSS_BULK_DIFF_UMF_REPO', repo_root.parents[1] / 'umf'))
    missing = []
    if shutil.which('cargo') is None:
        missing.append('cargo is not installed')
    if not (umf_repo / 'spec' / 'core' / 'schema.json').is_file():
        missing.append(f'the umf checkout {umf_repo} (set TRUSS_BULK_DIFF_UMF_REPO)')
    if missing:
        reason = f'{label} needs ' + ' and '.join(missing)
        if os.environ.get('TRUSS_ALLOW_SKIP_DIFFERENTIAL') != '1':
            pytest.fail(reason + '; set TRUSS_ALLOW_SKIP_DIFFERENTIAL=1 to skip deliberately')
        pytest.skip(reason)
    return umf_repo, repo_root / 'scripts' / 'bulk-diff-evaluator'


def filler(member_id):
    """Deterministic cell for a required member the case does not probe."""
    el = FIELDS[member_id]
    if el.get('nullability') != 'required':
        return None
    card = el.get('cardinality')
    if card == 'array':
        return {'kind': 'sequence', 'items': []}
    if card == 'map':
        return {'kind': 'map', 'entries': []}
    scalar = el.get('scalarType')
    if scalar in ('integer', 'decimal'):
        return {'kind': scalar, 'text': '0'}
    return {'kind': 'string', 'text': ''}


def wire_refusal(line):
    """True when the Truss wire parser refuses the case before any evaluator runs."""
    flagged = []

    def pairs(items):
        value = dict(items)
        entries = value.get('entries')
        if isinstance(entries, list):
            keys = [entry.get('key') for entry in entries if isinstance(entry, dict)]
            if len(set(keys)) != len(keys):
                flagged.append(True)
        return value

    json.loads(line, object_pairs_hook=pairs)
    return bool(flagged)


@pytest.fixture(scope='module')
def umf_verdicts():
    umf_repo, script = differential_prerequisites('the S1b value gate')
    default_target = Path(tempfile.gettempdir()) / 'truss-bulk-diff-target'
    target = script / Path(os.environ.get('CARGO_TARGET_DIR', default_target))
    built = subprocess.run(['cargo', 'build', '--release'], cwd=script,
                           env={**os.environ, 'CARGO_TARGET_DIR': str(target)},
                           capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[-2000:]
    run = subprocess.run([str(target / 'release' / 'bulk-diff-evaluator'), str(umf_repo),
                          str(FIXTURES / 'catalog.json'), str(FIXTURES / 'cases.jsonl'), MODULE],
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-2000:]
    verdicts = {}
    for line in run.stdout.splitlines():
        entry = json.loads(line)
        verdicts[entry['id']] = {'verdict': entry['umf'], 'codes': entry['codes']}
    assert len(verdicts) == len(CASES)
    return verdicts


@pytest.fixture(scope='module')
def plpgsql_verdicts(umf_verdicts):
    root = Path(tempfile.mkdtemp(prefix='truss-s1b-gate-'))
    runtime = LocalPostgres(root / 'data')
    runtime.__enter__()
    try:
        uri = psycopg.conninfo.conninfo_to_dict(runtime.info.connection_uri)
        admin = psycopg.connect(**uri, autocommit=True, options='-c statement_timeout=10000')
        admin.execute('BEGIN')
        host = adopt_psycopg_host(admin, statement_timeout_ms=10000, operation_timeout_ms=30000)
        issued = host.adopt_transaction()
        assert isinstance(issued, Ok), repr(issued)
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        installed = assembly.install_in_transaction(issued.value)
        assert isinstance(installed, Ok), repr(installed)
        document = CatalogDocument(CATALOG['id'], hashlib.sha256(CATALOG_BYTES).hexdigest(), CATALOG_BYTES)
        prepared = prepare_catalog((document,), source_version='0.10.0',
                                   bun_executable=os.environ.get('TRUSS_BUN_EXECUTABLE', 'bun'))
        host.detach()
        admin.commit()
        admin.execute('CREATE ROLE s1b_gate LOGIN')
        admin.execute(psycopg.sql.SQL('GRANT {} TO s1b_gate WITH SET FALSE').format(
            psycopg.sql.Identifier(installed.value.registrar_role)))
        guest = dict(uri)
        guest['user'] = 's1b_gate'
        conn = psycopg.connect(**guest, autocommit=True, options='-c statement_timeout=10000')
        conn.execute('BEGIN')
        guest_host = adopt_psycopg_host(conn, statement_timeout_ms=10000, operation_timeout_ms=30000)
        guest_tx = guest_host.adopt_transaction()
        transaction = guest_tx.value if isinstance(guest_tx, Ok) else guest_tx
        guest_assembly = create_reference_assembly(CatalogRuntimeConfiguration(), guest_host).value
        accepted = guest_assembly.accept_in_transaction(transaction, prepared, request_key='s1b-gate')
        assert isinstance(accepted, Ok), repr(accepted) + ' ' + str(guest_host._custody.last_attempt.error)
        guest_host.detach()
        conn.commit()
        type_id = admin.execute("SELECT type_id FROM truss.type_def WHERE element=%s AND retired_rev IS NULL",
                                (RECORD,)).fetchone()[0]
        names = dict(admin.execute("SELECT element,name FROM truss.prop_def WHERE type_id=%s AND retired_rev IS NULL",
                                   (type_id,)).fetchall())
        verdicts = {}
        for case, line in zip(CASES, CASE_LINES):
            if wire_refusal(line):
                verdicts[case['id']] = {'verdict': 'refused', 'wire': True, 'invalid': ['wire parser']}
                continue
            authored = {names[case['field']]: case['value']}
            for member in MEMBERS:
                if member == case['field']:
                    continue
                cell = filler(member)
                if cell is not None:
                    authored[names[member]] = cell
            try:
                row = admin.execute(
                    'SELECT invalid FROM truss.runtime_graph_batch_values(%s, %s, %s::jsonb)',
                    (type_id, [], json.dumps(authored))).fetchone()
                invalid = list(row[0]) if row[0] else []
            except psycopg.Error as exc:
                invalid = ['storage-error: ' + str(exc).splitlines()[0][:80]]
            verdicts[case['id']] = {'verdict': 'valid' if not invalid else 'refused',
                                    'wire': False, 'invalid': invalid}
        yield verdicts
        admin.close()
        conn.close()
    finally:
        runtime.__exit__(None, None, None)
        shutil.rmtree(root, ignore_errors=True)


def outcome_problems(umf_verdicts, plpgsql_verdicts, cases, recorded, pinned):
    """Pure gate check: every drift problem as a human-readable string (empty = agree).

    A recorded divergence must still diverge with the pinned verdict and error carrier on
    both sides; an unrecorded divergence, a stale record, or a measured verdict contradicting
    the corpus expectation is drift too. Split out from the test body so the keyed negative
    test can feed deliberately wrong verdicts through the exact production path.
    """
    problems = []
    divergences = {}
    for case in cases:
        cid = case['id']
        umf, pg = umf_verdicts[cid], plpgsql_verdicts[cid]
        if pg.get('wire'):
            # Refused by the wire parser on both paths before any evaluator runs.
            if umf['verdict'] != 'refused':
                problems.append(f'{cid}: wire-refused case but UMF measured {umf["verdict"]}')
            continue
        u_side = (umf['verdict'], tuple(umf['codes']))
        p_side = (pg['verdict'], tuple(pg['invalid']))
        if cid in pinned:
            if u_side != tuple(pinned[cid]['umf']):
                problems.append(f'{cid}: UMF drifted from pinned {pinned[cid]["umf"]} to {u_side}')
            if p_side != tuple(pinned[cid]['plpgsql']):
                problems.append(f'{cid}: PL/pgSQL drifted from pinned {pinned[cid]["plpgsql"]} to {p_side}')
        if u_side[0] != p_side[0]:
            divergences[cid] = f'umf={u_side[0]} {u_side[1][:2]} plpgsql={p_side[0]} {p_side[1][:3]}'
        elif case['expect'] != 'unmeasured' and u_side[0] != case['expect']:
            problems.append(f'{cid}: measured {u_side[0]} but corpus expects {case["expect"]}')
    unexpected = {k: v for k, v in divergences.items() if k not in recorded}
    stale = [k for k in recorded if k not in divergences]
    if unexpected or stale:
        problems.append('divergence set drift: ' + json.dumps(
            {'unexpected': unexpected, 'stale': stale}, indent=1))
    return problems


def test_umf_evaluator_and_plpgsql_agree_on_every_corpus_case(umf_verdicts, plpgsql_verdicts):
    problems = outcome_problems(umf_verdicts, plpgsql_verdicts, CASES,
                                RECORDED_DIVERGENCES, PINNED_DIVERGENCE_OUTCOMES)
    assert not problems, '\n'.join(problems)


def test_pinned_divergence_outcomes_fail_on_drift(umf_verdicts, plpgsql_verdicts):
    """Keyed negatives: a deliberately wrong verdict or error on either side of every
    recorded divergence must fail the gate, naming that case id."""
    for cid, pin in PINNED_DIVERGENCE_OUTCOMES.items():
        for side, other in (('umf', 'plpgsql'), ('plpgsql', 'umf')):
            tampered = {'umf': {k: dict(v) for k, v in umf_verdicts.items()},
                        'plpgsql': {k: dict(v) for k, v in plpgsql_verdicts.items()}}
            entry = tampered[side][cid]
            pinned_side = pin[side]
            # Flip the verdict alone (errors untouched): still drift.
            entry['verdict'] = 'valid' if pinned_side[0] == 'refused' else 'refused'
            problems = outcome_problems(tampered['umf'], tampered['plpgsql'], CASES,
                                        RECORDED_DIVERGENCES, PINNED_DIVERGENCE_OUTCOMES)
            assert any(cid in p for p in problems), (cid, side, 'verdict flip undetected')
            # Keep the pinned verdict but perturb the error carrier: still drift.
            entry['verdict'] = pinned_side[0]
            if side == 'umf':
                entry['codes'] = ['DRIFTED_CODE']
            else:
                entry['invalid'] = ['drifted-field']
            problems = outcome_problems(tampered['umf'], tampered['plpgsql'], CASES,
                                        RECORDED_DIVERGENCES, PINNED_DIVERGENCE_OUTCOMES)
            assert any(cid in p for p in problems), (cid, side, 'error drift undetected')


def test_recorded_divergences_carry_their_measured_cause(umf_verdicts, plpgsql_verdicts):
    for cid, cause in RECORDED_DIVERGENCES.items():
        assert umf_verdicts[cid]['verdict'] != plpgsql_verdicts[cid]['verdict'], cid
        assert cause.strip(), cid
