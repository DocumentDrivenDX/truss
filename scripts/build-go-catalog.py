#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Prepare a CONTRACT-015 bundle with the matching umf-truss Python package."""
import argparse
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from struct import pack

from truss import CatalogDocument, prepare_acceptance
from truss._owner_evidence_json import decode_owner_evidence_json, decode_catalog_source_json
from truss.catalog_preparation import _configuration
from truss._catalog_support import evaluate_catalog_support


def block(raw):
    return pack('>Q', len(raw)) + raw


def document(revision, path):
    raw = Path(path).read_bytes()
    return CatalogDocument(decode_catalog_source_json(raw)['id'], revision, raw)


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--document', nargs=2, metavar=('REVISION', 'FILE'), action='append', required=True)
parser.add_argument('--configuration', type=Path, help='acceptance settings for this release')
parser.add_argument('-o', '--output', type=Path, required=True)
args = parser.parse_args()
documents = tuple(document(*pair) for pair in args.document)
settings = args.configuration.read_bytes() if args.configuration else None
prepared = prepare_acceptance(documents, settings)
if evaluate_catalog_support(prepared).get("closedSourceInventory", {}).get("state") != "supported":
    parser.error("unsupported catalog")
choices = {k: v for k, v in prepared.input().items() if k not in ('interfaceVersion', 'documents')}
if choices != _configuration():
    parser.error('settings do not match this catalog release')
decode_owner_evidence_json(prepared.report_evidence_bytes)
payload = (b'{"input":' + prepared.input_bytes +
           b',"reportEvidence":' + prepared.report_evidence_bytes + b'}')
manifest = files('truss').joinpath('_catalog_runtime/manifest.json').read_bytes()
body = (b'TRUSS-CATALOG/1\n' + sha256(manifest).digest() + block(payload) +
        pack('>Q', len(documents)) + b''.join(block(d.content) for d in documents))
args.output.write_bytes(body + sha256(body).digest())
