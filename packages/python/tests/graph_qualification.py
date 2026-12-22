# SPDX-License-Identifier: MIT OR Apache-2.0
"""Graph interface qualification run against a host-supplied PostgreSQL (CONTRACT-016 "Qualifying a server").

The run takes an installer connection to a fresh database and a login for an ordinary person.
It installs Truss, registers a two-type graph catalog, grants module access, runs the scoped
closure check and exercises every graph operation, including the string property limit. It
returns one JSON receipt; ``passed`` is true only if every step passed.

    TRUSS_QUALIFY_ADMIN_URI=... TRUSS_QUALIFY_PERSON_URI=... \\
        python graph_qualification.py --tolerated-grantee ROLE ... --receipt receipt.json

Run it only against a disposable database: it installs Truss and creates two NOLOGIN roles.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import platform
import sys
from importlib import metadata

import psycopg
from psycopg import sql

from truss import (CatalogDocument, CatalogRuntimeConfiguration, ModuleAccessGrant, Ok, adopt_psycopg_host,
                   create_reference_assembly)
from truss.contracts import TextValue
from truss.graph import (EdgePageResult, EdgeType, ExpectAbsent, ExpectVersion, FeedPage, GraphApplied, GraphEdge,
                         GraphInterface, GraphNotFound, GraphObject, GraphRefused, NodeRef, NodeType, PutEdge, PutObject,
                         RevisionPage)
from truss.graph_closure import inspect_graph_closure

CATALOG = Path(__file__).with_name('fixtures') / 'graph-qualification.umf.json'
DOCUMENT = NodeType('gq', 'docs', 'Document')
LINK = EdgeType('gq', 'docs', 'links')
MINIMUM_SERVER_VERSION = 180006
ATLAS_BODY_BYTES = 300_000
LARGEST_ACCEPTED_BYTES = 1_000_000
GROUP_INPUT_LIMIT = 1_048_576
OPTIONS = '-c statement_timeout=60000'


class StepFailed(Exception):
    pass


def check(condition, message):
    if not condition:
        raise StepFailed(message)


def success(result):
    check(isinstance(result, Ok), f'operation failed: {result!r}'[:2000])
    return result.value


def body(size):
    """Markdown-like UTF-8 text of exactly ``size`` bytes, with multibyte characters, quotes and line ends."""
    line = '## Section "é" — a line of document text with ünïcode and a tab\t.\n'
    unit = line.encode()
    text = line * (size // len(unit))
    return text + 'x' * (size - len(text.encode()))


def escaped_size(text):
    """UTF-8 bytes of ``text`` inside a JSON string: the unit the group input limit counts."""
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


def body_escaped(size):
    """A ``body`` whose JSON-escaped size is exactly ``size`` bytes."""
    raw = size
    while escaped_size(body(raw)) > size:
        raw -= escaped_size(body(raw)) - size
    text = body(raw)
    return text + 'x' * (size - escaped_size(text))


def value_text(values, name):
    found = dict(values).get(name)
    return None if found is None else found.text


@contextmanager
def transaction(connection, *, read_only=False):
    connection.execute('BEGIN READ ONLY' if read_only else 'BEGIN')
    host = adopt_psycopg_host(connection, statement_timeout_ms=30000, operation_timeout_ms=60000)
    try:
        tx = success(host.adopt_transaction(access_mode='read_only' if read_only else 'read_write'))
        yield success(create_reference_assembly(CatalogRuntimeConfiguration(), host)), tx, host
    except BaseException:
        if host.detach():
            connection.rollback()
        else:
            connection.close()
        raise
    else:
        if not host.detach():
            connection.close()
            raise StepFailed('Truss host release unavailable; connection closed')
        connection.commit()


def environment(admin):
    row = admin.execute("""SELECT current_setting('server_version'), current_setting('server_version_num')::int,
        session_user, r.rolsuper, r.rolcreaterole, d.oid::text, current_database()
        FROM pg_catalog.pg_roles r, pg_catalog.pg_database d
        WHERE r.rolname = session_user AND d.datname = current_database()""").fetchone()
    triggers = admin.execute("""SELECT e.evtname, e.evtevent, pg_catalog.pg_get_userbyid(e.evtowner), e.evtfoid::regproc::text
        FROM pg_catalog.pg_event_trigger e WHERE e.evtenabled <> 'D' ORDER BY e.evtname""").fetchall()
    return {'serverVersion': row[0], 'serverVersionNum': row[1], 'installer': row[2], 'installerSuperuser': row[3],
            'installerCreateRole': row[4], 'databaseOid': row[5], 'database': row[6],
            'eventTriggers': [list(t) for t in triggers]}


def versions():
    found = {'python': platform.python_version(), 'psycopg': psycopg.__version__, 'libpq': psycopg.pq.version()}
    for name in ('umf-truss', 'umf-weft'):
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            found[name] = None
    return found


def qualify(admin, person, *, tolerated_grantees=(), role_prefix='truss_qualify'):
    """Run every step on autocommit connections ``admin`` (installer) and ``person``; return the receipt."""
    receipt = {'profile': 'truss.graph-qualification/0.1', 'versions': versions(), 'steps': [], 'passed': False}
    documents = (CatalogDocument('gq', 'r1', CATALOG.read_bytes()),)
    reader, writer = f'{role_prefix}_reader', f'{role_prefix}_writer'
    person_role = person.execute('SELECT session_user').fetchone()[0]
    state = {}

    def server():
        found = environment(admin)
        receipt['server'] = found
        check(found['serverVersionNum'] >= MINIMUM_SERVER_VERSION, f'PostgreSQL {found["serverVersion"]} is below 18.6 (ADR-012)')
        check(found['serverVersionNum'] < 190000, f'PostgreSQL {found["serverVersion"]} is not 18.x (ADR-012)')
        check(admin.execute("SELECT to_regnamespace('truss') IS NULL").fetchone()[0], 'schema truss already exists; use a fresh database')
        return {'serverVersion': found['serverVersion'], 'eventTriggers': len(found['eventTriggers'])}

    def install():
        with transaction(admin) as (assembly, tx, _):
            installed = success(assembly.install_in_transaction(tx, tolerated_grantees=tuple(tolerated_grantees)))
            check(type(installed).__name__ == 'PendingCatalogInstallation', f'install refused: {installed!r}')
        state['registrar'] = installed.registrar_role
        with transaction(admin, read_only=True) as (assembly, tx, _):
            status = success(assembly.status_in_transaction(tx))
        check(status.installed is True, 'installation not confirmed after commit')
        return {'releaseId': status.release_id, 'ownerRole': installed.owner_role, 'registrarRole': installed.registrar_role,
                'toleratedGrantees': list(tolerated_grantees)}

    def roles():
        for role in (reader, writer):
            admin.execute(sql.SQL('CREATE ROLE {} NOLOGIN').format(sql.Identifier(role)))
        admin.execute(sql.SQL('GRANT {} TO {} WITH SET FALSE').format(sql.Identifier(state['registrar']), sql.Identifier(person_role)))
        return {'reader': reader, 'writer': writer, 'person': person_role}

    def catalog():
        with transaction(person) as (assembly, tx, _):
            prepared = assembly.prepare_catalog(documents)
            accepted = success(assembly.accept_in_transaction(tx, prepared, request_key='graph-qualification'))
        return {'accepted': type(accepted).__name__}

    def module_access():
        with transaction(admin) as (assembly, tx, _):
            success(assembly.configure_module_access_in_transaction(tx, (ModuleAccessGrant('gq', 'docs', reader, writer),)))
        admin.execute(sql.SQL('GRANT {}, {} TO {} WITH SET FALSE').format(sql.Identifier(reader), sql.Identifier(writer), sql.Identifier(person_role)))
        admin.execute(sql.SQL('REVOKE {} FROM {}').format(sql.Identifier(state['registrar']), sql.Identifier(person_role)))
        return {}

    def closure():
        admin.execute('BEGIN')
        try:
            report = inspect_graph_closure(admin, reader_roles=(reader,), writer_roles=(writer,), caller_roles=(person_role,))
        finally:
            admin.rollback()
        check(report.passed, 'closure check failed: ' + '; '.join(report.problems)[:4000])
        return {'problems': list(report.problems)}

    def graph(tx_assembly):
        return GraphInterface(tx_assembly, documents=documents)

    atlas = body(ATLAS_BODY_BYTES)
    largest = body_escaped(LARGEST_ACCEPTED_BYTES)

    def write():
        operations = (
            PutObject(type=DOCUMENT, key=('a.md',), values=(('path', 'a.md'), ('body', atlas)), expected=ExpectAbsent()),
            PutObject(type=DOCUMENT, key=('b.md',), values=(('path', 'b.md'), ('body', 'short')), expected=ExpectAbsent()),
            PutEdge(type=LINK, key=('a-b',), source=NodeRef(DOCUMENT, ('a.md',)), target=NodeRef(DOCUMENT, ('b.md',)),
                    values=(('id', 'a-b'), ('note', 'cites')), expected=ExpectAbsent()),
        )
        state['operations'] = operations
        with transaction(person) as (assembly, tx, _):
            applied = success(graph(assembly).apply(tx, operations, request_id='graph-qualification-write', actor='qualifier'))
        check(isinstance(applied, GraphApplied), f'write refused: {applied!r}')
        check([r.outcome for r in applied.results] == ['created'] * 3, f'unexpected outcomes {applied.results!r}')
        state['applied'] = applied
        return {'revision': applied.revision}

    def replay():
        with transaction(person) as (assembly, tx, _):
            again = success(graph(assembly).apply(tx, state['operations'], request_id='graph-qualification-write', actor='qualifier'))
        check(isinstance(again, GraphApplied) and again.replayed, f'replay did not return the original result: {again!r}')
        check(again.results == state['applied'].results, 'replayed results differ')
        return {}

    def reads():
        with transaction(person, read_only=True) as (assembly, tx, _):
            g = graph(assembly)
            node = success(g.read_object_by_key(tx, node_type=DOCUMENT, key=('a.md',)))
            check(isinstance(node, GraphObject) and value_text(node.values, 'body') == atlas, 'node body did not round-trip exactly')
            edge = success(g.read_edge_by_key(tx, edge_type=LINK, key=('a-b',)))
            check(isinstance(edge, GraphEdge) and edge.target == NodeRef(DOCUMENT, (TextValue(kind='string', text='b.md'),)), f'edge read {edge!r}'[:500])
            page = success(g.list_incident_edges(tx, node_type=DOCUMENT, key=('b.md',), direction='in'))
            check(isinstance(page, EdgePageResult) and len(page.edges) == 1, f'neighborhood {page!r}'[:500])
            history = success(g.entity_revisions(tx, node_type=DOCUMENT, key=('a.md',)))
            check(isinstance(history, RevisionPage) and value_text(history.revisions[0].values, 'body') == atlas, 'history did not return the body')
            feed = success(g.read_feed_after(tx))
            check(isinstance(feed, FeedPage), f'feed {feed!r}'[:500])
            bodies = [value_text(c.values, 'body') for t in feed.transactions for c in t.changes if c.type == DOCUMENT]
            check(atlas in bodies, 'feed did not return the body')
        return {'feedTransactions': len(feed.transactions)}

    def string_limit():
        with transaction(person) as (assembly, tx, _):
            g = graph(assembly)
            put = lambda text, expected: g.apply(tx, (PutObject(type=DOCUMENT, key=('a.md',), values=(('path', 'a.md'), ('body', text)),
                                                                expected=expected),), actor='qualifier')
            accepted = success(put(largest, ExpectVersion(1)))
            check(isinstance(accepted, GraphApplied), f'a {LARGEST_ACCEPTED_BYTES}-byte escaped body was refused: {accepted!r}'[:500])
            refused = success(put('x' * GROUP_INPUT_LIMIT, ExpectVersion(2)))
            check(isinstance(refused, GraphRefused) and refused.kind == 'invalid', f'a {GROUP_INPUT_LIMIT}-byte body was not refused: {refused!r}'[:500])
            node = success(g.read_object_by_key(tx, node_type=DOCUMENT, key=('a.md',)))
            check(node.version == 2 and value_text(node.values, 'body') == largest, 'refused write changed the node')
        return {'accepted': LARGEST_ACCEPTED_BYTES, 'refused': GROUP_INPUT_LIMIT, 'refusal': refused.detail}

    def after_limit():
        with transaction(person, read_only=True) as (assembly, tx, _):
            node = success(graph(assembly).read_object_by_key(tx, node_type=DOCUMENT, key=('a.md',)))
        check(isinstance(node, GraphObject) and node.version == 2 and value_text(node.values, 'body') == largest,
              'the committed largest body did not round-trip')
        missing = None
        with transaction(person, read_only=True) as (assembly, tx, _):
            missing = success(graph(assembly).read_object_by_key(tx, node_type=DOCUMENT, key=('absent.md',)))
        check(isinstance(missing, GraphNotFound), 'absent key was found')
        return {}

    for name, step in (('server', server), ('install', install), ('roles', roles), ('catalog', catalog),
                       ('module_access', module_access), ('closure', closure), ('write', write), ('replay', replay),
                       ('reads', reads), ('string_limit', string_limit), ('after_limit', after_limit)):
        try:
            detail = step()
        except Exception as error:
            receipt['steps'].append({'step': name, 'outcome': 'failed', 'detail': f'{type(error).__name__}: {error}'[:4000]})
            return receipt
        receipt['steps'].append({'step': name, 'outcome': 'passed', 'detail': detail})
    receipt['passed'] = True
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--tolerated-grantee', action='append', default=[], metavar='ROLE',
                        help='Platform role whose grants on new objects the install keeps (CONTRACT-008); repeat as needed')
    parser.add_argument('--role-prefix', default='truss_qualify')
    parser.add_argument('--receipt', type=Path, help='Also write the receipt to this file')
    args = parser.parse_args()
    admin_uri, person_uri = os.environ.get('TRUSS_QUALIFY_ADMIN_URI'), os.environ.get('TRUSS_QUALIFY_PERSON_URI')
    if not admin_uri or not person_uri:
        parser.error('Set TRUSS_QUALIFY_ADMIN_URI (installer) and TRUSS_QUALIFY_PERSON_URI (an ordinary login)')
    with psycopg.connect(admin_uri, autocommit=True, options=OPTIONS) as admin, \
            psycopg.connect(person_uri, autocommit=True, options=OPTIONS) as person:
        receipt = qualify(admin, person, tolerated_grantees=tuple(args.tolerated_grantee), role_prefix=args.role_prefix)
    text = json.dumps(receipt, indent=2)
    if args.receipt:
        args.receipt.write_text(text + '\n')
    print(text)
    sys.exit(0 if receipt['passed'] else 1)


if __name__ == '__main__':
    main()
