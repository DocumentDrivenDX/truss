#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Hosts stay thin (ADR-010 D3, STP-050 US-050-AC7).

Host sources may run Weft's statements and control their own transactions and
savepoints. They must not contain data or catalog SQL or catalog decoding of
their own. Test files are excluded: they build database fixtures.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST_SOURCES = [
    *sorted((ROOT / 'hosts/rust/src').rglob('*.rs')),
    *sorted(p for p in (ROOT / 'hosts/go').rglob('*.go') if not p.name.endswith('_test.go')),
    *sorted((ROOT / 'hosts/typescript/src').rglob('*.ts')),
    *sorted((ROOT / 'hosts/typescript/bin').rglob('*.ts')),
    ROOT / 'packages/python/src/truss/host_operations.py',
    ROOT / 'packages/python/src/truss/host_cli.py',
    ROOT / 'packages/python/src/truss/installation.py',
]
FORBIDDEN = [
    (re.compile(r'pg_catalog|pg_class|pg_namespace|information_schema', re.I), 'system catalog name'),
    (re.compile(r'\brelkind\b|\bnspname\b|\brelname\b', re.I), 'catalog column'),
    (re.compile(r'\b(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|GRANT)\b'), 'SQL statement'),
    (re.compile(r'\bschema_head\b|\binstallation_marker\b'), 'Truss relation name'),
]


def main() -> int:
    failures = []
    for path in HOST_SOURCES:
        if not path.is_file():
            failures.append(f'{path.relative_to(ROOT)}: missing')
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            for pattern, what in FORBIDDEN:
                if pattern.search(line):
                    failures.append(f'{path.relative_to(ROOT)}:{number}: {what}: {line.strip()}')
    for failure in failures:
        print(failure, file=sys.stderr)
    print(f'{len(HOST_SOURCES)} host source files: '
          f'{"thin" if not failures else f"{len(failures)} finding(s)"}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
