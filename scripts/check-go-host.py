#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Stage hosts/go/release, then vet, build and test the experimental Go host.

Usage: check-go-host.py [--python PYTHON] [--with-local] [--no-test]

Staging, vet and build need only Go and any Python 3. The tests need a Python 3.11+ with this
checkout's packages/python installed with the `local,native` extras (`pip install -e 'packages/python[local,native]'`).
The release folder stays untracked (ADR-013 D3). The tests run on a private
Unix-socket cluster from with-host-test-cluster.py. The `local` package
downloads a PostgreSQL archive, so it runs only with --with-local.
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
go_dir = root / 'hosts/go'


def fail(message: str) -> None:
    raise SystemExit(f'check-go-host: {message}')


def run(command, **kwargs):
    print('+', ' '.join(map(str, command)), flush=True)
    result = subprocess.run(command, **kwargs)
    if result.returncode:
        raise SystemExit(result.returncode)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--python', default=sys.executable, help='Python with umf-truss installed')
parser.add_argument('--with-local', action='store_true', help='also test hosts/go/local')
parser.add_argument('--no-test', action='store_true', help='stage, vet and build only')
args = parser.parse_args()

if shutil.which('go') is None:
    fail('Go is not on PATH')
if not args.no_test:
    probe = subprocess.run([args.python, '-c', 'import truss, pgserver'], capture_output=True, text=True)
    if probe.returncode:
        fail(f'{args.python} cannot import truss and pgserver ({probe.stderr.strip().splitlines()[-1]}); '
             "install them with: pip install -e 'packages/python[local,native]', or pass --python")

run([args.python, str(root / 'scripts/build-go-runtime.py')])
run([args.python, str(root / 'scripts/build-go-runtime.py'), '--check'])

env = dict(os.environ, CGO_ENABLED='0', GOWORK='off')
env['PATH'] = str(Path(args.python).parent) + os.pathsep + env['PATH']
run(['go', 'vet', './...'], cwd=go_dir, env=env)
run(['go', 'build', './...'], cwd=go_dir, env=env)
if args.no_test:
    raise SystemExit(0)

listing = subprocess.run(['go', 'list', './...'], cwd=go_dir, env=env, capture_output=True, text=True, check=True)
packages = [p for p in listing.stdout.split() if args.with_local or not p.endswith('/local')]
run([args.python, str(root / 'scripts/with-host-test-cluster.py'), '--', 'go', 'test', '-short', '-count=1', *packages],
    cwd=go_dir, env=env)
