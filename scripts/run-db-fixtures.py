#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Run a database fixture corpus through UMF's harness against a private LocalPostgres.

    run-db-fixtures.py <umf-checkout> <corpus-dir> [log.json]

Fails when the harness fails, when any case was skipped, when fewer cases ran than the
corpus declares, or when a case ends on an installation.install action, which always
reports success and so proves nothing.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from truss import LocalPostgres

ROOT = Path(__file__).resolve().parent.parent


def declared(corpus):
    return sum(len(json.loads(p.read_text())['cases']) for p in corpus.rglob('*.cases.json'))


def install_last(corpus):
    return [f'{p.name}#{c["id"]}' for p in corpus.rglob('*.cases.json') for c in json.loads(p.read_text())['cases']
            if c['statements'][-1].get('action', {}).get('operation') == 'installation.install']


def main():
    umf, corpus = Path(sys.argv[1]).resolve(), (ROOT / sys.argv[2]).resolve()
    if install_last(corpus):
        print(f'cases end on installation.install: {install_last(corpus)}', file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(sys.argv[3] if len(sys.argv) > 3 else Path(scratch) / 'log.json').resolve()
        with LocalPostgres(Path(scratch) / 'pg') as runtime:
            code = subprocess.call([
                sys.executable, str(umf / 'scripts/db-harness/run.py'),
                '--dsn', runtime.info.connection_uri,
                '--actions', str(ROOT / 'packages/python/tests/fixture_actions.py'),
                '--corpus', str(corpus), '--log', str(log)])
        if code:
            return code
        results = json.loads(log.read_text())['results']
    ran = [r for r in results if 'skipped' not in r]
    if len(ran) != len(results) or len(ran) != declared(corpus) or not ran:
        print(f'{len(ran)} of {declared(corpus)} declared cases ran; {len(results) - len(ran)} skipped', file=sys.stderr)
        return 1
    return 0


sys.exit(main())
