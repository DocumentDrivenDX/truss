# SPDX-License-Identifier: MIT OR Apache-2.0
"""Server version admission: the baseline's major at or above its minor."""
import unittest
from truss._server_profile import server_version_admitted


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


if __name__ == '__main__':
    unittest.main()
