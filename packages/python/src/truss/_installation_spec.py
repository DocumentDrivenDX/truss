# SPDX-License-Identifier: MIT OR Apache-2.0
"""Installation data shared with the Weft installer."""
from hashlib import sha256
from importlib.resources import files
import json


def installation_spec(manifest=None):
    root = files('truss').joinpath('_catalog_runtime')
    if manifest is None:
        manifest = json.loads(root.joinpath('manifest.json').read_bytes())
    raw = root.joinpath('installation.json').read_bytes()
    if sha256(raw).hexdigest() != manifest['files']['installation.json']:
        raise ValueError('Original installation specification required')
    spec = json.loads(raw)
    if spec['interfaceVersion'] != 'truss-installation/1':
        raise ValueError('Unknown installation specification')
    return spec
