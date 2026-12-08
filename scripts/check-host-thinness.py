#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Hosts stay thin (ADR-010 D3, CONTRACT-015-AC7).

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
# The Python graph surface (CONTRACT-020): builds Weft's input, runs the pair, decodes the outcome. Besides the
# rules above it may not plan, translate, page, merge or call installed routines, and must stay small.
GRAPH_SURFACE = {
    ROOT / 'packages/python/src/truss/graph.py': 500,
    ROOT / 'packages/python/src/truss/graph_closure.py': 130,
}
HOST_SOURCES.extend(GRAPH_SURFACE)
GRAPH_FORBIDDEN = [
    (re.compile(r'\.execute\(|\.executemany\(|\.fetch(one|all|many)\(|\bcursor\b|\bpgconn\b|exec_params'), 'direct statement execution'),
    (re.compile(r'\bperson_[a-z_]+\b|\btruss\.[a-z_]+\('), 'installed routine call'),
    (re.compile(r'(?<!run_operation)_in_transaction\(|reader_catalog|lookup_key|group_context|apply_group|_host\._run_operation'), 'engine or assembly call'),
    (re.compile(r'\bdef _(translate|plan|outcome|replay|edge_history|node_key|events|association|types|record|read|catalog|declared_kind|value_problem|canonical)\b'),
     'planning or translation function'),
    (re.compile(r'\.sort\(|\bsorted\(.*\bkey=|\bwhile\b|\bpending\b|\bcatalog\b\.modules|\[.modules.\]'), 'planning, paging or merging logic'),
]
# Names that Truss legitimately lists in graph_closure.py (entry routines and the release's own reference syntax).
GRAPH_ALLOWED = {'graph_closure.py': re.compile(r"^\s*'person_|^\s*'person_graph|^\s*'person_group|_REFERENCE = |EXECUTE FUNCTION truss|\bsorted\(")}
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
        lines = path.read_text().splitlines()
        graph_limit = GRAPH_SURFACE.get(path)
        if graph_limit is not None and len(lines) > graph_limit:
            failures.append(f'{path.relative_to(ROOT)}: {len(lines)} lines exceeds the thin-host limit {graph_limit}')
        for number, line in enumerate(lines, 1):
            rules = FORBIDDEN + (GRAPH_FORBIDDEN if graph_limit is not None else [])
            allowed = GRAPH_ALLOWED.get(path.name)
            for pattern, what in rules:
                if pattern.search(line) and not (allowed and what != 'SQL statement' and allowed.search(line)):
                    failures.append(f'{path.relative_to(ROOT)}:{number}: {what}: {line.strip()}')
    for failure in failures:
        print(failure, file=sys.stderr)
    print(f'{len(HOST_SOURCES)} host source files: '
          f'{"thin" if not failures else f"{len(failures)} finding(s)"}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
