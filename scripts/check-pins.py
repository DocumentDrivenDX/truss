#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Fail when a dependency pin drifts from pins.json, or print one pin for CI.

`check-pins.py` verifies every place a pin is written. `check-pins.py get
<dotted.key>` prints a single value for workflow steps.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PINS = json.loads((ROOT / 'pins.json').read_text())
GO_MODULES = ['hosts/go', 'examples/go-graph', 'examples/go-batch-scale']


def find(path, pattern, flags=0):
    return re.findall(pattern, (ROOT / path).read_text(), flags)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == 'get':
        value = PINS
        for part in sys.argv[2].split('.'):
            value = value[part]
        print(value)
        return 0
    errors = []

    def expect(where, found, want):
        if found != [want]:
            errors.append(f'{where}: found {found or "no pin"}, pins.json says {want}')

    weft = PINS['weft']['version']
    expect('packages/python/pyproject.toml umf-weft',
           find('packages/python/pyproject.toml', r'umf-weft==([0-9.]+)(?![-+\w.])'), weft)
    expect('packages/python/pyproject.toml umf-core',
           find('packages/python/pyproject.toml', r'umf-core==([0-9.]+)(?![-+\w.])'), PINS['umf_core']['version'])
    for module in GO_MODULES:
        gomod = f'{module}/go.mod'
        expect(f'{gomod} weft bindings',
               find(gomod, r'weft/bindings/go v([0-9.]+)(?![-+\w.])'), weft)
        if re.search(r'^\s*replace\s+\S*(weft|pgserver)', (ROOT / gomod).read_text(), re.M):
            errors.append(f'{gomod} replaces a pinned module')
        expect(f'{gomod} pgserver/go',
               find(gomod, r'pgserver/go (v[0-9.]+)(?![-+\w.])(?![-+\w.])'), PINS['pgserver_go']['version'])
    expect('examples/go-graph/README.md Weft checkout',
           find('examples/go-graph/README.md', r'--branch v([0-9.]+)(?![-+\w.]) https://github.com/DocumentDrivenDX/weft'), weft)
    expect('examples/go-graph/README.md Weft toolchain note',
           find('examples/go-graph/README.md', r'Weft v([0-9.]+)(?![-+\w.]) pins Rust'), weft)
    for manifest in ['loader/Cargo.toml', 'scripts/bulk-diff-evaluator/Cargo.toml']:
        expect(f'{manifest} umf-core rev',
               find(manifest, r'^umf-core\s*=.*rev\s*=\s*"([0-9a-f]{40})"', re.M), PINS['umf_engine']['rev'])
    owner = json.loads((ROOT / 'packages/python/src/truss/_temporal_owner/manifest.json').read_text())
    expect('temporal inspector manifest umf-core version', [owner['version']], PINS['umf_core']['version'])
    expect('temporal inspector manifest source commit', [owner['sourceCommit']], PINS['umf_prepared_wasm']['ref'])
    from hashlib import sha256
    profile = sha256((ROOT / 'packages/python/src/truss/_profiles/fresh-catalog-temporal-support.json').read_bytes()).hexdigest()
    expect('temporal-preparation.sql support profile sha256',
           find('packages/python/src/truss/_catalog_runtime/temporal-preparation.sql',
                r'"identity":"truss-fresh-catalog-temporal-support","version":"[0-9.]+","sha256":"([0-9a-f]{64})"'), profile)
    prepared = PINS['umf_prepared_wasm']
    if prepared['tag'] != f"umf-v{PINS['umf_core']['version']}":
        errors.append(f"umf_prepared_wasm.tag {prepared['tag']} does not name umf_core {PINS['umf_core']['version']}")
    if not re.fullmatch(r'[0-9a-f]{40}', PINS['umf_harness']['ref']):
        errors.append('umf_harness.ref is not a full commit hash')
    def release(version):
        return tuple(int(part) for part in version.split('.'))
    if release(PINS['umf_core']['version']) >= release(PINS['umf_harness']['exit_release']):
        errors.append(f"umf_core {PINS['umf_core']['version']} reaches umf_harness.exit_release {PINS['umf_harness']['exit_release']}: "
                      'switch the db-fixtures job to the released wheel and drop the source build')
    ci = (ROOT / '.github/workflows/ci.yml').read_text()
    if PINS['umf_harness']['ref'] in ci or 'umf_harness.ref' not in ci:
        errors.append('.github/workflows/ci.yml must read umf_harness.ref from pins.json, not hard-code it')
    workflow = (ROOT / '.github/workflows/hosts.yml').read_text()
    for stale in re.findall(r'^\s*(?:WEFT_REF|UMF_PREPARED_REF):\s*\S+', workflow, re.M):
        errors.append(f'.github/workflows/hosts.yml hard-codes a pin: {stale.strip()}')
    for line in re.findall(r'^\s*ref:\s*(.+)$', workflow, re.M):
        if not line.startswith('${{'):
            errors.append(f'.github/workflows/hosts.yml checks out a literal ref: {line}')
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


sys.exit(main())
