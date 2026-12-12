# SPDX-License-Identifier: MIT OR Apache-2.0
"""Public source-version-selected catalog preparation without a database."""
import json
from .preparation import CatalogDocument, PreparedAcceptance, PreparationRejected, _prepare_acceptance, MAX_DOCUMENT
from ._installation_spec import installation_spec
from ._catalog_report_semantics import canonical_numeric_free


def _configuration(manifest=None):
    return installation_spec(manifest)['settings']


def prepare_catalog(documents: tuple[CatalogDocument, ...], *, source_version: str | None=None, bun_executable: str='bun') -> PreparedAcceptance:
    """Prepare original UMF 0.10.0 documents for the current catalog route.

    Native acceptance and compatibility with installed data remain transaction
    operations. Preparation retains document validation results, without
    per-operation inspection transcripts. It does not establish installation authority.
    """
    if type(documents) is not tuple or not 1<=len(documents)<=512:
        raise PreparationRejected('invalid_input')
    versions=set()
    for document in documents:
        if type(document) is not CatalogDocument or type(document.content) is not bytes:
            raise PreparationRejected('invalid_input')
        if not 1<=len(document.content)<=MAX_DOCUMENT:raise PreparationRejected('resource')
        try:
            value=json.loads(document.content.decode('utf8'))
            version=value.get('umf') if type(value) is dict else None
        except (ValueError,UnicodeError,RecursionError):raise PreparationRejected('invalid_document') from None
        if version is None:raise PreparationRejected('invalid_document')
        if version!='0.10.0':raise PreparationRejected('unsupported_profile')
        versions.add(version)
    if versions!={'0.10.0'} or source_version not in (None,'0.10.0'):
        raise PreparationRejected('unsupported_profile')
    return _prepare_acceptance(documents,canonical_numeric_free(_configuration()),
        bun_executable=bun_executable)
