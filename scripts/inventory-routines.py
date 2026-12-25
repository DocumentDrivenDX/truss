#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Inventory every routine, trigger and table that a Truss install creates.

Installs into a private LocalPostgres store (Unix socket), reads the catalog and
writes docs/helix/02-design/inventory/routines.json (ADR-015 D4 counting rule).

    python scripts/inventory-routines.py
    python scripts/inventory-routines.py --check

The first form rewrites the data file; --check fails if it has drifted.

Run it without --check after any change to installed SQL, with the checkout installed
editable (`pip install -e packages/python[local,native,query]`); it refuses an install whose
SQL differs from this checkout. Role names carry a per-installation random suffix
(`truss_<role>_<16 hex>`); it is replaced by `<installation>` so that two installs agree.

Routines come from two sets, reported apart: the release baseline (`_catalog_runtime`)
and the bootstrap definers (`_security_bootstrap`). The bootstrap set is installed by
separate installers that need enrolled modules, subjects and bindings; the installers
this script can drive are run, and the rest are read from their SQL source and flagged
`installed: false`.
"""
import argparse
import difflib
import json
import re
import sys
import tempfile
import truss
from pathlib import Path

import psycopg
from truss import CatalogDocument, ModuleAccessGrant, CatalogRuntimeConfiguration, LocalPostgres, Ok, adopt_psycopg_host, create_reference_assembly

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / 'docs/helix/02-design/inventory/routines.json'
SOURCE_ROOT = ROOT / 'packages/python/src/truss'
EXAMPLE = ROOT / 'packages/python/examples/notes.umf.json'
SOURCE_DIRECTORIES = ('_catalog_runtime', '_security_bootstrap', '_security_source_epoch')
ORIGINS = {'_catalog_runtime': 'release', '_security_bootstrap': 'bootstrap', '_security_source_epoch': 'source_epoch'}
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


BOOTSTRAP_HEADER = re.compile(
    r'create\s+(?:or\s+replace\s+)?function\s+(?:(\w+)\.)?(\w+)\s*\((.*?)\)\s*returns\b(.*?)\bas\s+\$', re.I | re.S)
SET_CLAUSE = re.compile(r'\bset\s+([a-z_]+)\s*(?:=|to)\s*([^\n]*?)(?=\s+(?:as|set|security)\b|\s*$)', re.I)


def bootstrap_sources():
    found = []
    for path in sorted((SOURCE_ROOT / '_security_bootstrap').glob('*.sql')):
        for schema, name, arguments, tail in BOOTSTRAP_HEADER.findall(path.read_text(encoding='utf-8')):
            found.append({
                'schema': schema or 'truss', 'name': name, 'arguments': ' '.join(arguments.split()),
                'prosecdef': 'security definer' in tail.lower(),
                'source_file': path.relative_to(ROOT).as_posix()})
    return found


def check_checkout():
    installed = Path(truss.__file__).resolve().parent
    for directory in SOURCE_DIRECTORIES:
        names = {path.name for path in (SOURCE_ROOT / directory).glob('*.sql')}
        if names != {path.name for path in (installed / directory).glob('*.sql')} or any(
                (SOURCE_ROOT / directory / name).read_bytes() != (installed / directory / name).read_bytes()
                for name in names):
            raise SystemExit(f'installed truss ({installed}) has SQL that differs from this checkout; reinstall it')


def origin_of(sources):
    origins = {ORIGINS[Path(source).parent.name] for source in sources}
    return origins.pop() if len(origins) == 1 else 'unknown'


def source_files():
    found = {}
    for directory in SOURCE_DIRECTORIES:
        for path in sorted((SOURCE_ROOT / directory).glob('*.sql')):
            for schema, name in CREATE.findall(path.read_text(encoding='utf-8')):
                found.setdefault((schema or '', name), set()).add(path.relative_to(ROOT).as_posix())
    return found


SKIPPED = {}
STAGES = []
COUNTS = ('SELECT (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = %s),'
          ' (SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE NOT t.tgisinternal AND c.relnamespace::regnamespace::text = %s),'
          ' (SELECT count(*) FROM pg_class c WHERE c.relkind IN (\'r\', \'p\') AND c.relnamespace::regnamespace::text = %s)')


def stage(connection, name):
    routines, triggers, tables = connection.execute(COUNTS, ('truss', 'truss', 'truss')).fetchone()
    STAGES.append({'after': name, 'routines': routines, 'triggers': triggers, 'tables': tables})


def bootstrap_installers():
    from truss import (_preparation_catalog_cut as cut, _preparation_source_epoch as marker,
                       _security_catalog_read_cut_installation as read_cut,
                       _security_catalog_subject_installation as subject,
                       _security_graph_epoch_read as graph, _security_preparation_authority as authority,
                       _security_source_epoch_installation as epoch,
                       _security_home_installation as homes_module)
    role = {'executor_role': 'inventory_person'}
    holder = {}

    def source_marker(host, transaction):
        holder['marker'] = marker.bootstrap_preparation_source_marker_in_transaction(host, transaction)
        return holder['marker']

    def source_epoch(host, transaction):
        return epoch.bootstrap_source_epoch_infrastructure_in_transaction(
            host, transaction, installation_identity=holder['marker'].value.installation_id.encode())

    def homes(host, transaction):
        return homes_module.bootstrap_security_homes_in_transaction(
            host, transaction, installation_identity=holder['marker'].value.installation_id.encode(),
            authored_profile=b'inventory-profile', max_retained=32)

    def bound(function):
        def run(host, transaction):
            return function(host, transaction, **role)
        run.__name__ = function.__name__
        return run

    return (source_marker, source_epoch, bound(cut.bootstrap_preparation_catalog_cut_in_transaction),
            homes, bound(read_cut.bootstrap_catalog_read_table_cut_issuer_in_transaction),
            bound(subject.bootstrap_role_catalog_cut_issuer_in_transaction),
            bound(graph.bootstrap_graph_epoch_read_cut_in_transaction),
            bound(authority.bootstrap_preparation_authority_lock_in_transaction),
            bound(authority.bootstrap_preparation_data_authority_lock_in_transaction),
            subject.bootstrap_owned_action_role_cut_in_transaction)


def accept_document(params, admin, installed):
    admin.execute('CREATE ROLE inventory_person LOGIN')
    admin.execute(psycopg.sql.SQL('GRANT {} TO inventory_person WITH SET FALSE').format(
        psycopg.sql.Identifier(installed.registrar_role)))
    documents = (CatalogDocument('notes', 'r1', EXAMPLE.read_bytes()),)
    with psycopg.connect(**dict(params, user='inventory_person'), autocommit=True,
                         options='-c statement_timeout=60000') as person:
        person.execute('BEGIN')
        host = adopt_psycopg_host(person, statement_timeout_ms=60000, operation_timeout_ms=60000)
        transaction = host.adopt_transaction(access_mode='read_write').value
        assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
        prepared = assembly.prepare_catalog(documents)
        result = assembly.accept_in_transaction(transaction, prepared, request_key='inventory-register',
                                                origin_bytes=b'{"x-action":"register"}')
        if not isinstance(result, Ok):
            raise RuntimeError(f'accept failed: {result!r}')
        host.detach()
        person.commit()
    admin.execute('CREATE ROLE inventory_writer NOLOGIN')
    admin.execute('BEGIN')
    host = adopt_psycopg_host(admin, statement_timeout_ms=60000, operation_timeout_ms=60000)
    transaction = host.adopt_transaction(access_mode='read_write').value
    assembly = create_reference_assembly(CatalogRuntimeConfiguration(), host).value
    result = assembly.configure_module_access_in_transaction(transaction, (
        ModuleAccessGrant('notes', 'notes', 'inventory_reader', 'inventory_writer'),))
    if not isinstance(result, Ok):
        raise RuntimeError(f'module access failed: {result!r}')
    host.detach()
    admin.commit()
    admin.execute('GRANT inventory_reader, inventory_writer TO inventory_person WITH SET FALSE')
    admin.execute(psycopg.sql.SQL('REVOKE {} FROM inventory_person').format(
        psycopg.sql.Identifier(installed.registrar_role)))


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
            installed_roles = installed
            host.detach()
            connection.commit()
            stage(connection, 'install')
            connection.execute('CREATE ROLE inventory_reader NOLOGIN')
            accept_document(params, connection, installed_roles.value)
            for installer in bootstrap_installers():
                connection.execute('BEGIN')
                host = adopt_psycopg_host(connection, statement_timeout_ms=60000, operation_timeout_ms=60000)
                transaction = host.adopt_transaction(access_mode='read_write')
                result = installer(host, transaction.value)
                host.detach()
                if isinstance(result, Ok):
                    connection.commit()
                    SKIPPED.pop(installer.__name__, None)
                    stage(connection, installer.__name__)
                else:
                    connection.rollback()
                    SKIPPED[installer.__name__] = repr(host._custody.last_attempt.error)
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
    bootstrap = bootstrap_sources()
    bootstrap_names = {(b['schema'], b['name']) for b in bootstrap}
    out_routines = []
    for schema, name, args, kind, definer, config, acl, owner, language, _ in routines:
        sources = sorted(files.get((schema, name), files.get(('', name), ())))
        out_routines.append({
            'schema': schema, 'name': name, 'arguments': args, 'kind': kind, 'language': language,
            'prosecdef': definer, 'proconfig': sorted(config or []), 'proacl': acl, 'proowner': owner,
            'search_path_set': any(c.startswith('search_path=') for c in (config or [])),
            'origin': 'bootstrap' if (schema, name) in bootstrap_names else origin_of(sources),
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
    installed_names = {(r['schema'], r['name']) for r in out_routines}
    for entry in bootstrap:
        entry['installed'] = (entry['schema'], entry['name']) in installed_names
    release_definers = sum(1 for r in out_routines if r['prosecdef'] and r['origin'] == 'release')
    bootstrap_definers = sum(1 for b in bootstrap if b['prosecdef'])
    plain = [t for t in out_tables if t['kind'] == 'r' and not t['partition']]
    return {
        'counts': {'routines': len(out_routines), 'security_definer': definers,
                   'security_definer_release': release_definers,
                   'security_definer_bootstrap_source': bootstrap_definers,
                   'security_definer_total': release_definers + bootstrap_definers,
                   'bootstrap_definers_installed': sum(1 for b in bootstrap if b['prosecdef'] and b['installed']),
                   'triggers': len(out_triggers), 'tables': len(out_tables),
                   'routines_without_source_file': sum(1 for r in out_routines if not r['source_files'])},
        'reconciliation': {
            'routines_by_origin': {o: sum(1 for r in out_routines if r['origin'] == o)
                                   for o in sorted({r['origin'] for r in out_routines})},
            'stages': [dict(entry, routines_added=entry['routines'] - before['routines'],
                            triggers_added=entry['triggers'] - before['triggers'],
                            tables_added=entry['tables'] - before['tables'])
                       for before, entry in zip(STAGES, STAGES[1:])],
            'distinct_trigger_names': len({t['name'] for t in out_triggers}),
            'trigger_instances': len(out_triggers),
            'plain_tables': len(plain),
            'partitioned_tables': sum(1 for t in out_tables if t['kind'] == 'p'),
            'partitions': sum(1 for t in out_tables if t['partition'])},
        'bootstrap_sources': bootstrap,
        'routines': out_routines, 'triggers': out_triggers, 'tables': out_tables}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--check', action='store_true', help='fail when the committed file differs')
    arguments = parser.parse_args()
    check_checkout()
    with tempfile.TemporaryDirectory(prefix='truss-inventory-') as directory:
        data = build(*install(Path(directory)))
    data = json.loads(ROLE.sub(r'\1_<installation>', json.dumps(data)))
    for row in data['routines'] + data['tables']:
        key = 'proacl' if 'proacl' in row else 'acl'
        row[key] = sorted(row[key]) if row[key] is not None else None
    data['bootstrap_installers_not_run'] = sorted(SKIPPED)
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
