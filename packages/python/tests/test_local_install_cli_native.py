# SPDX-License-Identifier: MIT OR Apache-2.0
"""Basic explicit CLI installation and retained-directory status confirmation."""
import json
import importlib.resources
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class LocalInstallCliTests(unittest.TestCase):
    def test_fresh_invalid_tolerated_role_returns_structured_refusal(self):
        parent = Path(tempfile.mkdtemp(prefix='truss-install-cli-refusal-', dir='/tmp'))
        directory = parent / 'postgres'
        command = [sys.executable, '-m', 'truss.cli', '--data-dir', str(directory),
                   '--install', '--probe', '--tolerated-grantee', 'truss_cli_missing_role']
        result = subprocess.run(command, check=False, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        refusal = json.loads(result.stdout)
        self.assertEqual(refusal, {'outcome': 'refused', 'code': 'invalid_roles'})
        self.assertNotIn('AttributeError', result.stderr)
        self.assertTrue((directory / 'PG_VERSION').is_file())
        self.assertFalse((directory / 'postmaster.pid').exists())
        shutil.rmtree(parent)

    def test_install_commit_and_restart_status(self):
        parent = Path(tempfile.mkdtemp(prefix='truss-install-cli-', dir='/tmp'))
        directory = parent / 'postgres'
        command = [sys.executable, '-m', 'truss.cli', '--data-dir', str(directory),
                   '--install', '--probe']
        reports = []
        env = dict(os.environ)
        env.update({
            'PGHOST': '127.0.0.1',
            'PGPORT': '1',
            'PGDATABASE': 'missing_host_db',
            'PGUSER': 'missing_host_user',
            'PGPASSWORD': 'must-not-be-used',
            'PGOPTIONS': '-c default_transaction_read_only=on',
            'PGSERVICE': 'truss-missing-service-for-isolation',
        })
        for _ in range(2):
            result = subprocess.run(command, check=True, capture_output=True, text=True,
                                    env=env)
            reports.append(json.loads(result.stdout))
            self.assertTrue((directory / 'PG_VERSION').is_file())
            self.assertFalse((directory / 'postmaster.pid').exists())
        first, second = reports
        self.assertEqual(first['scope'], 'local_truss_candidate')
        self.assertEqual(first['trussInstallation'], 'installed')
        installed_version = subprocess.check_output(
            [str(Path(str(importlib.resources.files('pgserver'))) / 'pginstall/bin/postgres'), '--version'],
            text=True, timeout=30,
        ).strip().split()[-1]
        self.assertEqual(first['serverVersion'], installed_version)
        self.assertEqual(second['serverVersion'], installed_version)
        self.assertEqual(first['port'], 5432)
        self.assertEqual(second['port'], first['port'])
        self.assertEqual(first['socketDirectory'], second['socketDirectory'])
        self.assertLess(len(first['socketDirectory'] + '/.s.PGSQL.5432'), 104)
        self.assertEqual(first['installation']['action'], 'created')
        runtime_manifest=json.loads(importlib.resources.files('truss').joinpath('_catalog_runtime/manifest.json').read_bytes())
        self.assertEqual(first['installation']['releaseId'], runtime_manifest['releaseId'])
        self.assertRegex(first['installation']['releaseSha256'], r'^[0-9a-f]{64}$')
        self.assertEqual(first['installation']['layoutProfile'], runtime_manifest['layoutProfile'])
        self.assertTrue(first['installation']['ownerRole'])
        self.assertTrue(first['installation']['registrarRole'])
        self.assertEqual(second['installation']['action'], 'status_confirmed')
        self.assertEqual(second['installation']['installationId'], first['installation']['installationId'])
        self.assertEqual(second['installation']['catalogRevision'], 0)
        self.assertEqual(second['installation']['releaseId'], first['installation']['releaseId'])
        self.assertEqual(second['installation']['releaseSha256'], first['installation']['releaseSha256'])
        self.assertEqual(second['installation']['layoutProfile'], first['installation']['layoutProfile'])
        self.assertNotIn('ownerRole', second['installation'])
        self.assertNotIn('registrarRole', second['installation'])
        # Preserve source data on subprocess/assertion failures; clean only success.
        shutil.rmtree(parent)
