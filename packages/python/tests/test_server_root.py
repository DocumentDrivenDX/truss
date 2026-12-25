# SPDX-License-Identifier: MIT OR Apache-2.0
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
import unittest

PROGRAM = '''
import sys
from native_fixture import DatabaseFixture
fixture = DatabaseFixture()
print(fixture.admin.execute('SHOW data_directory').fetchone()[0], flush=True)
sys.stdin.read()
'''


class ServerRootTests(unittest.TestCase):
    def test_shared_server_stops_when_its_run_exits_or_gets_sigterm(self):
        environment = {name: value for name, value in os.environ.items() if name != 'TRUSS_TEST_SERVER_ROOT'}
        for ending in ('exit', 'SIGTERM'):
            with self.subTest(ending=ending), subprocess.Popen(
                    [sys.executable, '-c', PROGRAM], cwd=Path(__file__).parent, env=environment, text=True,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as run:
                try:
                    started = select.select([run.stdout], [], [], 120)[0] and run.stdout.readline().strip()
                    if not started:
                        run.terminate()
                        self.fail(f'the server did not start: {run.communicate(timeout=60)[1]}')
                    data = Path(started)
                    postmaster = int((data / 'postmaster.pid').read_text().splitlines()[0])
                    if ending == 'SIGTERM':
                        run.send_signal(signal.SIGTERM)
                    run.communicate(timeout=60)
                    deadline = time.monotonic() + 5
                    with self.assertRaises(ProcessLookupError):
                        while time.monotonic() < deadline:
                            os.kill(postmaster, 0)
                            time.sleep(0.05)
                    self.assertFalse(data.parents[1].exists())
                finally:
                    run.kill()


if __name__ == '__main__':
    unittest.main()
