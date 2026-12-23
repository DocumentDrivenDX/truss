# SPDX-License-Identifier: MIT OR Apache-2.0
"""Current-policy query and disclosure report unavailable: UMF security evaluation has no native implementation."""
import unittest

from truss import prepare_current_disclosure_originals, prepare_current_query_originals
from truss._current_query_runtime import run_current_disclosure, run_current_query
from truss.execution import Ok
from truss.query import QueryUnavailable


class CurrentQueryUnavailableTests(unittest.TestCase):
    def test_routes_report_unavailable_without_touching_the_host(self):
        class NoHost:
            def __getattr__(self, name):
                raise AssertionError('No host access: ' + name)
        for route in (run_current_query, run_current_disclosure):
            with self.subTest(route=route.__name__):
                outcome = route(NoHost(), NoHost(), NoHost(), sql='SELECT 1', document_ids=('d',), parameters={},
                                maximum_rows=1, maximum_scan_rows=1, maximum_bytes=1)
                self.assertEqual(outcome, Ok(QueryUnavailable('compiler')))

    def test_originals_cannot_be_prepared(self):
        for prepare in (prepare_current_query_originals, prepare_current_disclosure_originals):
            with self.subTest(prepare=prepare.__name__), self.assertRaises(ValueError) as raised:
                prepare(b'[]')
            self.assertIn('no native (non-JavaScript) implementation', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
