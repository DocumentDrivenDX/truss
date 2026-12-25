#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Inventory every routine, trigger and table that a Truss install creates.

Installs into a private LocalPostgres store (Unix socket), reads the catalog and
writes docs/helix/02-design/inventory/routines.json (ADR-015 D4 counting rule).

    python scripts/inventory-routines.py            # rewrite the data file
    python scripts/inventory-routines.py --check    # fail if the file has drifted
"""
import argparse
import difflib
import json
import re
import sys
import tempfile
from pathlib import Path

import psycopg
from truss import CatalogRuntimeConfiguration, LocalPostgres, Ok, adopt_psycopg_host, create_reference_assembly

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / 'docs/helix/02-design/inventory/routines.json'
SOURCE_ROOT = ROOT / 'packages/python/src/truss'
SOURCE_DIRECTORIES = ('_catalog_runtime', '_security_bootstrap')
CREATE = re.compile(r'create\s+(?:or\s+replace\s+)?(?:function|procedure)\s+(?:(\w+)\.)?"?(\w+)"?\s*\(', re.I)
ROLE = re.compile(r'\b(truss_[a-z]+)_[0-9a-f]{16}\b')
CALL = re.compile(r'\b(?:truss\.)?"?([a-z_][a-z0-9_]*)"?\s*\(', re.I)

ROUTINES = """
SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), p.prokind::text,
       p.prosecdef, p.proconfig, p.proacl::text[], pg_get_userbyid(p.proowner),
       l.lanname, p.prosrc
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_language l ON l.oid = p.prolang
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1, 2, 3
"""
TRIGGERS = """
SELECT c.relnamespace::regnamespace::text, c.relname, t.tgname, t.tgenabled::text,
       pg_get_triggerdef(t.oid), pn.nspname, p.proname, pg_get_function_identity_arguments(p.oid)
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_proc p ON p.oid = t.tgfoid JOIN pg_namespace pn ON pn.oid = p.pronamespace
WHERE NOT t.tgisinternal ORDER BY 1, 2, 3
"""
TABLES = """
SELECT n.nspname, c.relname, c.relkind::text, pg_get_userbyid(c.relowner), c.relrowsecurity,
       c.relforcerowsecurity, c.relacl::text[], c.relispartition
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
ORDER BY 1, 2
"""


def source_files():
    found = {}
    for directory in SOURCE_DIRECTORIES:
        for path in sorted((SOURCE_ROOT / directory).glob('*.sql')):
            for schema, name in CREATE.findall(path.read_text(encoding='utf-8')):
                found.setdefault((schema or '', name), set()).add(path.relative_to(ROOT).as_posix())
    return found


def install(directory):
    with LocalPostgres(directory / 'postgres') as runtime:
        params = psycopg.conninfo.conninfo_to_dict(runtime.info.connection_uri)
        with psycopg.connect(**params, autocommit=True, options='-c statement_timeout=60000') as connection:
            connection.execute('BEGIN')
            host = adopt_psycopg_host(connection, statement_timeout_ms=60000, operation_timeout_ms=60000)
            transaction = host.adopt_transaction(access_mode='read_write')
            if not isinstance(transaction, Ok):
                raise RuntimeError(f'adopt_transaction failed: {transaction!r}')
            assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host)
            installed = assembly.value.install_in_transaction(transaction.value)
            if not isinstance(installed, Ok):
                raise RuntimeError(f'install failed: {installed!r}')
            host.detach()
            connection.commit()
            return (connection.execute(ROUTINES).fetchall(), connection.execute(TRIGGERS).fetchall(),
                    connection.execute(TABLES).fetchall())


def closure(start, bodies):
    seen, pending = set(), [start]
    while pending:
        current = pending.pop()
        for name in CALL.findall(bodies.get(current, '')):
            if name in bodies and name not in seen and name != start:
                seen.add(name)
                pending.append(name)
    return sorted(seen)


def build(routines, triggers, tables):
    files = source_files()
    bodies = {row[1]: row[9] or '' for row in routines if row[0] == 'truss'}
    out_routines = []
    for schema, name, args, kind, definer, config, acl, owner, language, _ in routines:
        sources = sorted(files.get((schema, name), files.get(('', name), ())))
        out_routines.append({
            'schema': schema, 'name': name, 'arguments': args, 'kind': kind, 'language': language,
            'prosecdef': definer, 'proconfig': sorted(config or []), 'proacl': acl, 'proowner': owner,
            'source_files': sources})
    out_triggers = []
    for schema, table, name, enabled, definition, fschema, function, fargs in triggers:
        out_triggers.append({
            'schema': schema, 'table': table, 'name': name, 'enabled': enabled, 'definition': definition,
            'function': f'{fschema}.{function}({fargs})',
            'call_closure': closure(function, bodies) if fschema == 'truss' else []})
    out_tables = [{'schema': s, 'name': n, 'kind': k, 'owner': o, 'row_security': rls,
                   'force_row_security': force, 'acl': acl, 'partition': part}
                  for s, n, k, o, rls, force, acl, part in tables]
    definers = sum(1 for r in out_routines if r['prosecdef'])
    return {
        'counts': {'routines': len(out_routines), 'security_definer': definers,
                   'triggers': len(out_triggers), 'tables': len(out_tables),
                   'routines_without_source_file': sum(1 for r in out_routines if not r['source_files'])},
        'routines': out_routines, 'triggers': out_triggers, 'tables': out_tables}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--check', action='store_true', help='fail when the committed file differs')
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='truss-inventory-') as directory:
        data = build(*install(Path(directory)))
    data = json.loads(ROLE.sub(r'\1_<installation>', json.dumps(data)))
    for row in data['routines'] + data['tables']:
        key = 'proacl' if 'proacl' in row else 'acl'
        row[key] = sorted(row[key]) if row[key] is not None else None
    text = json.dumps(data, indent=2, sort_keys=True) + '\n'
    if not arguments.check:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(text, encoding='utf-8')
        print(f'wrote {OUTPUT.relative_to(ROOT)}')
        return 0
    current = OUTPUT.read_text(encoding='utf-8') if OUTPUT.exists() else ''
    if current == text:
        print('routine inventory is current')
        return 0
    diff = difflib.unified_diff(current.splitlines(), text.splitlines(), 'committed', 'catalog', lineterm='', n=1)
    print('\n'.join(list(diff)[:80]), file=sys.stderr)
    print('routine inventory drifted; run scripts/inventory-routines.py', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
