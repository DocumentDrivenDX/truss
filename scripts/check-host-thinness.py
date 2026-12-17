#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Hosts stay thin (ADR-010 D3, CONTRACT-015-AC7).

Host sources may run Weft's statements and control their own transactions and
savepoints. They must not contain data or catalog SQL or catalog decoding of
their own. Test files are excluded: they build database fixtures.
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The experimental ADR-014 bulk loader owns its guarded COPY transaction and
# catalog preflight outside the CONTRACT-015 thin-host surface.
GO_BULK_LOADER = ROOT / 'hosts/go/bulk_load.go'
HOST_SOURCES = [
    *sorted((ROOT / 'hosts/rust/src').rglob('*.rs')),
    *sorted(p for p in (ROOT / 'hosts/go').rglob('*.go')
            if p != GO_BULK_LOADER and not p.name.endswith('_test.go')),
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
    ROOT / 'packages/python/src/truss/graph_closure.py': 190,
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
GRAPH_CLOSURE = ROOT / 'packages/python/src/truss/graph_closure.py'
# The admission wrapper reads the installation mode when the registrar is absent.
CLOSURE_MODE_READ = (
    'with connection.cursor() as cursor:',
    'cursor.execute("""SELECT EXISTS (',
    '''SELECT FROM truss.setting WHERE key='key_reuse' AND value='"allow"'::jsonb''',
    ')""")',
    'if cursor.fetchone()[0]:',
)
# The local package provisions and proves its private PostgreSQL server. Its
# graph operations still use the same Weft boundary as the other hosts.
LOCAL_SERVER_PROOFS = {
    ROOT / 'hosts/go/local/server.go': ((
        "err = conn.QueryRow(ctx, `SELECT current_setting('data_directory') = $1",
        "AND current_setting('unix_socket_directories') = $2 AND current_setting('listen_addresses') = ''",
        "AND current_setting('port') = '5432' AND current_setting('TimeZone') = 'UTC'",
        "AND (current_setting('fsync') = 'on' OR $3::boolean) AND current_setting('full_page_writes') = 'on'",
        "AND current_setting('synchronous_commit') = 'on'`, l.data(), l.socket(), l.bootstrap).Scan(&settingsOK)",
    ),),
    ROOT / 'hosts/go/local/store.go': ((
        'err := conn.QueryRow(ctx, `SELECT (pg_catalog.pg_control_system()).system_identifier::text,',
        "i.installation_id::text, i.release_id, i.release_sha256, r.registration_id::text, encode(r.report_sha256, 'hex'), r.revision",
        'FROM truss.catalog_runtime_installation i',
        'JOIN truss.catalog_registration_request r ON r.installation_id = i.installation_id',
        'JOIN truss.schema_head h ON h.rev = r.revision',
        '''JOIN truss.setting s ON s.key = 'key_reuse' AND s.value = '"allow"'::jsonb''',
        "WHERE r.request_key = 'setup'`).Scan(&i.System, &i.Installation, &i.Release, &i.ReleaseHash, &i.Registration, &i.Report, &i.Revision)",
    ), (
        'err := conn.QueryRow(ctx, "SELECT epoch::text FROM truss.graph_copy_state WHERE singleton").Scan(&epoch)',
    ), (
        '_, err = proof.conn.Exec(ctx, "CREATE DATABASE "+database)',
    )),
    ROOT / 'hosts/go/local/position.go': ((
        'err := conn.QueryRow(ctx, `SELECT NOT pg_catalog.pg_is_in_recovery()',
        'AND c.timeline_id = 1 AND c.prev_timeline_id = 1',
        'AND pg_catalog.pg_snapshot_xmin(pg_catalog.pg_current_snapshot()) >= $2::text::xid8',
        'AND NOT s.writing',
        'AND s.epoch::text = $1',
        'AND (s.last_replace_xid IS NULL OR s.last_replace_xid < $2::text::xid8)',
        'FROM pg_catalog.pg_control_checkpoint() c',
        'CROSS JOIN truss.graph_copy_state s',
        'WHERE s.singleton`, restart.epoch, strconv.FormatUint(restart.nextXid, 10)).Scan(&ok)',
    ),),
}
FORBIDDEN = [
    (re.compile(r'pg_catalog|pg_class|pg_namespace|information_schema', re.I), 'system catalog name'),
    (re.compile(r'\brelkind\b|\bnspname\b|\brelname\b', re.I), 'catalog column'),
    (re.compile(r'\b(SELECT|INSERT|UPDATE|DELETE|WITH|CREATE|ALTER|DROP|GRANT)\b'), 'SQL statement'),
    (re.compile(r'\bschema_head\b|\binstallation_marker\b'), 'Truss relation name'),
]


def closure_literals(source: str) -> set[int]:
    """Attestation metadata can name routines and catalog objects as literal data."""
    names = {'_RESET_ENTRY', '_CHANGES_ENTRY', '_FIXED_BODY'}
    lines = set()
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target, = node.targets
        if not isinstance(target, ast.Name) or target.id not in names:
            continue
        try:
            ast.literal_eval(node.value)
        except (TypeError, ValueError):
            continue
        lines.update(range(node.lineno, node.end_lineno + 1))
    return lines


def exact_blocks(lines: list[str], blocks: tuple[tuple[str, ...], ...]) -> set[int]:
    stripped = tuple(line.strip() for line in lines)
    return {number for block in blocks for start in range(len(lines))
            if stripped[start:start + len(block)] == block
            for number in range(start + 1, start + len(block) + 1)}


def main() -> int:
    failures = []
    for path in HOST_SOURCES:
        if not path.is_file():
            failures.append(f'{path.relative_to(ROOT)}: missing')
            continue
        source = path.read_text()
        lines = source.splitlines()
        graph_limit = GRAPH_SURFACE.get(path)
        if graph_limit is not None and len(lines) > graph_limit:
            failures.append(f'{path.relative_to(ROOT)}: {len(lines)} lines exceeds the thin-host limit {graph_limit}')
        allowed_lines = exact_blocks(lines, LOCAL_SERVER_PROOFS.get(path, ()))
        if path == GRAPH_CLOSURE:
            allowed_lines = closure_literals(source) | exact_blocks(lines, (CLOSURE_MODE_READ,))
        for number, line in enumerate(lines, 1):
            if number in allowed_lines:
                continue
            if path == GRAPH_CLOSURE and (
                line.lstrip().startswith('#')
                or line.strip() == "_BATCH_ENTRY = 'person_graph_apply_batch'"
                or line.strip() == "GRAPH_ENTRY_ROUTINES = (*_ORDINARY_GRAPH_ENTRIES, 'person_graph_replace', _BATCH_ENTRY, _CHANGES_ENTRY, _RESET_ENTRY)"
            ):
                continue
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
