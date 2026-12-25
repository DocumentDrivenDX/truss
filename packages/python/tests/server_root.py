# SPDX-License-Identifier: MIT OR Apache-2.0
"""One folder per test run for PostgreSQL data; servers in it stop when the run ends or gets SIGTERM."""
import atexit
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time

_VARIABLE = 'TRUSS_TEST_SERVER_ROOT'


def server_root():
    """The run's folder. The first process to ask owns it; its children inherit it."""
    if _VARIABLE not in os.environ:
        os.environ[_VARIABLE] = tempfile.mkdtemp(prefix='truss-tests-', dir=Path('/tmp').resolve())
        atexit.register(_remove, Path(os.environ[_VARIABLE]))
        signal.signal(signal.SIGTERM, _interrupt)
    return Path(os.environ[_VARIABLE])


def _interrupt(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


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
