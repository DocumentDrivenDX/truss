# SPDX-License-Identifier: MIT OR Apache-2.0
"""The experimental temporal route is unavailable: its owner manifest pins umf-core 0.10.8 (ADR-003)."""
from importlib import metadata
import json
from pathlib import Path
import unittest

from truss import CatalogDocument
from truss._temporal_owner import _inspector, prepare_temporal_catalog
from truss._umf_validation import UMF_CORE_VERSION
from truss.preparation import PreparationRejected


FIXTURE = Path(__file__).parent / 'fixtures/temporal/native-guard-owner-inspection.json'


class TemporalRouteUnavailableTests(unittest.TestCase):
    def test_owner_manifest_still_pins_the_retired_core(self):
        from importlib.resources import files
        manifest = json.loads(files('truss').joinpath('_temporal_owner/manifest.json').read_bytes())
        self.assertEqual(manifest['version'], '0.10.8')
        self.assertEqual(metadata.version('umf-core'), UMF_CORE_VERSION)
        self.assertNotEqual(manifest['version'], UMF_CORE_VERSION)

    def test_inspector_refuses_as_producer_unavailable(self):
        with self.assertRaises(PreparationRejected) as caught:
            _inspector()
        self.assertEqual(caught.exception.reason, 'producer_unavailable')
        self.assertEqual(str(caught.exception.__cause__), 'Exact public inspection distribution required')

    def test_temporal_preparation_refuses_a_valid_temporal_document(self):
        document = json.loads(FIXTURE.read_bytes())['request']['document']
        source = CatalogDocument('adoc', 'r1', json.dumps(document, ensure_ascii=True).encode())
        with self.assertRaises(PreparationRejected) as caught:
            prepare_temporal_catalog((source,))
        self.assertEqual(caught.exception.reason, 'producer_unavailable')


if __name__ == '__main__':
    unittest.main()
