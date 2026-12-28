# SPDX-License-Identifier: MIT OR Apache-2.0
"""The enrolled inspector digests match the installed umf-core wheel on this platform."""
import json
from hashlib import sha256
from importlib import metadata
from importlib.resources import files
import unittest


class TemporalInspectorDigests(unittest.TestCase):
    def test_installed_native_files_are_among_the_enrolled_digests(self):
        manifest = json.loads(files('truss').joinpath('_temporal_owner/manifest.json').read_bytes())
        self.assertEqual(metadata.version('umf-core'), manifest['version'])
        owner = files('umf')
        for name, digests in manifest['nativeFiles'].items():
            actual = sha256(owner.joinpath(name).read_bytes()).hexdigest()
            self.assertIn(actual, digests, f'{name} is not an enrolled digest for umf-core {manifest["version"]}')

    def test_installed_python_files_match_the_enrolled_digests(self):
        manifest = json.loads(files('truss').joinpath('_temporal_owner/manifest.json').read_bytes())
        owner = files('umf')
        for name, digest in manifest['installedFiles'].items():
            self.assertEqual(sha256(owner.joinpath(name).read_bytes()).hexdigest(), digest, name)


if __name__ == '__main__':
    unittest.main()
