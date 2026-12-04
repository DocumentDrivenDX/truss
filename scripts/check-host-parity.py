#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""End-to-end parity across the host CLIs (STP-050 US-050-AC3, AC6).

Usage, under scripts/with-host-test-cluster.py:

    check-host-parity.py --cli truss=PATH --cli truss-py=PATH \
        --cli truss-ts="bun hosts/typescript/bin/truss-ts.ts" --cli truss-go=PATH

Every CLI implements CONTRACT-015 §Host CLI. For each database fixture the
script runs every CLI, then requires identical canonical outcome JSON and exit
codes. It also checks the CLI cases (unreachable database, no configuration,
unknown operation, refused input) and that no password reaches the output.
Reads TRUSS_TEST_DATABASE_URL (the admin URL). Needs psycopg for fixtures.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit, parse_qs, urlencode

import psycopg

PASSWORD = 'parity-secret-do-not-print'

FIXTURES = {
    'empty': [],
    'partial': [
        'CREATE SCHEMA truss',
        'CREATE TABLE truss.schema_head(rev text)',
        'CREATE TABLE truss.schema_rev(rev text) PARTITION BY LIST (rev)',
        'CREATE VIEW truss.object AS SELECT 1 AS id',
    ],
    'namespace_only': ['CREATE SCHEMA truss'],
    'decoy': ['CREATE SCHEMA other', 'CREATE TABLE other.schema_head(rev text)'],
}


def database_url(admin: str, database: str, password: str | None = None, host: str | None = None) -> str:
    parts = urlsplit(admin)
    query = parse_qs(parts.query)
    if host is not None:
        query['host'] = [host]
    user = parts.username or 'postgres'
    netloc = f'{user}:{password}@' if password else f'{user}@'
    netloc += parts.hostname or ''
    if parts.port:
        netloc += f':{parts.port}'
    return urlunsplit((parts.scheme, netloc, '/' + database, urlencode(query, doseq=True), ''))


def run_cli(command: list[str], args: list[str], env: dict) -> tuple[int, str, str]:
    done = subprocess.run(command + args, capture_output=True, text=True, env=env, timeout=120)
    return done.returncode, done.stdout, done.stderr


def canonical(stdout: str) -> str | None:
    lines = stdout.splitlines()
    if len(lines) != 1:
        return None
    try:
        return json.dumps(json.loads(lines[0]), sort_keys=True, separators=(',', ':'))
    except ValueError:
        return None


def no_pg_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.startswith('PG')}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--cli', action='append', required=True, metavar='NAME=COMMAND')
    clis = {}
    for item in parser.parse_args().cli:
        name, _, command = item.partition('=')
        clis[name] = shlex.split(command)
    admin = os.environ.get('TRUSS_TEST_DATABASE_URL')
    if not admin:
        print('TRUSS_TEST_DATABASE_URL is required', file=sys.stderr)
        return 3
    failures = []

    def compare(case: str, args: list[str], env: dict, expect_exit: int, expect: dict | None = None):
        observed = {}
        for name, command in clis.items():
            code, out, err = run_cli(command, args, env)
            if PASSWORD in out or PASSWORD in err:
                failures.append(f'{case}: {name} printed the password')
            body = canonical(out) if expect_exit != 3 else ''
            if body is None:
                failures.append(f'{case}: {name} did not print one JSON line: {out!r} {err.strip()!r}')
            observed[name] = (code, body)
            if code != expect_exit:
                failures.append(f'{case}: {name} exited {code}, expected {expect_exit}: {out.strip()} {err.strip()}')
        if len(set(observed.values())) > 1:
            failures.append(f'{case}: hosts differ: {json.dumps(observed, indent=1)}')
        sample = next(iter(observed.values()))[1]
        if expect is not None and sample:
            got = json.loads(sample)
            for key, value in expect.items():
                if got.get(key) != value:
                    failures.append(f'{case}: {key}={got.get(key)!r}, expected {value!r}')
        print(f'{case}: {"ok" if not any(f.startswith(case + ":") for f in failures) else "FAIL"} '
              f'(exit {next(iter(observed.values()))[0]})')
        return sample

    with psycopg.connect(admin, autocommit=True) as conn:
        for fixture, statements in FIXTURES.items():
            database = f'truss_parity_{fixture}'
            conn.execute(f'DROP DATABASE IF EXISTS {database}')
            conn.execute(f'CREATE DATABASE {database}')
            try:
                with psycopg.connect(database_url(admin, database), autocommit=True) as db:
                    for statement in statements:
                        db.execute(statement)
                url = database_url(admin, database, password=PASSWORD)
                env = no_pg_env()
                sample = compare(fixture, ['inspect-installation', '--database-url', url], env, 0,
                                 {'outcome': 'ok'})
                if fixture == 'partial' and sample:
                    kinds = {r['name']: r['kind'] for r in json.loads(sample)['value']['relations']}
                    if (kinds['schema_head'], kinds['schema_rev'], kinds['object']) != ('r', 'p', 'v'):
                        failures.append(f'partial: unexpected kinds {kinds}')
                if fixture == 'decoy' and sample and json.loads(sample)['value']['namespace_present']:
                    failures.append('decoy: another schema reported as the truss namespace')
                if fixture == 'empty':
                    pg_env = dict(env, PGHOST=parse_qs(urlsplit(admin).query)['host'][0],
                                  PGUSER='postgres', PGDATABASE=database, PGPASSWORD=PASSWORD)
                    compare('pg_env', ['inspect-installation'], pg_env, 0, {'outcome': 'ok'})
                    compare('refused_input', ['inspect-installation', '--database-url', url,
                                              '--input', '{"unexpected":1}'], env, 2,
                            {'outcome': 'refused'})
            finally:
                conn.execute(f'DROP DATABASE IF EXISTS {database}')

    unreachable = database_url(admin, 'postgres', password=PASSWORD, host='/nonexistent-truss-socket-dir')
    compare('unreachable', ['inspect-installation', '--database-url', unreachable], no_pg_env(), 1,
            {'outcome': 'error', 'class': 'connection_failed'})
    compare('unconfigured', ['inspect-installation'], no_pg_env(), 3)
    compare('unknown_operation', ['no-such-operation', '--database-url', unreachable], no_pg_env(), 3)
    compare('bad_input', ['inspect-installation', '--database-url', unreachable, '--input', '{'],
            no_pg_env(), 3)

    for failure in failures:
        print('FAIL', failure, file=sys.stderr)
    print(f'{len(clis)} CLIs: {"parity holds" if not failures else f"{len(failures)} failure(s)"}')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
