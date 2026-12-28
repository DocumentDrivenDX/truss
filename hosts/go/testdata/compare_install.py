# SPDX-License-Identifier: MIT OR Apache-2.0
"""Compare the Go database with a separate Python reference installation."""
from hashlib import sha256
import json
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import UUID

import pgserver
import psycopg
from truss import CatalogDocument, LocalPostgres, ModuleAccessGrant
from truss._initialization_custody import relation, verify_stored
from truss.catalog_runtime import _release

STATEMENT_MS = 30000  # the host requires the connection's own statement_timeout to be no looser

def success(result):
    from truss import Ok
    if not isinstance(result, Ok):
        raise RuntimeError(f'Truss operation failed: {result!r}')
    return result.value


@contextmanager
def transaction(connection):
    from truss import CatalogRuntimeConfiguration, adopt_psycopg_host, create_reference_assembly
    connection.execute('BEGIN READ WRITE')
    host = adopt_psycopg_host(connection, statement_timeout_ms=STATEMENT_MS, operation_timeout_ms=60000)
    yield success(create_reference_assembly(CatalogRuntimeConfiguration(), host)), success(host.adopt_transaction(access_mode='read_write'))
    if not host.detach():
        raise RuntimeError('Truss host release unavailable')
    connection.commit()


def reference(uri, document):
    with psycopg.connect(uri, autocommit=True, options='-cstatement_timeout=30000') as admin:
        with transaction(admin) as (assembly, tx):
            success(assembly.install_in_transaction(
                tx, key_reuse='allow', owner_role='truss_local_owner',
                registrar_role='truss_local_registration'))
        admin.execute('CREATE ROLE truss_local_graph LOGIN; CREATE ROLE truss_local_registrar LOGIN;'
                      'CREATE ROLE truss_local_writer; CREATE ROLE truss_local_reader;'
                      'GRANT truss_local_registration TO truss_local_registrar WITH SET FALSE;'
                      'GRANT truss_local_reader,truss_local_writer TO truss_local_graph WITH SET FALSE')
        with psycopg.connect(uri, autocommit=True, user='truss_local_registrar',
                             options='-cstatement_timeout=30000') as registrar:
            with transaction(registrar) as (assembly, tx):
                prepared = assembly.prepare_catalog((CatalogDocument('docs', 'r1', document),))
                success(assembly.accept_in_transaction(tx, prepared, request_key='setup'))
        with transaction(admin) as (assembly, tx):
            grant = ModuleAccessGrant('docs', 'docs', 'truss_local_reader', 'truss_local_writer')
            success(assembly.configure_module_access_in_transaction(tx, (grant,)))


def snapshot(db, dsn):
    binaries = Path(pgserver.__file__).parent / 'pginstall/bin'
    schema = subprocess.check_output([binaries / 'pg_dump', '--schema-only', '--schema=truss',
                                      '--restrict-key=parity', '--dbname', dsn], text=True)
    role_dump = subprocess.check_output([binaries / 'pg_dumpall', '--roles-only',
                                         '--restrict-key=parity', '--dbname', dsn], text=True)
    result = {'schema': schema, 'roles': sorted(line for line in role_dump.splitlines()
                                               if 'truss_local_' in line)}
    db.execute("SET TIME ZONE 'UTC'")
    manifest, digest, _ = _release()
    with db.cursor() as cur:
        verify_stored(cur, dict(manifest=manifest, sha256=digest), relation(cur))
    # Even a rolled-back CREATE ROLE consumes an OID. Compare role identities.
    roles = dict(db.execute("SELECT oid::text,rolname FROM pg_roles"))
    for (name,) in db.execute("SELECT tablename FROM pg_tables WHERE schemaname='truss'"):
        rows = db.execute(f'SELECT to_jsonb(t) FROM ONLY truss."{name}" t').fetchall()
        for (row,) in rows:
            if name == 'runtime_initialization_custody':
                # Independently verified against this database above.
                continue
            if name == 'catalog_acceptance_report':
                raw = bytes.fromhex(row.pop('report_bytes')[2:])
                report = json.loads(raw)
                assert db.execute('SELECT report_sha256 FROM truss.catalog_registration_request').fetchone()[0] == sha256(raw).digest()
                report['actorOid'] = roles[report['actorOid']]
                for k in ('registrationId', 'installationId', 'writerXid', 'acceptedAt'):
                    del report[k]
                row['report'] = report
            if name == 'runtime_feed_transaction_configuration':
                assert row.pop('writer_xid') == db.execute('SELECT writer_xid::text FROM truss.catalog_registration_request').fetchone()[0]
            if name == 'catalog_registration_request':
                del row['report_sha256'], row['writer_xid']
            for k in ('actor_oid', 'owner_oid', 'registrar_oid'):
                if k in row:
                    row[k] = roles[row[k]]
            for k in ('registration_id', 'installation_id', 'source_epoch', 'epoch'):
                if k in row:
                    assert UUID(row.pop(k)).version == 4
            if name == 'reader_catalog_validator_secret':
                assert len(bytes.fromhex(row.pop('secret')[2:])) == 32
            for k in ('genesis_at', 'accepted_at'):
                row.pop(k, None)
            result.setdefault(name, []).append(json.dumps(row, sort_keys=True))
    for value in result.values():
        if isinstance(value, list):
            value.sort()
    return result


os.environ["PGTZ"] = "UTC"
with tempfile.TemporaryDirectory(dir=os.environ.get('TRUSS_TEST_SERVER_ROOT')) as root, LocalPostgres(Path(root) / 'pg') as runtime:
    uri = runtime.info.connection_uri
    reference(uri, Path(sys.argv[2]).read_bytes())
    with psycopg.connect(uri) as db:
        expected = snapshot(db, uri)
    with psycopg.connect(sys.argv[1]) as db:
        actual = snapshot(db, sys.argv[1])
    assert expected.keys() == actual.keys()
    for key in expected:
        if expected[key] != actual[key]:
            import difflib
            diff = difflib.unified_diff(str(expected[key]).splitlines(), str(actual[key]).splitlines())
            raise AssertionError((key, '\n'.join(diff)[:1500]))
