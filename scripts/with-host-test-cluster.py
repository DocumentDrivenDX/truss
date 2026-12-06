#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Run a command against a fresh, owned PostgreSQL cluster (CONTRACT-015).

Usage: with-host-test-cluster.py -- CMD...

Starts a cluster in a new temporary directory on a Unix socket only (no TCP
listener), exports TRUSS_TEST_DATABASE_URL (the admin URL for the `postgres`
database), runs CMD, then stops the cluster and deletes its directory. Tests
create and drop their own databases.

The cluster comes from pgserver when it is importable. Otherwise, set
TRUSS_PG_BIN to a directory holding `initdb` and `pg_ctl` (for example
/usr/lib/postgresql/16/bin on a Linux CI runner).
"""
import os
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import quote


def _pg_bin_cluster(root: str, bindir: str):
    data, socket_dir = os.path.join(root, 'pgdata'), os.path.join(root, 'socket')
    os.mkdir(socket_dir)
    subprocess.run([os.path.join(bindir, 'initdb'), '-D', data, '-U', 'postgres', '-A', 'trust',
                    '--no-sync', '-E', 'UTF8'], check=True, stdout=subprocess.DEVNULL)
    options = f"-c listen_addresses='' -k {socket_dir} -c fsync=off"
    subprocess.run([os.path.join(bindir, 'pg_ctl'), '-D', data, '-o', options, '-w',
                    '-l', os.path.join(root, 'log'), 'start'], check=True, stdout=subprocess.DEVNULL)

    def stop():
        subprocess.run([os.path.join(bindir, 'pg_ctl'), '-D', data, '-m', 'immediate', 'stop'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f'postgresql://postgres@/postgres?host={quote(socket_dir)}', stop


def main() -> int:
    if '--' not in sys.argv or sys.argv.index('--') == len(sys.argv) - 1:
        print(__doc__, file=sys.stderr)
        return 3
    command = sys.argv[sys.argv.index('--') + 1:]
    root = tempfile.mkdtemp(prefix='truss-host-test-')
    stop = None
    try:
        bindir = os.environ.get('TRUSS_PG_BIN')
        if bindir:
            url, stop = _pg_bin_cluster(root, bindir)
        else:
            import pgserver
            server = pgserver.get_server(os.path.join(root, 'pgdata'), cleanup_mode='delete')
            url, stop = server.get_uri('postgres'), server.cleanup
        env = dict(os.environ, TRUSS_TEST_DATABASE_URL=url)
        return subprocess.run(command, env=env).returncode
    finally:
        if stop is not None:
            stop()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
