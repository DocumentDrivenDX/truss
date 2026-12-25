import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import psycopg
from truss import CatalogDocument, LocalPostgres, ObjectFound
from truss.contracts import MapValue, QualifiedOwner, TextValue, TypedIdentity
from truss.groups import AuthoredValue, GroupSuccess, StoredObjectReference, UpdateObject

HERE = Path(__file__).parent
DUMP = (HERE / 'canonical-dump.sql').read_text()
EXPECTED = HERE / 'quickstart.expected.json'
CATALOG_SECTIONS = ('setting', 'schema_head', 'schema_rev', 'schema_doc', 'schema_change', 'type_def',
                    'prop_def', 'rel_def', 'rel_endpoint', 'relationship_lineage', 'key_def')
MUTABLE_SECTIONS = {'object', 'edge', 'object_key', 'object_key_reservation', 'key_tombstone', 'journal'}


class Rollback(Exception):
    pass


def load_quickstart(path):
    spec = importlib.util.spec_from_file_location('quickstart', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def documents(quickstart):
    return (CatalogDocument('notes', 'r1', Path(quickstart).with_name('notes.umf.json').read_bytes()),)


def leaves(value, path=''):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, f'{path}/{key}')
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, f'{path}/{index}')
    else:
        yield path, value


def differences(left, right):
    a, b = dict(leaves(left)), dict(leaves(right))
    return sorted(p for p in a.keys() | b.keys() if a.get(p, ...) != b.get(p, ...))


def connect(runtime, **extra):
    params = psycopg.conninfo.conninfo_to_dict(runtime.info.connection_uri)
    return psycopg.connect(**dict(params, **extra), options='-c statement_timeout=10000')


def dump_as(connection, role=None):
    try:
        if role:
            connection.execute(psycopg.sql.SQL('SET LOCAL ROLE {}').format(psycopg.sql.Identifier(role)))
        return {'dump': connection.execute(DUMP).fetchone()[0]}
    except psycopg.Error as error:
        return {'failure': {'sqlstate': error.sqlstate, 'message': error.diag.message_primary}}
    finally:
        connection.rollback()


def dump(directory):
    with LocalPostgres(directory / 'postgres') as runtime, connect(runtime) as connection:
        return dump_as(connection)['dump']


def rolled_back_accept(quickstart, directory):
    qs = load_quickstart(quickstart)
    directory.mkdir(parents=True)
    with LocalPostgres(directory / 'postgres') as runtime:
        with connect(runtime, autocommit=True) as admin:
            with qs.transaction(admin) as (assembly, tx):
                installed = qs.success(assembly.install_in_transaction(tx))
            admin.execute('CREATE ROLE demo_person LOGIN')
            admin.execute(psycopg.sql.SQL('GRANT {} TO demo_person WITH SET FALSE').format(
                psycopg.sql.Identifier(installed.registrar_role)))
        with connect(runtime, user='demo_person', autocommit=True) as person:
            for attempt in ('rolled back', 'committed'):
                try:
                    with qs.transaction(person) as (assembly, tx):
                        qs.success(assembly.accept_in_transaction(
                            tx, assembly.prepare_catalog(documents(quickstart)), request_key='register-notes',
                            origin_bytes=b'{"x-action":"register"}'))
                        if attempt == 'rolled back':
                            raise Rollback
                except Rollback:
                    pass


def change_one_value(quickstart, directory):
    qs = load_quickstart(quickstart)
    with LocalPostgres(directory / 'postgres') as runtime:
        with connect(runtime, user='demo_person', autocommit=True) as person:
            with qs.transaction(person) as (assembly, tx):
                found = qs.success(assembly.lookup_key_in_transaction(
                    tx, document_id='notes', module_id='notes', record_id='Note', key_id='title-key',
                    values=('second',)))
                note = qs.expect(found, ObjectFound).object
                context = qs.success(assembly.group_context_in_transaction(tx))
                target = StoredObjectReference(identity=TypedIdentity(
                    id=str(note.id), type_id=str(note.type_id), definition_pin=note.definition_pin,
                    owner=QualifiedOwner(document_id='notes', module_id='notes')))
                group = context.input((UpdateObject(
                    target=target, set=(AuthoredValue(name='title', value=TextValue(kind='string', text='changed')),),
                    unset=()),), MapValue(entries=()))
                qs.expect(qs.success(assembly.apply_in_transaction(
                    tx, group, context.request('change-one-value'), documents=documents(quickstart))), GroupSuccess)
        with connect(runtime) as connection:
            owner = dump_as(connection)
            reader = dump_as(connection, 'demo_reader')
            connection.execute('CREATE ROLE canonical_dump_reader NOLOGIN IN ROLE pg_read_all_data')
            read_all = dump_as(connection, 'canonical_dump_reader')
    return owner['dump'], reader, read_all


def check_mutation(before, after):
    changed = {section for section in before if before[section] != after[section]}
    if not changed or not changed <= MUTABLE_SECTIONS or 'journal' not in changed:
        raise SystemExit(f'one-value change touched sections {sorted(changed)}')
    old = [k for k in before['object'] if k not in after['object']]
    new = [k for k in after['object'] if k not in before['object']]
    if len(old) != 1 or len(new) != 1 or before['object'][old[0]]['props']['1']['text'] != 'second':
        raise SystemExit(f'expected one renamed object, saw removed {old} and added {new}')
    row = after['object'][new[0]]
    if row['props']['1']['text'] != 'changed' or row['ver'] != '2':
        raise SystemExit(f'changed object row is {row}')
    added = after['journal'][len(before['journal']):]
    events = [e for e in added if e['entity_id'] == new[0]]
    if len(after['journal']) <= len(before['journal']) or not events:
        raise SystemExit(f'no journal entry for the changed object: {added}')
    titles = [p['value']['text'] for e in events
              for p in (e['new_value'] or {}).get('decoded', {}).get('after', {}).get('properties', [])]
    if 'changed' not in titles:
        raise SystemExit(f'journal entries for the change carry no new title: {events}')
    return {'sections': sorted(changed), 'journal_entries_added': len(added), 'ops': [e['op'] for e in added]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('quickstart', type=Path)
    parser.add_argument('first', type=Path)
    parser.add_argument('second', type=Path)
    parser.add_argument('third', type=Path)
    parser.add_argument('--write-expected', action='store_true')
    parser.add_argument('--rolled-back-accept', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rolled_back_accept:
        rolled_back_accept(args.quickstart, args.third)
        return
    runs = [subprocess.Popen([sys.executable, str(args.quickstart), str(d)], stdout=subprocess.DEVNULL)
            for d in (args.first, args.second)]
    runs.append(subprocess.Popen([sys.executable, __file__, '--rolled-back-accept', *map(str, (
        args.quickstart, args.first, args.second, args.third))]))
    if any(run.wait() for run in runs):
        raise SystemExit('a scenario failed')
    first, second, third = dump(args.first), dump(args.second), dump(args.third)
    if args.write_expected:
        EXPECTED.write_text(json.dumps(first, indent=1, sort_keys=True) + '\n')
    expected = json.loads(EXPECTED.read_text())
    for name, observed in (('first', first), ('second', second)):
        if found := differences(expected, observed):
            raise SystemExit(f'{name} install differs from {EXPECTED.name} at {found}')
    catalog = differences({s: first[s] for s in CATALOG_SECTIONS}, {s: third[s] for s in CATALOG_SECTIONS})
    if catalog:
        raise SystemExit(f'a rolled-back accept changed the catalog sections at {catalog}')
    changed, reader, read_all = change_one_value(args.quickstart, args.second)
    mutation = check_mutation(second, changed)
    roles = {name: outcome.get('failure') or ('identical' if outcome['dump'] == changed else 'different')
             for name, outcome in (('module_reader', reader), ('pg_read_all_data', read_all))}
    if roles != {'module_reader': {'sqlstate': '42501', 'message': 'permission denied for table object'},
                 'pg_read_all_data': 'identical'}:
        raise SystemExit(f'dump under reader roles: {roles}')
    print(json.dumps({'identical': True, 'rolled_back_accept_catalog_identical': True, 'mutation': mutation,
                      **roles}))


if __name__ == '__main__':
    main()
