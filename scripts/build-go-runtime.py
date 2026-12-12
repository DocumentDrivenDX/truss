#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Stage the pinned Python catalog release for go:embed, or verify an existing copy."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
source = root / 'packages/python/src/truss/_catalog_runtime'
target = root / 'hosts/go/release'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--check', action='store_true', help='compare without writing')
args = parser.parse_args()

manifest = json.loads((source / 'manifest.json').read_bytes())
for name, digest in manifest['files'].items():
    # The manifest also pins custody and temporal sources outside the embedded tree.
    if sha256((source / name).read_bytes()).hexdigest() != digest:
        raise SystemExit(f'Catalog release digest mismatch for {name}')
expected = {f'_catalog_runtime/{p.name}': p.read_bytes() for p in source.iterdir()}
if set(expected) != {'_catalog_runtime/manifest.json'} | {
        f'_catalog_runtime/{name}' for name in manifest['files'] if not name.startswith('../')}:
    raise SystemExit('Catalog release inventory mismatch')
if not args.check:
    for name, data in expected.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
actual = {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob('*') if p.is_file()}
if actual != expected:
    raise SystemExit('Go release differs from the Python catalog release')
