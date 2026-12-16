# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice L1: the generic installed-catalog reader, stored-document digest check
and canary key derivation check against an installed copy store."""
from dataclasses import replace
from hashlib import sha256
import json

import pytest

from truss._bulk_load_catalog import (_canary_cell, _cell_carrier, BulkLoadRefused, LoaderBinding,
                                      loader_context, read_bulk_catalog, read_stored_document,
                                      verified_document, verify_canary_keys)
from truss._bulk_load_process import (_default_umf_root, default_loader_binding, pinned_umf_revision,
                                      run_loader_canary)
from test_graph_copy_store_native import copy_model, database, install_copy_store, postgres  # pytest fixtures
from test_bulk_load_process_native import loader_binary  # noqa: F401 -- builds the crate, yields its path


def catalog_of(connection):
    with connection.cursor() as cursor:
        return read_bulk_catalog(cursor)


def test_reader_reads_the_installed_catalog_not_a_hard_coded_shape(database):
    model = copy_model()
    install_copy_store(database, model)
    catalog = catalog_of(database)
    assert catalog.revision > 0
    assert [(item.module, item.element) for item in catalog.types] == [('docs', 'Document'), ('docs', 'Link')]
    document, link = catalog.types
    assert [key.key_id for key in document.keys] == ['document-key'] and document.canary_key().primary
    assert len(document.canary_key().prop_ids) == 2
    assert {prop.name for prop in document.properties} == {'project', 'id', 'title'}
    assert [prop.name for prop in link.properties] == ['id', 'kind']
    assert len(catalog.relationships) == 1
    relationship = catalog.relationships[0]
    assert (relationship.rel_id, relationship.directed, relationship.assoc_type_id) == ('links', True, link.type_id)
    assert relationship.endpoints == ((document.type_id, document.type_id),)
    # The reader mirrors whatever was installed: every record and relationship
    # of the source document appears exactly once.
    records = [element['id'] for module in model['modules'] for element in module['elements'] if element['kind'] == 'record']
    assert sorted(item.element for item in catalog.types) == sorted(records)
    assert len(catalog.relationships) == sum(len(module.get('relationships', [])) for module in model['modules'])


def test_stored_document_read_checks_digest_and_presence(database):
    model = copy_model()
    install_copy_store(database, model)
    with database.cursor() as cursor:
        raw = read_stored_document(cursor, model['id'])
        with pytest.raises(BulkLoadRefused) as caught:
            read_stored_document(cursor, 'absent')
    assert caught.value.reason == 'stored_document_missing'
    stored = database.execute('SELECT content_sha256 FROM truss.schema_doc WHERE doc_id=%s', (model['id'],)).fetchone()[0]
    assert sha256(raw).hexdigest() == stored and json.loads(raw) == model
    with pytest.raises(BulkLoadRefused) as caught:
        verified_document('{"umf":"0.10.0"}', '0' * 64, '0.10.0', 'doc')
    assert caught.value.reason == 'stored_document_digest_mismatch'
    with pytest.raises(BulkLoadRefused) as caught:
        verified_document('{}', sha256(b'{}').hexdigest(), '0.9.0', 'doc')
    assert caught.value.reason == 'stored_document_umf_version'


def test_canary_key_check_agrees_or_refuses(database, loader_binary):
    binary, umf_root, commit = loader_binary
    install_copy_store(database)
    catalog = catalog_of(database)
    with database.cursor() as cursor:
        documents = {item.document_id: read_stored_document(cursor, item.document_id) for item in catalog.types}
        binding = LoaderBinding(umf_root=umf_root, context=loader_context(cursor, catalog, commit), binary=binary)
        umf_key = lambda sources, module, element, key_values: run_loader_canary(binding, sources, module, element, key_values)
        checked = verify_canary_keys(cursor, catalog, documents, umf_key=umf_key)
        with pytest.raises(BulkLoadRefused) as caught:
            verify_canary_keys(cursor, catalog, {i.document_id: b'{"umf":"0.10.0","modules":[]}' for i in catalog.types},
                               umf_key=umf_key)
    assert checked == tuple((i.type_id, i.canary_key().key_num) for i in catalog.types)
    assert caught.value.reason == 'canary_key_mismatch'


def test_default_binding_pins_the_compiled_revision_and_reads_the_context(database, loader_binary):
    binary, umf_root, commit = loader_binary
    install_copy_store(database)
    catalog = catalog_of(database)
    with database.cursor() as cursor:
        binding = default_loader_binding(cursor, catalog)
        assert binding.context['umf_marker']['commit'] == pinned_umf_revision() == commit
        assert [item['element'] for item in binding.context['types']] == ['Document', 'Link']
        assert binding.umf_root == _default_umf_root()
        documents = {item.document_id: read_stored_document(cursor, item.document_id) for item in catalog.types}
        checked = verify_canary_keys(cursor, catalog, documents,
                                     umf_key=lambda sources, module, element, key_values:
                                         run_loader_canary(replace(binding, binary=binary), sources, module, element, key_values))
    assert checked == tuple((i.type_id, i.canary_key().key_num) for i in catalog.types)


def test_canary_cells_cover_every_admitted_family():
    assert _canary_cell({'scalarType': 'string'}, {}) == {'kind': 'string', 'text': 'truss-canary'}
    assert _canary_cell({'scalarType': 'string'}, {'length': {'max': 3, 'unit': 'unicode-scalar'}}) == \
        {'kind': 'string', 'text': 'tru'}
    assert _canary_cell({'scalarType': 'integer'}, {'integerWidth': {'bits': 64, 'signed': True}}) == \
        {'kind': 'integer', 'text': '1'}
    assert _canary_cell({'scalarType': 'decimal'}, {'precision': 8, 'scale': 2}) == {'kind': 'decimal', 'text': '0'}
    assert _canary_cell({'scalarType': 'boolean'}, {}) == {'kind': 'boolean', 'value': True}
    assert _canary_cell({'scalarType': 'binary'}, {'length': {'max': 4, 'unit': 'byte'}}) == \
        {'kind': 'binary', 'text': 'AA=='}
    assert _canary_cell({'scalarType': 'string', 'allowedValues': [{'string': 'only'}]}, {}) == \
        {'kind': 'string', 'text': 'only'}
    for field, facet in (({'scalarType': 'date'}, {}), ({'scalarType': 'string'}, {'length': {'max': 0, 'unit': 'unicode-scalar'}}),
                         ({'scalarType': 'binary', 'allowedValues': [{'string': 'x'}]}, {})):
        with pytest.raises(BulkLoadRefused) as caught:
            _canary_cell(field, facet)
        assert caught.value.reason == 'canary_key_domain'


def test_cells_convert_back_to_the_umf_value_carriers():
    assert _cell_carrier({'kind': 'string', 'text': 'truss-canary'}) == {'string': 'truss-canary'}
    assert _cell_carrier({'kind': 'integer', 'text': '1'}) == {'integerToken': '1'}
    assert _cell_carrier({'kind': 'decimal', 'text': '0'}) == {'decimalToken': '0'}
    assert _cell_carrier({'kind': 'boolean', 'value': True}) == {'boolean': True}
    assert _cell_carrier({'kind': 'binary', 'text': 'AA=='}) == {'binaryHex': '00'}