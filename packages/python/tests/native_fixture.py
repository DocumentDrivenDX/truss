# SPDX-License-Identifier: MIT OR Apache-2.0
"""One PostgreSQL server per test process, which hands out one fresh database at a time."""
from functools import cache
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import parse_qs, urlparse
import uuid

import psycopg
from psycopg import sql
from truss import LocalPostgres
from server_root import server_root


def evidence_directory():
    root = Path(__file__).resolve().parents[3] / 'docs/helix/04-build/evidence/design-audit'
    directory = Path(os.environ.get('TRUSS_NATIVE_EVIDENCE_DIR', str(root))).resolve()
    if not directory.is_relative_to(root.resolve()) or not directory.is_dir():
        raise RuntimeError('Native evidence destination must exist under design-audit')
    return directory


def connect(uri, *, timeout=10):
    import pg8000.native
    parsed = urlparse(uri)
    options = parse_qs(parsed.query)
    return pg8000.native.Connection(user=parsed.username or 'postgres',
        database=parsed.path.lstrip('/'),
        unix_sock=str(Path(options['host'][0]) / f'.s.PGSQL.{options["port"][0]}'),
        ssl_context=False, timeout=timeout)


def own_server():
    """A server for a test that changes, crashes, restarts or measures the server itself."""
    return LocalPostgres(Path(tempfile.mkdtemp(prefix='own-', dir=server_root())) / 'data')


def _inventory(admin):
    return [admin.execute(query).fetchall() for query in (
        'SELECT datname, datdba, datistemplate, datallowconn, datconnlimit FROM pg_database ORDER BY datname',
        'SELECT rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolcanlogin, rolreplication, '
        'rolbypassrls, rolconnlimit, rolconfig FROM pg_roles ORDER BY rolname',
        'SELECT roleid, member, grantor, admin_option, inherit_option, set_option '
        'FROM pg_auth_members ORDER BY roleid, member, grantor')]


@cache
def _shared_server():
    server = LocalPostgres(Path(tempfile.mkdtemp(prefix='shared-', dir=server_root())) / 'data').__enter__()
    uri = server.info.connection_uri
    with psycopg.connect(uri, autocommit=True) as admin:
        admin.execute('ALTER SYSTEM SET autovacuum = off')
        admin.execute('SELECT pg_reload_conf()')
        deadline = time.monotonic() + 5
        while admin.execute('SHOW autovacuum').fetchone() != ('off',):
            if time.monotonic() >= deadline:
                raise RuntimeError('Shared server did not reload its settings')
            time.sleep(0.02)
        return uri, _inventory(admin)


class DatabaseFixture:
    """A fresh database; close() drops it and every database and role added since it was made."""

    def __init__(self):
        self.server_uri, self.baseline = _shared_server()
        self.admin = psycopg.connect(self.server_uri, autocommit=True,
                                     options='-c statement_timeout=45000 -c lock_timeout=5000')
        self.name = 'truss_test_' + uuid.uuid4().hex
        self.role = 'fixture_owner_' + uuid.uuid4().hex
        self.connection_uri = self.server_uri.replace('@/postgres?', f'@/{self.name}?')
        self.socket_directory = Path(parse_qs(urlparse(self.server_uri).query)['host'][0])
        if _inventory(self.admin) != self.baseline:
            self.admin.close()
            raise RuntimeError('The shared server still has databases or roles of another test')
        try:
            self.admin.execute(f'CREATE ROLE {self.role} NOLOGIN')
            self.admin.execute(f'CREATE DATABASE {self.name} OWNER {self.role}')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.admin.closed:
            return
        with self.admin:
            databases, roles = ({row[0] for row in now} - {row[0] for row in before}
                                for now, before in zip(_inventory(self.admin)[:2], self.baseline))
            for database in databases:
                self.admin.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))
            if roles:
                names = sql.SQL(',').join(map(sql.Identifier, roles))
                self.admin.execute(sql.SQL('DROP OWNED BY {}').format(names))
                self.admin.execute(sql.SQL('DROP ROLE {}').format(names))
            if _inventory(self.admin) != self.baseline:
                raise RuntimeError('Shared server did not return to its first databases and roles')


def class_database(cls):
    """A fresh database for one unittest class."""
    fixture = DatabaseFixture()
    cls.addClassCleanup(fixture.close)
    return fixture
