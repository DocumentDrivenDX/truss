# SPDX-License-Identifier: MIT OR Apache-2.0
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from server_root import server_root
from native_fixture import DatabaseFixture

_ROOT = Path(__file__).resolve().parents[3]


class ActionStoreNativeTests(unittest.TestCase):
    def test_register_commit_reopen_retry_and_public_products(self):
        fixture = DatabaseFixture()
        self.addCleanup(fixture.close)
        spec = importlib.util.spec_from_file_location(
            'products_action_store_workflow',
            _ROOT / 'scripts/export-products-native-binding.py',
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        model = _ROOT / 'packages/browser/fixtures/local-products-model.json'
        with tempfile.TemporaryDirectory(prefix='truss-action-store-', dir=server_root()) as directory:
            output = Path(directory) / 'products'
            with contextlib.redirect_stdout(io.StringIO()):
                module.run(model, output, shutil.which('bun') or 'bun',
                           bootstrap_source_epoch=True, register_action_store=True, database_uri=fixture.connection_uri)
            report = json.loads((output / 'receipt.json').read_bytes())
            self.assertEqual(report['nativeObjectIds'], ['1', '2'])
            self.assertEqual(report['actionStore']['bindingCorrespondence'], 'matches')
            self.assertFalse(report['actionStore']['authority'])
            receipt = json.loads(bytes.fromhex(report['actionStore']['receiptHex']))
            self.assertNotEqual(receipt['logicalStoreId'], receipt['installationId'])
            self.assertNotEqual(receipt['logicalStoreId'], receipt['guardEpoch'])
            self.assertEqual(len(receipt['executorOids']), 1)
