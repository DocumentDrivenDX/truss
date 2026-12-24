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
           find('packages/python/pyproject.toml', r'umf-weft==([0-9.]+)'), weft)
    expect('packages/python/pyproject.toml umf-core',
           find('packages/python/pyproject.toml', r'umf-core==([0-9.]+)'), PINS['umf_core']['version'])
    for module in GO_MODULES:
        gomod = f'{module}/go.mod'
        expect(f'{gomod} weft bindings',
               find(gomod, r'weft/bindings/go v([0-9.]+)'), weft)
        expect(f'{gomod} pgserver/go',
               find(gomod, r'pgserver/go (v[0-9.]+)'), PINS['pgserver_go']['version'])
    expect('examples/go-graph/README.md Weft checkout',
           find('examples/go-graph/README.md', r'--branch v([0-9.]+) https://github.com/DocumentDrivenDX/weft'), weft)
    expect('examples/go-graph/README.md Weft toolchain note',
           find('examples/go-graph/README.md', r'Weft v([0-9.]+) pins Rust'), weft)
    for manifest in ['loader/Cargo.toml', 'scripts/bulk-diff-evaluator/Cargo.toml']:
        expect(f'{manifest} umf-core rev',
               find(manifest, r'^umf-core\s*=.*rev\s*=\s*"([0-9a-f]{40})"', re.M), PINS['umf_engine']['rev'])
    prepared = PINS['umf_prepared_wasm']
    if prepared['tag'] != f"umf-v{PINS['umf_core']['version']}":
        errors.append(f"umf_prepared_wasm.tag {prepared['tag']} does not name umf_core {PINS['umf_core']['version']}")
    workflow = (ROOT / '.github/workflows/hosts.yml').read_text()
    for stale in re.findall(r'^\s*(?:WEFT_REF|UMF_PREPARED_REF):\s*\S+', workflow, re.M):
        errors.append(f'.github/workflows/hosts.yml hard-codes a pin: {stale.strip()}')
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


sys.exit(main())
