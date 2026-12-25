# SPDX-License-Identifier: MIT OR Apache-2.0
"""One folder per test run for PostgreSQL data; servers in it stop when the run ends or gets SIGTERM."""
import atexit
import os
from pathlib import Path
import shutil
import signal
import tempfile
import time

_VARIABLE = 'TRUSS_TEST_SERVER_ROOT'


def server_root():
    """The run's folder. The first process to ask owns it; its children inherit it."""
    if _VARIABLE not in os.environ:
        os.environ[_VARIABLE] = tempfile.mkdtemp(prefix='truss-tests-', dir='/tmp')
        atexit.register(_remove, Path(os.environ[_VARIABLE]))
        signal.signal(signal.SIGTERM, _interrupt)
    return Path(os.environ[_VARIABLE])


def _interrupt(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def _remove(root):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    stopping = []
    for folder, folders, files in os.walk(root):
        if 'PG_VERSION' in files:
            folders.clear()
        if 'postmaster.pid' in files:
            marker = Path(folder) / 'postmaster.pid'
            pid = marker.read_text().partition('\n')[0]
            if pid.isdigit():
                try:
                    os.kill(int(pid), signal.SIGQUIT)
                except ProcessLookupError:
                    continue
                stopping.append(marker)
    deadline = time.monotonic() + 30
    while any(marker.exists() for marker in stopping):
        if time.monotonic() > deadline:
            raise RuntimeError(f'PostgreSQL did not stop; kept {root}')
        time.sleep(0.05)
    shutil.rmtree(root)
