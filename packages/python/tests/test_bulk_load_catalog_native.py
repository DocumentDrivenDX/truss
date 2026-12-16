# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice L1: the generic installed-catalog reader, stored-document digest check
and canary key derivation check against an installed copy store."""
from hashlib import sha256
import json

import pytest

from truss._bulk_load_catalog import (_canary_cell, BulkLoadRefused, read_bulk_catalog,
                                      read_stored_document, verified_document, verify_canary_keys)
from test_graph_copy_store_native import copy_model, database, install_copy_store, postgres  # pytest fixtures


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


def test_canary_key_check_agrees_or_refuses(database):
    install_copy_store(database)
    catalog = catalog_of(database)
    with database.cursor() as cursor:
        documents = {item.document_id: read_stored_document(cursor, item.document_id) for item in catalog.types}
        checked = verify_canary_keys(cursor, catalog, documents)
        with pytest.raises(BulkLoadRefused) as caught:
            verify_canary_keys(cursor, catalog, {i.document_id: b'{"umf":"0.10.0","modules":[]}' for i in catalog.types})
    assert checked == tuple((i.type_id, i.canary_key().key_num) for i in catalog.types)
    assert caught.value.reason == 'canary_key_mismatch'


def test_canary_cells_cover_every_admitted_family():
    assert _canary_cell({'scalarType': 'string'}, {}) == ('truss-canary', {'kind': 'string', 'text': 'truss-canary'})
    assert _canary_cell({'scalarType': 'string'}, {'length': {'max': 3, 'unit': 'unicode-scalar'}})[1] == \
        {'kind': 'string', 'text': 'tru'}
    assert _canary_cell({'scalarType': 'integer'}, {'integerWidth': {'bits': 64, 'signed': True}})[1] == \
        {'kind': 'integer', 'text': '1'}
    assert _canary_cell({'scalarType': 'decimal'}, {'precision': 8, 'scale': 2})[1] == {'kind': 'decimal', 'text': '0'}
    assert _canary_cell({'scalarType': 'boolean'}, {})[1] == {'kind': 'boolean', 'value': True}
    carrier, cell = _canary_cell({'scalarType': 'binary'}, {'length': {'max': 4, 'unit': 'byte'}})
    assert (carrier.text, cell) == ('AA==', {'kind': 'binary', 'text': 'AA=='})
    assert _canary_cell({'scalarType': 'string', 'allowedValues': [{'string': 'only'}]}, {})[0] == 'only'
    for field, facet in (({'scalarType': 'date'}, {}), ({'scalarType': 'string'}, {'length': {'max': 0, 'unit': 'unicode-scalar'}}),
                         ({'scalarType': 'binary', 'allowedValues': [{'string': 'x'}]}, {})):
        with pytest.raises(BulkLoadRefused) as caught:
            _canary_cell(field, facet)
        assert caught.value.reason == 'canary_key_domain'