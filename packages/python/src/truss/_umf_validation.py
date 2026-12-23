# SPDX-License-Identifier: MIT OR Apache-2.0
"""UMF 0.10 document reading and validation through UMF's Rust package (`umf-core`).

Core validation is `umf.validate_document`; `umf.ddd` 0.1.0 validation is UMF's
Rust `inspectDdd` operation in the `ddd-json-schema-projection` adapter family.
"""
from dataclasses import asdict
from functools import lru_cache
from hashlib import sha256
import json

UMF_CORE_DISTRIBUTION = 'umf-core'
UMF_CORE_VERSION = '0.10.24'
_ENGINE_RESOURCES = ('schema', 'semantic_reference', 'package_schema', 'constraints', 'domain_policy')


class UmfValidatorUnavailable(OSError):
    pass


class UmfDocumentUnreadable(ValueError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _umf():
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            installed = version(UMF_CORE_DISTRIBUTION)
        except PackageNotFoundError as error:
            raise UmfValidatorUnavailable(UMF_CORE_DISTRIBUTION + ' is not installed') from error
        if installed != UMF_CORE_VERSION:
            raise UmfValidatorUnavailable(f'{UMF_CORE_DISTRIBUTION}=={UMF_CORE_VERSION} required; found {installed}')
        import umf
    except ImportError as error:
        raise UmfValidatorUnavailable(UMF_CORE_DISTRIBUTION + ' cannot be imported') from error
    return umf


@lru_cache(maxsize=1)
def validator_profile():
    """Identity of the validator: the distribution version and a digest of the engine's UMF resources."""
    _umf()
    from umf.generated_resources import generated_resource
    digest = sha256()
    for name in _ENGINE_RESOURCES:
        digest.update(name.encode('ascii') + b'\0')
        digest.update(json.dumps(generated_resource(name), sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=True).encode('ascii') + b'\0')
    return {'identity': 'umf-core-document-validation',
            'version': f'{UMF_CORE_DISTRIBUTION}=={UMF_CORE_VERSION}',
            'sha256': digest.hexdigest()}


def read_document(text):
    """Strict UMF JSON reading (duplicate members refuse)."""
    umf = _umf()
    try:
        return umf.read_json_value(text, 'json')
    except (ValueError, TypeError, RecursionError) as error:
        raise UmfDocumentUnreadable(str(error), getattr(error, 'code', None)) from error


def validate_document(source):
    """UMF's validation result as a JSON tree: valid, complete and ordered diagnostics."""
    umf = _umf()
    result = umf.validate_document(source)
    return _validation_tree({'valid': result.valid, 'complete': result.complete, 'diagnostics': result.diagnostics})


def _validation_tree(value):
    if (type(value) is not dict or set(value) != {'valid', 'complete', 'diagnostics'}
            or type(value['valid']) is not bool or type(value['complete']) is not bool
            or type(value['diagnostics']) not in (list, tuple)):
        raise UmfValidatorUnavailable('Unexpected UMF validation result shape')
    diagnostics = []
    for item in value['diagnostics']:
        entry = asdict(item) if not isinstance(item, dict) else dict(item)
        if set(entry) != {'code', 'path', 'message', 'severity'} or any(type(v) is not str for v in entry.values()):
            raise UmfValidatorUnavailable('Unexpected UMF diagnostic shape')
        diagnostics.append({k: entry[k] for k in ('code', 'path', 'message', 'severity')})
    return {'valid': value['valid'], 'complete': value['complete'], 'diagnostics': diagnostics}


def declares_ddd(source):
    vocabularies = source.get('vocabularies') if type(source) is dict else None
    ddd = vocabularies.get('umf.ddd') if type(vocabularies) is dict else None
    return type(ddd) is dict and ddd.get('version') == '0.1.0'


def validate_ddd_document(source):
    """UMF's `umf.ddd` 0.1.0 validation result for a document that declares the vocabulary."""
    umf = _umf()
    return _validation_tree(umf.execute_adapter('ddd-json-schema-projection', 'inspectDdd', document=source))
