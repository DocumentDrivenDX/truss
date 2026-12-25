#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Build the Go host's release-only commit from HEAD and prove a consumer can `go get` it.

Usage: release-go-host.py (--dry-run | --version vX.Y.Z) [--python PYTHON] [--keep]

The commit is detached: HEAD plus a force-added hosts/go/release/ (ADR-013 D3). Staging, vet and
build go through scripts/check-go-host.py, the single build path. The smoke test serves the
commit from a throwaway repository, runs `go get` of it in a fresh module and calls the host.
--dry-run stops there: it creates no tag and pushes nothing. --version also creates the local annotated tag
hosts/go/<version> on the release commit (HEAD must be on origin/main, and the version must match pyproject.toml); it never pushes, and prints the push command instead.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
module = 'github.com/DocumentDrivenDX/truss/hosts/go'
repo_url = 'https://github.com/DocumentDrivenDX/truss'


def fail(message: str) -> None:
    raise SystemExit(f'release-go-host: {message}')


def run(command, **kwargs):
    print('+', ' '.join(map(str, command)), flush=True)
    result = subprocess.run(command, **kwargs)
    if result.returncode:
        raise SystemExit(result.returncode)


def out(command, **kwargs) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True, **kwargs).stdout.strip()


parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument('--dry-run', action='store_true', help='build and smoke-test; no tag, no push')
mode.add_argument('--version', help='also create the local tag hosts/go/<version> (never pushed)')
parser.add_argument('--python', default=sys.executable)
parser.add_argument('--keep', action='store_true', help='keep the temporary worktree and smoke module')
args = parser.parse_args()

if args.version:
    match = re.fullmatch(r'v(\d+\.\d+\.\d+)(-rc\.\d+)?', args.version)
    if not match:
        fail('--version must look like v0.3.0 or v0.3.0-rc.1')
    python_version = re.search(r'^version = "([^"]+)"', (root / 'packages/python/pyproject.toml').read_text(), re.M)
    if not python_version or python_version.group(1) != match.group(1):
        fail(f'{args.version} does not match the umf-truss version in packages/python/pyproject.toml (ADR-013 D3)')
if shutil.which('go') is None:
    fail('Go is not on PATH')
if out(['git', 'status', '--porcelain'], cwd=root):
    fail('the working tree is not clean; the release is built from HEAD')
head = out(['git', 'rev-parse', 'HEAD'], cwd=root)
tag = f'hosts/go/{args.version}' if args.version else None
if tag and subprocess.run(['git', 'rev-parse', '-q', '--verify', f'refs/tags/{tag}'], cwd=root,
                          capture_output=True).returncode == 0:
    fail(f'tag {tag} already exists')

if tag and subprocess.run(['git', 'merge-base', '--is-ancestor', 'HEAD', 'origin/main'], cwd=root).returncode:
    fail('HEAD is not on origin/main; a release tag must not publish unmerged history')

scratch = Path(tempfile.mkdtemp(prefix='release-go-host-'))
worktree = scratch / 'tree'
try:
    run(['git', 'worktree', 'add', '--detach', str(worktree), head], cwd=root)
    run([args.python, str(worktree / 'scripts/check-go-host.py'), '--python', args.python, '--no-test'])
    run(['git', 'add', '-f', 'hosts/go/release'], cwd=worktree)
    identity = ['-c', 'user.name=truss release', '-c', 'user.email=release@invalid']
    run(['git', *identity, 'commit', '-q', '-m', f'Go host release layout from {head[:12]}'], cwd=worktree)
    commit = out(['git', 'rev-parse', 'HEAD'], cwd=worktree)
    tracked = out(['git', 'ls-tree', '-r', '--name-only', commit, 'hosts/go/release'], cwd=worktree)
    if 'hosts/go/release/_catalog_runtime/manifest.json' not in tracked.splitlines():
        fail('the release commit does not carry hosts/go/release/_catalog_runtime/manifest.json')
    print(f'release commit {commit}', flush=True)

    served = scratch / 'served.git'
    run(['git', 'init', '-q', '--bare', str(served)])
    run(['git', 'fetch', '-q', '--update-shallow', str(worktree), f'+{commit}:refs/heads/release'], cwd=served)
    if out(['git', 'rev-parse', '--verify', 'refs/heads/release'], cwd=served) != commit:
        fail('the served repository does not hold the release commit')

    consumer = scratch / 'consumer'
    consumer.mkdir()
    (consumer / 'main.go').write_text(
        'package main\n\nimport (\n\t"fmt"\n\n\ttruss "%s"\n)\n\n'
        'func main() {\n\tfmt.Printf("%%v\\n", truss.Integer("42"))\n}\n' % module)
    env = dict(os.environ, CGO_ENABLED='0', GOWORK='off', GOFLAGS='-mod=mod',
               GOPRIVATE=repo_url.removeprefix('https://'), GOPATH=str(scratch / 'gopath'),
               GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0=f'url.file://{served}.insteadOf',
               GIT_CONFIG_VALUE_0=repo_url)
    run(['go', 'mod', 'init', 'example.invalid/consumer'], cwd=consumer, env=env)
    run(['go', 'get', f'{module}@{commit}'], cwd=consumer, env=env)
    resolved = out(['go', 'list', '-m', '-f', '{{.Version}}', module], cwd=consumer, env=env)
    if commit[:12] not in resolved:
        fail(f'go resolved {module} to {resolved}, not the release commit')
    called = out(['go', 'run', '.'], cwd=consumer, env=env)
    if '"integer"' not in called:
        fail(f'the consumer call printed {called!r}')
    print(called)

    if tag:
        run(['git', *identity, 'tag', '-a', '-m', f'Go host {args.version}', tag, commit], cwd=root)
        print(f'created local tag {tag} at {commit}; publish it with: git push origin {tag}')
    else:
        print('dry run: no tag created, nothing pushed')
finally:
    if args.keep:
        print(f'kept {scratch}')
    else:
        subprocess.run(['git', 'worktree', 'remove', '--force', str(worktree)], cwd=root, capture_output=True)
        subprocess.run(['git', 'worktree', 'prune'], cwd=root, capture_output=True)
        subprocess.run(['chmod', '-R', 'u+w', str(scratch)], capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)
