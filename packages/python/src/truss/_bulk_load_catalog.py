# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss bulk-load slice L1: generic installed-catalog reader, stored-document
read with digest check and canary key derivation check. Read-only machinery
for the load path in graph-bulk-load.md; nothing here admits rows."""
from dataclasses import dataclass
from hashlib import sha256
import base64
import json

_CANARY_STRING = 'truss-canary'

#: Session-scope GUC marking that this backend holds the shared worker barrier
#: taken at session scope *before* the current read transaction opened. The
#: sanctioned acquisitions (:func:`truss._bulk_read_gate.hold_barrier` and the
#: bulk-load audit) set it right after taking the lock, so a gated
#: ``records.read`` call nested inside a REPEATABLE READ transaction can prove
#: its snapshot postdates the barrier grant instead of guessing. Empty or unset
#: means no proof; the name is carried here because the gate and the audit both
#: consume it and both already import this module.
WORKER_BARRIER_MARKER = 'truss.records_read_barrier'


class BulkLoadRefused(Exception):
    """A named refusal; `reason` identifies the exact gate that refused."""

    def __init__(self, reason, detail=''):
        super().__init__(f'{reason}: {detail}' if detail else reason)
        self.reason, self.detail = reason, detail


@dataclass(frozen=True, slots=True)
class CatalogKey: key_id: str; key_num: int; prop_ids: tuple[int, ...]; primary: bool


@dataclass(frozen=True, slots=True)
class CatalogProperty:
    prop_id: int; module: str; element: str; name: str; scalar_type: str | None
    nullability: str; cardinality: str; home: str; facets: dict | None


@dataclass(frozen=True, slots=True)
class CatalogType:
    type_id: int; document_id: str; module: str; element: str
    keys: tuple[CatalogKey, ...]; properties: tuple[CatalogProperty, ...]

    def canary_key(self):
        """One canary key per type: the primary key, else the lowest key number."""
        ordered = sorted(self.keys, key=lambda key: (not key.primary, key.key_num))
        return ordered[0] if ordered else None


@dataclass(frozen=True, slots=True)
class CatalogRelationship:
    rel_type_id: int; document_id: str; module: str; rel_id: str; name: str
    source_min: int; source_max: int | None; target_min: int; target_max: int | None
    lifecycle: str; directed: bool; target_key: str | None; composition: bool
    inverse: str | None; assoc_type_id: int | None; endpoints: tuple[tuple[int, int], ...]


@dataclass(frozen=True, slots=True)
class BulkCatalog: revision: int; types: tuple[CatalogType, ...]; relationships: tuple[CatalogRelationship, ...]


@dataclass(frozen=True, slots=True)
class LoaderBinding:
    """What the canary check needs to ask the shipped loader binary itself: the UMF
    resource root, the RecordLoader context (whose ``umf_marker`` pins the compiled
    revision), and an optional binary override resolved like :func:`resolve_loader_binary`
    in :mod:`_bulk_load_process`. Building one and running the canary live in the
    process adapter; this module only carries the data."""
    umf_root: str
    context: dict
    binary: str | None = None


# A placeholder timestamp: the loader validates its shape but a canary renders and
# reserves nothing, so no wall-clock value ever reaches the database.
_CONTEXT_TIMESTAMP = '2026-02-14T09:00:00+00:00'


def loader_context(cursor, catalog: BulkCatalog, commit: str) -> dict:
    """The loader context read from the installed catalog: every live record type with
    its canary key, namespace bytes and declared properties, every relationship with its
    assoc type and admitted endpoint pairs, and the marker pinning the compiled UMF
    revision. The id bases and timestamp are placeholders -- a canary renders and
    reserves nothing."""
    def end(type_id):
        if type_id is None:
            raise BulkLoadRefused('catalog_incomplete', 'relationship binds no endpoint type')
        module, element = _rows(cursor, 'SELECT module, element FROM truss.type_def WHERE type_id=%s',
                                (type_id,))[0]
        return {'module': module, 'element': element}

    types = []
    for selected in catalog.types:
        key = selected.canary_key()
        if key is None:
            raise BulkLoadRefused('catalog_incomplete', f'{selected.element} declares no key')
        namespace = _rows(cursor, 'SELECT truss.runtime_graph_copy_key_namespace(%s,%s)',
                          (selected.type_id, key.key_num))[0][0]
        types.append({'type_id': selected.type_id, 'document_id': selected.document_id,
                      'module': selected.module, 'element': selected.element,
                      'namespace_hex': bytes(namespace).hex(),
                      'key': {'key_id': key.key_id, 'key_num': key.key_num, 'prop_ids': list(key.prop_ids)},
                      'props': [{'prop_id': prop.prop_id, 'element': prop.element, 'name': prop.name}
                                for prop in selected.properties]})
    rels = [{'rel_type_id': rel.rel_type_id, 'document_id': rel.document_id, 'module': rel.module,
             'element': rel.rel_id, 'assoc': end(rel.assoc_type_id),
             'endpoints': [{'source': end(source), 'target': end(target)}
                           for source, target in rel.endpoints]}
            for rel in catalog.relationships]
    return {'rev': catalog.revision, 'timestamp': _CONTEXT_TIMESTAMP,
            'bucket_id_base': 1, 'edge_id_base': 1,
            'types': types, 'rels': rels, 'umf_marker': {'commit': commit}}


def _rows(cursor, statement, parameters=()):
    cursor.execute(statement, parameters)
    return cursor.fetchall()


def read_bulk_catalog(cursor) -> BulkCatalog:
    """Types, keys, properties and relationships from the installed catalog."""
    revision = _rows(cursor, 'SELECT rev FROM truss.schema_head WHERE id=1')[0][0]
    types, live = [], set()
    for type_id, document_id, module, element in _rows(
            cursor, "SELECT type_id, document_id, module, element FROM truss.type_def WHERE kind='record' AND retired_rev IS NULL AND NOT provisional ORDER BY type_id"):
        keys = [CatalogKey(key_id, key_num, tuple(prop_ids), is_primary) for key_id, key_num, prop_ids, is_primary
                in _rows(cursor, 'SELECT key_id, key_num, prop_ids, is_primary FROM truss.key_def WHERE type_id=%s AND retired_rev IS NULL ORDER BY key_num', (type_id,))]
        properties = [CatalogProperty(*row) for row in _rows(
            cursor, 'SELECT prop_id, declaration_module, element, name, scalar_type, nullability, cardinality, home, facets FROM truss.prop_def WHERE type_id=%s AND retired_rev IS NULL ORDER BY prop_id', (type_id,))]
        known = {prop.prop_id for prop in properties}
        for key in keys:
            if any(prop_id not in known for prop_id in key.prop_ids):
                raise BulkLoadRefused('catalog_incomplete', f'{element}/{key.key_id} references missing properties')
        live.add(type_id)
        types.append(CatalogType(type_id, document_id, module, element, tuple(keys), tuple(properties)))
    if not types:
        raise BulkLoadRefused('catalog_empty', 'installed catalog holds no record type')
    relationships = []
    for row in _rows(cursor, 'SELECT rel_type_id, document_id, module, rel_id, name, source_min, source_max, target_min, target_max, lifecycle, directed, target_key, composition, inverse, assoc_type_id FROM truss.rel_def WHERE retired_rev IS NULL ORDER BY rel_type_id'):
        endpoints = [tuple(pair) for pair in _rows(
            cursor, 'SELECT source_type, target_type FROM truss.rel_endpoint WHERE rel_type_id=%s ORDER BY source_type, target_type', (row[0],))]
        if not endpoints or any(source not in live or target not in live for source, target in endpoints):
            raise BulkLoadRefused('catalog_incomplete', f'relationship {row[3]} binds a missing type')
        relationships.append(CatalogRelationship(*row, endpoints=tuple(endpoints)))
    return BulkCatalog(revision, tuple(types), tuple(relationships))


def verified_document(document, content_sha256, umf_version, document_id) -> bytes:
    """The stored document bytes only when their digest matches the receipt."""
    raw = document.encode('utf-8')
    if umf_version != '0.10.0':
        raise BulkLoadRefused('stored_document_umf_version', f'{document_id} at {umf_version}')
    if sha256(raw).hexdigest() != content_sha256:
        raise BulkLoadRefused('stored_document_digest_mismatch', document_id)
    return raw


def read_stored_document(cursor, document_id) -> bytes:
    row = _rows(cursor, 'SELECT document, content_sha256, umf_version FROM truss.schema_doc WHERE doc_id=%s ORDER BY rev DESC LIMIT 1', (document_id,))
    if not row:
        raise BulkLoadRefused('stored_document_missing', document_id)
    return verified_document(*row[0], document_id)


def _canary_cell(field, facet):
    """One exact canary cell per admitted key family; unknown domains refuse."""
    family = field.get('scalarType')
    allowed = field.get('allowedValues')
    if isinstance(allowed, list) and allowed:
        literal = allowed[0]
        token = literal.get({'string': 'string', 'integer': 'integerToken', 'decimal': 'decimalToken',
                             'binary': 'binaryHex'}.get(family, '')) if type(literal) is dict else None
        if family == 'boolean' and type(token := literal.get('boolean') if type(literal) is dict else None) is bool:
            return {'kind': 'boolean', 'value': token}
        if type(token) is not str:
            raise BulkLoadRefused('canary_key_domain', f'admitted literal outside {family}')
        if family == 'binary':
            token = base64.b64encode(bytes.fromhex(token)).decode('ascii')
        return {'kind': family, 'text': token}
    limit = (facet or {}).get('length', {}).get('max') if family in ('string', 'binary') else None
    if limit is not None and limit < 1:
        raise BulkLoadRefused('canary_key_domain', f'empty admitted length for {family}')
    if family == 'string':
        text = _CANARY_STRING if limit is None else _CANARY_STRING[:int(limit)]
    elif family == 'integer':
        text = '1'
    elif family == 'decimal':
        text = '0'
    elif family == 'boolean':
        return {'kind': 'boolean', 'value': True}
    elif family == 'binary':
        text = base64.b64encode(b'\x00').decode('ascii')
    else:
        raise BulkLoadRefused('canary_key_domain', f'key family {family} outside admitted scalars')
    return {'kind': family, 'text': text}


_CELL_CARRIER_FAMILY = {'string': 'string', 'integer': 'integerToken', 'decimal': 'decimalToken'}


def _cell_carrier(cell):
    """One truss scalar cell back to the UMF dataset-value carrier shape the loader's
    encoder consumes (records hand it their ``values`` entries as-is)."""
    kind = cell['kind']
    if kind == 'boolean':
        return {'boolean': cell['value']}
    if kind == 'binary':
        return {'binaryHex': base64.b64decode(cell['text']).hex()}
    return {_CELL_CARRIER_FAMILY[kind]: cell['text']}


def _derive_sql(cursor, statement, parameters) -> bytes:
    cursor.execute(statement, parameters)
    return bytes(cursor.fetchone()[0])


def _derive_pair(cursor, selected_type, key, metadata, sources, umf_key):
    """Derive one key tuple through every realization the load trusts and require their agreement.

    Alongside the low-level scalar SQL encoder and ``truss.derive_catalog_key_tuple``, the
    canary asks ``umf_key`` -- the shipped loader binary's ``canary`` request, supplied by
    the caller from :mod:`_bulk_load_process` -- the same Rust encoder that writes the rows'
    key bytes -- so an encoder drifting from the installed derivation refuses the load
    instead of copying keys the database would later re-derive differently.
    """
    cells = [_canary_cell(field, facet) for field, facet in zip(metadata['fields'], metadata['facets'])]
    key_values = [_cell_carrier(cell) for cell in cells]
    producers = (
        ('umf', lambda: umf_key(sources, selected_type.module, selected_type.element, key_values)),
        ('sql', lambda: _derive_sql(cursor, 'SELECT truss.encode_umf_scalar_key_tuple(%s::jsonb,%s::jsonb)',
                                    (json.dumps(cells), json.dumps(metadata['facets'])))),
        ('catalog', lambda: _derive_sql(cursor, 'SELECT truss.derive_catalog_key_tuple(%s,%s,%s::jsonb)',
                                        (selected_type.type_id, key.key_num, json.dumps(cells)))),
    )
    errors, realizations = [], {}
    for name, produce in producers:
        try:
            realizations[name] = bytes(produce())
        except Exception as error:
            errors.append(f'{name}: {error}')
    identity = f'{selected_type.element}/{key.key_id}'
    if not realizations:
        raise BulkLoadRefused('canary_key_domain', f'{identity}: {"; ".join(errors)}')
    if len(realizations) != len(producers) or len(set(realizations.values())) != 1:
        raise BulkLoadRefused('canary_key_mismatch', identity)


def verify_canary_keys(cursor, catalog, documents: dict[str, bytes], *, umf_key) -> tuple[tuple[int, int], ...]:
    """One canary key per type derived through the loader binary's Rust encoder and both
    installed SQL derivations; refuses whenever they differ. ``umf_key(sources, module,
    element, key_values)`` produces the loader leg's key bytes; the driver supplies it
    from the host's :class:`LoaderBinding` via :mod:`_bulk_load_process`."""
    sources = {document_id: raw.decode('utf-8') for document_id, raw in documents.items()}
    checked = []
    for selected_type in catalog.types:
        key = selected_type.canary_key()
        if key is None:
            continue
        if selected_type.document_id not in documents:
            raise BulkLoadRefused('stored_document_missing', selected_type.document_id)
        cursor.execute('SELECT truss.runtime_owned_key_codec_metadata(%s,%s)', (selected_type.type_id, key.key_num))
        _derive_pair(cursor, selected_type, key, cursor.fetchone()[0], sources, umf_key)
        checked.append((selected_type.type_id, key.key_num))
    return tuple(checked)