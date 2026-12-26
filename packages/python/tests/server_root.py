# SPDX-License-Identifier: MIT OR Apache-2.0
"""One folder per test run for PostgreSQL data; servers in it stop when the run ends or gets SIGTERM.

Usage: server_root.py CMD... runs CMD with such a folder, named in TRUSS_TEST_SERVER_ROOT.
CMD must not read from the terminal.
"""
import atexit
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback

_VARIABLE = 'TRUSS_TEST_SERVER_ROOT'


def server_root(parent=None):
    """The run's folder. The first process to ask owns it; its children inherit it."""
    if not os.environ.get(_VARIABLE):
        if parent is None:
            parent = Path(tempfile.gettempdir()).resolve()
            if len(os.fsencode(parent / 'truss-tests-XXXXXXXX/host-XXXXXXXX/pgdata/.s.PGSQL.5432')) >= 104:
                parent = Path('/tmp').resolve()
        os.environ[_VARIABLE] = tempfile.mkdtemp(prefix='truss-tests-', dir=parent)
        atexit.register(_close, Path(os.environ[_VARIABLE]))
        signal.signal(signal.SIGTERM, _interrupt)
    return Path(os.environ[_VARIABLE])


def run(command, **variables):
    """The exit status of a command in its own process group, which is killed if this process is interrupted."""
    server_root()
    with subprocess.Popen(command, env=dict(os.environ, **variables), process_group=0) as child:
        try:
            return child.wait()
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _interrupt(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def _close(root):
    """Python ignores an exception in an exit handler, so a failed cleanup sets the exit status itself."""
    try:
        _remove(root)
    except BaseException:
        traceback.print_exc()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)


def _remove(root):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    deadline = time.monotonic() + 30
    while servers := _servers(root):
        if time.monotonic() > deadline:
            raise RuntimeError(f'PostgreSQL did not stop; kept {root}')
        for pid, command in servers:
            if f'postgres -D {root}/' in command:
                try:
                    os.kill(pid, signal.SIGQUIT)
                except ProcessLookupError:
                    pass
        time.sleep(0.1)
    shutil.rmtree(root)


def _servers(root):
    """Processes that run a server in the folder or are about to: postgres, pg_ctl and initdb."""
    listing = subprocess.run(['ps', '-axww', '-o', 'pid=', '-o', 'command='], capture_output=True, text=True, check=True)
    processes = (line.split(None, 1) for line in listing.stdout.splitlines())
    return [(int(pid), command) for pid, command in processes
            if re.search(rf'\b(postgres|pg_ctl|initdb)\b.*{re.escape(str(root))}/', command)]


if __name__ == '__main__':
    sys.exit(run(sys.argv[1:]))
