# SPDX-License-Identifier: MIT OR Apache-2.0
"""Server and local runtime version admission: the floor's major at or above its floor."""
import unittest
from truss._server_profile import runtime_version_admitted, server_version_admitted


class ServerProfileTests(unittest.TestCase):
    def test_admission(self):
        for value in (180006, 180007, 180042, '180006', '180007'):
            with self.subTest(value=value):
                self.assertTrue(server_version_admitted(value))
        for value in (160015, 170011, 180005, 180000, 190000, 190006, '180005', '170000', '', 'x', '18.7', None, 180006.0, True, b'180006'):
            with self.subTest(value=value):
                self.assertFalse(server_version_admitted(value))

    def test_explicit_baseline(self):
        self.assertTrue(server_version_admitted('170012', '170011'))
        self.assertFalse(server_version_admitted(180000, '170011'))

    def test_runtime_version_admission(self):
        for value in ('18.6.1', '18.6.2', '18.7', '18.7.0', '18.7.1', '18.10.0', '18.6.1.post1', '18.6.1.1'):
            with self.subTest(value=value):
                self.assertTrue(runtime_version_admitted(value))
        for value in (
            '0.1.4+truss.pg16.15', '17.11.1', '18.5.9', '18.6', '18.6.0', '18.6.0.post1',
            '18.6.0.9', '19.0', '19.0.0', '18.6.1a1', '18.7.0rc1', '18.6.1.dev0',
            '018.6.1', '', 'bad', None, 18,
        ):
            with self.subTest(value=value):
                self.assertFalse(runtime_version_admitted(value))

    def test_runtime_version_explicit_floor(self):
        self.assertTrue(runtime_version_admitted('18.7.0', '18.7.0'))
        self.assertFalse(runtime_version_admitted('18.6.9', '18.7.0'))
        self.assertFalse(runtime_version_admitted('19.0.0', '18.7.0'))


if __name__ == '__main__':
    unittest.main()
