# SPDX-License-Identifier: MIT OR Apache-2.0
"""Graph interface over accepted UMF records and association relationships (CONTRACT-016, ADR-011).

Key-addressed writes, reads by key, incident edge listing, decoded history and
stateless feed reads composed from the engine's group, key-read, history and
journal operations. Every call runs in the caller's transaction; the host owns
commit, rollback and the connection.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal, TypeAlias

from .contracts import (ABSENT, BooleanValue, ExactValue, LocalTimestampValue, MapEntry, MapValue, NullValue, SequenceValue, TextValue,
                        TypedIdentity)
from .execution import Error, Ok, Outcome, TransactionHandle

__all__ = (
    'ExpectAny', 'ExpectAbsent', 'ExpectVersion', 'Expectation', 'NodeType', 'PutObject', 'DeleteObject', 'GraphOperation',
    'GraphOperationResult', 'GraphApplied', 'GraphRefused', 'GraphObject', 'GraphNotFound', 'Revision', 'RevisionPage',
    'GraphInterface', 'FeedChange', 'FeedTransaction', 'FeedPage', 'EdgeType', 'NodeRef', 'PutEdge', 'DeleteEdge',
    'GraphEdge', 'EdgePageResult',
)

GRAPH_ORIGIN_KEY = 'truss.graph.request'
_PROFILE = 'truss-graph-interface/0.1'


@dataclass(frozen=True, slots=True)
class ExpectAny:
    state: Literal['any'] = field(default='any', init=False)


@dataclass(frozen=True, slots=True)
class ExpectAbsent:
    state: Literal['absent'] = field(default='absent', init=False)


@dataclass(frozen=True, slots=True)
class ExpectVersion:
    version: int
    state: Literal['version'] = field(default='version', init=False)


Expectation: TypeAlias = ExpectAny | ExpectAbsent | ExpectVersion


@dataclass(frozen=True, slots=True)
class NodeType:
    document_id: str
    module_id: str
    record_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PutObject:
    type: NodeType
    key: tuple[ExactValue | str, ...]
    values: tuple[tuple[str, ExactValue | str], ...]
    expected: Expectation = ExpectAny()
    operation: Literal['put_object'] = field(default='put_object', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeleteObject:
    type: NodeType
    key: tuple[ExactValue | str, ...]
    expected: Expectation = ExpectAny()
    operation: Literal['delete_object'] = field(default='delete_object', init=False)


@dataclass(frozen=True, slots=True)
class EdgeType:
    document_id: str
    module_id: str
    relationship_id: str


@dataclass(frozen=True, slots=True)
class NodeRef:
    type: NodeType
    key: tuple


@dataclass(frozen=True, slots=True, kw_only=True)
class PutEdge:
    type: EdgeType
    key: tuple[ExactValue | str, ...]
    source: NodeRef
    target: NodeRef
    values: tuple[tuple[str, ExactValue | str], ...] = ()
    expected: Expectation = ExpectAny()
    operation: Literal['put_edge'] = field(default='put_edge', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeleteEdge:
    type: EdgeType
    key: tuple[ExactValue | str, ...]
    expected: Expectation = ExpectAny()
    operation: Literal['delete_edge'] = field(default='delete_edge', init=False)


GraphOperation: TypeAlias = PutObject | DeleteObject | PutEdge | DeleteEdge


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphEdge:
    type: EdgeType
    key: tuple[ExactValue, ...]
    identity: TypedIdentity
    source: NodeRef
    target: NodeRef
    values: tuple[tuple[str, ExactValue], ...]
    version: int
    outcome: Literal['found'] = field(default='found', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class EdgePageResult:
    edges: tuple[GraphEdge, ...]
    continuation: str | None
    outcome: Literal['page'] = field(default='page', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphOperationResult:
    index: int
    type: NodeType | EdgeType
    key: tuple[ExactValue, ...]
    identity: TypedIdentity
    version: int
    outcome: Literal['created', 'changed', 'unchanged', 'deleted']
    record_identity: TypedIdentity | None = None  # an edge's association object


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphApplied:
    results: tuple[GraphOperationResult, ...]
    replayed: bool
    revision: str
    outcome: Literal['applied'] = field(default='applied', init=False)


RefusalKind: TypeAlias = Literal['version_conflict', 'key_conflict', 'not_found', 'has_edges', 'endpoint_violation',
                                 'multiplicity', 'invalid', 'request_conflict', 'request_expired', 'catalog_changed',
                                 'authorization_denied', 'busy', 'unsupported']
# Association pairing and endpoint refusals from the engine arrive as invalid input;
# the graph layer checks endpoints first so they are reported as endpoint_violation.


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphRefused:
    kind: RefusalKind
    index: int | None = None
    detail: str = ''
    outcome: Literal['refused'] = field(default='refused', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphObject:
    type: NodeType
    key: tuple[ExactValue, ...]
    identity: TypedIdentity
    values: tuple[tuple[str, ExactValue], ...]
    version: int
    catalog_revision: int
    outcome: Literal['found'] = field(default='found', init=False)


@dataclass(frozen=True, slots=True)
class GraphNotFound:
    outcome: Literal['not_found'] = field(default='not_found', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Revision:
    version: int
    operation: Literal['create', 'update', 'delete']
    values: tuple[tuple[str, ExactValue], ...]
    actor: tuple[tuple[str, ExactValue], ...]
    database_role: str
    committed_at: str
    revision: str
    source: NodeRef | None = None
    target: NodeRef | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RevisionPage:
    revisions: tuple[Revision, ...]
    continuation: int | None
    outcome: Literal['page'] = field(default='page', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryNotAvailable:
    reason: str
    outcome: Literal['history_unavailable'] = field(default='history_unavailable', init=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedChange:
    type: NodeType | EdgeType
    key: tuple[ExactValue, ...]
    id: str
    operation: Literal['create', 'update', 'delete']
    version: int
    values: tuple[tuple[str, ExactValue], ...]
    actor: tuple[tuple[str, ExactValue], ...]
    database_role: str
    at: str
    source: NodeRef | None = None
    target: NodeRef | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedTransaction:
    position: str
    changes: tuple[FeedChange, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedPage:
    transactions: tuple[FeedTransaction, ...]
    next: str
    outcome: Literal['page'] = field(default='page', init=False)


def _exact(value):
    if type(value) is str:
        return TextValue(kind='string', text=value)
    if type(value) is bool:
        return BooleanValue(value=value)
    if type(value) is int:
        return TextValue(kind='integer', text=str(value))
    if value is None:
        return NullValue()
    if isinstance(value, (TextValue, LocalTimestampValue, BooleanValue, NullValue, SequenceValue, MapValue)):
        return value
    raise ValueError('Exact graph value required')


def _cell(cell):
    """Decode one retained history value cell into an exact value."""
    if type(cell) is not dict:
        raise ValueError('Exact retained cell required')
    kind = cell.get('kind')
    if kind == 'null':
        return NullValue()
    if kind == 'boolean':
        return BooleanValue(value=cell['value'])
    if kind == 'sequence':
        return SequenceValue(items=tuple(_cell(item) for item in cell['items']))
    if kind == 'map':
        return MapValue(entries=tuple(MapEntry(key=e['key'], value=_cell(e['value'])) for e in cell['entries']))
    if kind == 'localTimestamp':
        return LocalTimestampValue(text=cell['text'])
    return TextValue(kind=kind, text=cell['text'])


_SCALAR_KINDS = {'string': ('string',), 'integer': ('integer',), 'decimal': ('decimal', 'integer'), 'boolean': ('boolean',),
                 'timestamp': ('timestamp',), 'date': ('date',), 'binary': ('binary',)}


def _declared_kind(declared, value):
    """An integer given for a decimal field is sent as the same exact decimal, the kind the engine stores."""
    if declared is not None and declared.get('scalarType') == 'decimal' and declared.get('cardinality') == 'one' \
            and type(value) is TextValue and value.kind == 'integer':
        return TextValue(kind='decimal', text=value.text)
    return value


def _value_problem(declared, value):
    """Local check that names the field; the engine still validates every value."""
    if declared is None:
        return 'undeclared field'
    if type(value) is NullValue:
        return None if declared.get('nullability') == 'nullable' else 'null not allowed'
    kinds = _SCALAR_KINDS.get(declared.get('scalarType'))
    if kinds is None or declared.get('cardinality') != 'one':
        return None
    if value.kind not in kinds:
        return f'expected {declared["scalarType"]}'
    return None


def _plain(value):
    from ._group_runtime import _wire
    if type(value) in (list, tuple):
        return [_plain(child) for child in value]
    if type(value) is dict:
        return {key: _plain(child) for key, child in value.items()}
    return _wire(value)


def _canonical(value):
    return json.dumps(_plain(value), sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf8')


class GraphInterface:
    """CONTRACT-016 operations over one reference assembly and its accepted documents."""

    def __init__(self, assembly, *, documents, bun_executable: str = 'bun'):
        self._assembly = assembly
        self._documents = tuple(documents)
        self._bun = bun_executable

    # -- catalog ---------------------------------------------------------------------------
    def _catalog(self, tx):
        result = self._assembly.reader_catalog_in_transaction(tx)
        if not isinstance(result, Ok) or not hasattr(result.value, 'modules'):
            return None
        return result.value

    @staticmethod
    def _record(catalog, node_type):
        for module in catalog.modules:
            if module['documentId'] != node_type.document_id or module['moduleId'] != node_type.module_id:
                continue
            for selected in module['types']:
                if selected['kind'] == 'record' and selected['recordId'] == node_type.record_id:
                    type_id = selected['typeId']
                    properties = {p['propertyId']: p for p in module['properties'] if p['typeId'] == type_id}
                    primary = next((k for k in module['keys'] if k['typeId'] == type_id and k['primary']), None)
                    return type_id, properties, primary
        return None

    # -- reads -----------------------------------------------------------------------------
    def read_object_by_key(self, tx: TransactionHandle, *, node_type: NodeType, key: tuple) -> Outcome[GraphObject | GraphNotFound | GraphRefused]:
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        return self._read(tx, catalog, node_type, key)

    def _read(self, tx, catalog, node_type, key):
        from .object_read import ObjectFound, ObjectNotFound
        record = self._record(catalog, node_type)
        if record is None:
            return Ok(GraphRefused(kind='invalid', detail='unknown node type'))
        _, _, primary = record
        if primary is None:
            return Ok(GraphRefused(kind='unsupported', detail='node type has no primary key'))
        try:
            exact = tuple(_exact(v) for v in key)
        except ValueError:
            return Ok(GraphRefused(kind='invalid', detail='key values'))
        if len(exact) != len(primary['propertyIds']):
            return Ok(GraphRefused(kind='invalid', detail='key arity'))
        values = tuple(v.text if type(v) is TextValue and v.kind == 'string' else v for v in exact)
        result = self._assembly.lookup_key_in_transaction(tx, document_id=node_type.document_id, module_id=node_type.module_id,
            record_id=node_type.record_id, key_id=primary['keyId'], values=values, bun_executable=self._bun)
        if not isinstance(result, Ok):
            return result
        if type(result.value) is ObjectNotFound:
            return Ok(GraphNotFound())
        if type(result.value) is not ObjectFound:
            return Ok(GraphRefused(kind='authorization_denied' if result.value.outcome == 'refused' else 'invalid',
                                   detail=getattr(result.value, 'code', getattr(result.value, 'reason', ''))))
        found = result.value.object
        from .contracts import QualifiedOwner
        identity = TypedIdentity(id=str(found.id), type_id=str(found.type_id), definition_pin=found.definition_pin,
                                 owner=QualifiedOwner(document_id=found.document_id, module_id=found.module_id))
        values = tuple((name, _exact(value)) for name, value in found.values)
        return Ok(GraphObject(type=node_type, key=exact, identity=identity, values=values, version=found.version,
                              catalog_revision=found.catalog_revision))

    # -- writes ----------------------------------------------------------------------------
    def apply(self, tx: TransactionHandle, operations: tuple[GraphOperation, ...], *, request_id: str | None = None,
              actor: str | None = None, now: str | None = None) -> Outcome[GraphApplied | GraphRefused]:
        """Apply key-addressed operations as one atomic group (ADR-005 receipts when request_id is given)."""
        if type(operations) is not tuple or not 1 <= len(operations) <= 1024:
            return Ok(GraphRefused(kind='invalid', detail='operations'))
        try:
            digest = sha256(_canonical({'profile': _PROFILE, 'operations': [self._operation_wire(o) for o in operations]})).hexdigest()
        except (ValueError, TypeError, AttributeError):
            return Ok(GraphRefused(kind='invalid', detail='operation shape'))
        entries = [MapEntry(key=GRAPH_ORIGIN_KEY, value=TextValue(kind='string', text=digest))]
        if actor is not None:
            entries.append(MapEntry(key='actor', value=TextValue(kind='string', text=actor)))
        if now is not None:
            entries.append(MapEntry(key='now', value=TextValue(kind='string', text=now)))
        origin = MapValue(entries=tuple(sorted(entries, key=lambda e: e.key)))
        if request_id is not None:
            prior = self._original(tx, request_id)
            if not isinstance(prior, Ok) or type(prior.value) is GraphRefused:
                return prior
            if prior.value is not None:
                return self._replay(tx, prior.value, digest, operations)
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        translated = self._translate(tx, catalog, operations)
        if type(translated) is not tuple:
            return translated
        group_operations, plan = translated
        context = self._assembly.group_context_in_transaction(tx)
        if not isinstance(context, Ok):
            return context
        if not hasattr(context.value, 'input'):
            return Ok(GraphRefused(kind='authorization_denied'))
        from .groups import GroupFailed, RequestConflict, RequestNone
        group_input = context.value.input(group_operations, origin)
        request = RequestNone() if request_id is None else context.value.request(request_id)
        result = self._assembly.apply_in_transaction(tx, group_input, request, documents=self._documents, bun_executable=self._bun)
        if not isinstance(result, Ok):
            return result
        if request_id is not None and type(result.value) is GroupFailed and type(result.value.failure) is RequestConflict:
            prior = self._original(tx, request_id)
            if isinstance(prior, Ok) and prior.value is not None and type(prior.value) is not GraphRefused:
                return self._replay(tx, prior.value, digest, operations)
        return Ok(self._outcome(result.value, plan, operations))

    def _operation_wire(self, operation):
        if not (type(operation) in (PutObject, DeleteObject) and type(operation.type) is NodeType
                or type(operation) in (PutEdge, DeleteEdge) and type(operation.type) is EdgeType):
            raise ValueError('Graph operation required')
        wire = {'operation': operation.operation, 'type': list(operation.type.__getattribute__(f) for f in operation.type.__slots__),
                'key': [_exact(v) for v in operation.key], 'expected': {'state': operation.expected.state}}
        if type(operation) is PutEdge:
            for side in ('source', 'target'):
                ref = getattr(operation, side)
                if type(ref) is not NodeRef or type(ref.type) is not NodeType:
                    raise ValueError('Endpoint node required')
                wire[side] = [[ref.type.document_id, ref.type.module_id, ref.type.record_id], [_exact(v) for v in ref.key]]
        if type(operation.expected) is ExpectVersion:
            if type(operation.expected.version) is not int or operation.expected.version < 1:
                raise ValueError('Positive expected version required')
            wire['expected']['version'] = str(operation.expected.version)
        elif type(operation.expected) not in (ExpectAny, ExpectAbsent):
            raise ValueError('Expectation required')
        if type(operation) in (PutObject, PutEdge):
            names = [name for name, _ in operation.values]
            if len(set(names)) != len(names) or not all(type(n) is str and n for n in names):
                raise ValueError('Unique field names required')
            wire['values'] = sorted([[name, _exact(value)] for name, value in operation.values], key=lambda e: e[0])
        return wire

    def _translate(self, tx, catalog, operations):
        from .groups import (AliasObjectReference, AuthoredValue, CreateEdge, CreateObject, Delete, EndpointChange, RootlessOwnership,
                             StoredObjectReference, TextOrderKey, UpdateEdge, UpdateObject)
        nodes = {}  # (NodeType, canonical key) -> {'ref', 'version', 'values', 'touched'} or None when absent
        edges = {}  # (EdgeType, key text) -> {'edge', 'object', 'edgeVersion', 'objectVersion', 'version', 'endpoints', 'values', 'touched'} or None
        group = []
        plan = []

        def same_ref(a, b):
            if type(a) is StoredObjectReference and type(b) is StoredObjectReference:
                return (a.identity.id, a.identity.type_id) == (b.identity.id, b.identity.type_id)
            return a == b

        def versioned(reference, version, touched):
            return str(version) if not touched and type(reference) is StoredObjectReference else ABSENT

        def node_state(index, node_type, key):
            slot = (node_type, _canonical([_exact(v) for v in key]))
            if slot not in nodes:
                found = self._read(tx, catalog, node_type, key)
                if not isinstance(found, Ok):
                    return found
                if type(found.value) is GraphRefused:
                    return Ok(GraphRefused(kind=found.value.kind, index=index, detail=found.value.detail))
                if type(found.value) is GraphObject:
                    nodes[slot] = {'ref': StoredObjectReference(identity=found.value.identity), 'version': found.value.version,
                                   'values': dict(found.value.values), 'touched': False}
                else:
                    nodes[slot] = None
            return slot

        for index, operation in enumerate(operations):
            key = tuple(_exact(v) for v in operation.key)
            expected = operation.expected
            if type(operation) in (PutObject, DeleteObject):
                record = self._record(catalog, operation.type)
                if record is None:
                    return Ok(GraphRefused(kind='invalid', index=index, detail='unknown node type'))
                _, properties, primary = record
                if primary is None:
                    return Ok(GraphRefused(kind='unsupported', index=index, detail='node type has no primary key'))
                if len(key) != len(primary['propertyIds']):
                    return Ok(GraphRefused(kind='invalid', index=index, detail='key arity'))
                slot = node_state(index, operation.type, operation.key)
                if type(slot) is not tuple:
                    return slot
                node = nodes[slot]
                reference = None if node is None else node['ref']
                version = None if node is None else node['version']
            else:
                association = self._association(tx, catalog, operation.type)
                if association is None:
                    return Ok(GraphRefused(kind='invalid', index=index, detail='unknown association relationship'))
                if len(key) != 1 or type(key[0]) is not TextValue or key[0].kind != 'string':
                    return Ok(GraphRefused(kind='invalid', index=index, detail='edge key is one string'))
                properties = association['properties']
                slot = (operation.type, key[0].text)
                if slot not in edges:
                    found = self._edge_row(tx, operation.type, key[0].text)
                    if not isinstance(found, Ok):
                        return found
                    if type(found.value) is GraphRefused:
                        return Ok(GraphRefused(kind=found.value.kind, index=index, detail=found.value.detail))
                    if found.value is None:
                        edges[slot] = None
                    else:
                        edge_state = self._edge_state(tx, catalog, found.value)
                        if edge_state is None:
                            return Ok(GraphRefused(kind='authorization_denied', index=index))
                        edges[slot] = edge_state
                state = edges[slot]
                reference = None if state is None else state['edge']
                version = None if state is None else state['version']
            if type(expected) is ExpectAbsent and version is not None:
                return Ok(GraphRefused(kind='key_conflict', index=index))
            if type(expected) is ExpectVersion and version is None:
                return Ok(GraphRefused(kind='not_found', index=index))
            if type(expected) is ExpectVersion and expected.version != version:
                return Ok(GraphRefused(kind='version_conflict', index=index, detail=f'live version {version}'))
            if type(operation) in (DeleteObject, DeleteEdge) and version is None:
                return Ok(GraphRefused(kind='not_found', index=index))
            if type(operation) is DeleteObject:
                blocking = self._live_incident(tx, reference, edges)
                if not isinstance(blocking, Ok):
                    return blocking
                if type(blocking.value) is GraphRefused:
                    return Ok(GraphRefused(kind=blocking.value.kind, index=index, detail=blocking.value.detail))
                if blocking.value:
                    return Ok(GraphRefused(kind='has_edges', index=index, detail=f'{blocking.value} association edges'))
                group.append(Delete(operation='delete_object', target=reference, expected_version=versioned(reference, version, node['touched'])))
                plan.append((index, operation, key, 1))
                nodes[slot] = None
                continue
            if type(operation) is DeleteEdge:
                group.append(Delete(operation='delete_edge', target=state['edge'],
                                    expected_version=versioned(state['edge'], state['edgeVersion'], state['touched'])))
                group.append(Delete(operation='delete_object', target=state['object'],
                                    expected_version=versioned(state['object'], state['objectVersion'], state['touched'])))
                plan.append((index, operation, key, 2))
                edges[slot] = None
                continue
            declared = {p['name']: p for p in properties.values()}
            values = tuple(operation.values)
            if type(operation) is PutObject:
                given_map = {name: _exact(value) for name, value in values}
                injected = []
                for pid, key_val in zip(primary['propertyIds'], key):
                    key_name = properties[pid]['name']
                    if key_name in given_map:
                        if given_map[key_name] != key_val:
                            return Ok(GraphRefused(kind='invalid', index=index, detail=f'{key_name}: key field differs from object key'))
                    else:
                        injected.append((key_name, key_val))
                if injected:
                    values = tuple(injected) + values
            elif type(operation) is PutEdge:
                key_name = association['keyName']
                if any(name == key_name for name, _ in values):
                    if _exact(dict(values)[key_name]) != key[0]:
                        return Ok(GraphRefused(kind='invalid', index=index, detail='key field differs from edge key'))
                else:
                    values = ((key_name, key[0]),) + values
            exact_values = []
            for name, value in values:
                exact_val = _declared_kind(declared.get(name), _exact(value))
                problem = _value_problem(declared.get(name), exact_val)
                if problem:
                    return Ok(GraphRefused(kind='invalid', index=index, detail=f'{name}: {problem}'))
                exact_values.append((name, exact_val))
            authored = tuple(AuthoredValue(name=name, value=value) for name, value in exact_values)
            new_values_map = dict(exact_values)
            unset = tuple(sorted(p['name'] for p in properties.values() if p['name'] not in new_values_map))
            if type(operation) is PutObject:
                if node is None:
                    pin = next(iter(self._type_pins(tx, operation.type)), None)
                    if pin is None:
                        return Ok(GraphRefused(kind='authorization_denied', index=index))
                    alias = f'graph-{index}'
                    group.append(CreateObject(type_definition_pin=pin, values=authored, ownership=RootlessOwnership(), alias=alias))
                    nodes[slot] = {'ref': AliasObjectReference(alias=alias), 'version': 1, 'values': new_values_map, 'touched': True}
                else:
                    group.append(UpdateObject(target=reference, set=authored, unset=unset,
                                              expected_version=versioned(reference, version, node['touched'])))
                    changed = new_values_map != node['values']
                    nodes[slot] = {'ref': reference, 'version': version + (1 if changed else 0), 'values': new_values_map, 'touched': True}
                plan.append((index, operation, key, 1))
                continue
            # put_edge: resolve endpoints (earlier operations in this group included)
            endpoint_types = []
            endpoints = []
            for side in ('source', 'target'):
                ref = getattr(operation, side)
                endpoint_record = self._record(catalog, ref.type)
                if endpoint_record is None:
                    return Ok(GraphRefused(kind='endpoint_violation', index=index, detail=f'{side} type'))
                endpoint_types.append(endpoint_record[0])
                endpoint_slot = node_state(index, ref.type, ref.key)
                if type(endpoint_slot) is not tuple:
                    return endpoint_slot
                if nodes[endpoint_slot] is None:
                    return Ok(GraphRefused(kind='endpoint_violation', index=index, detail=f'{side} not found'))
                endpoints.append(nodes[endpoint_slot]['ref'])
            admitted = {(ep['sourceType'], ep['targetType']) for ep in association['endpoints']}
            if (endpoint_types[0], endpoint_types[1]) not in admitted:
                return Ok(GraphRefused(kind='endpoint_violation', index=index, detail='endpoint pair not admitted'))
            if state is None:
                alias = f'graph-{index}'
                group.append(CreateObject(type_definition_pin=association['recordPin'], values=authored, ownership=RootlessOwnership(), alias=alias + '-record'))
                group.append(CreateEdge(relationship_definition_pin=association['relationshipPin'], source=endpoints[0], target=endpoints[1],
                                        values=(), order_key=TextOrderKey(text=key[0].text), alias=alias))
                edges[slot] = {'edge': AliasObjectReference(alias=alias), 'object': AliasObjectReference(alias=alias + '-record'),
                               'edgeVersion': 1, 'objectVersion': 1, 'version': 1, 'endpoints': tuple(endpoints),
                               'values': new_values_map, 'touched': True}
            else:
                group.append(UpdateObject(target=state['object'], set=authored, unset=unset,
                                          expected_version=versioned(state['object'], state['objectVersion'], state['touched'])))
                same_endpoints = all(same_ref(a, b) for a, b in zip(endpoints, state['endpoints']))
                change = ABSENT if same_endpoints else EndpointChange(source=endpoints[0], target=endpoints[1])
                group.append(UpdateEdge(target=state['edge'], set=(), unset=(), endpoint_change=change,
                                        expected_version=versioned(state['edge'], state['edgeVersion'], state['touched'])))
                new_obj_ver = state['objectVersion'] + (1 if new_values_map != state['values'] else 0)
                new_edge_ver = state['edgeVersion'] + (0 if same_endpoints else 1)
                edges[slot] = dict(state, objectVersion=new_obj_ver, edgeVersion=new_edge_ver,
                                   version=new_obj_ver + new_edge_ver - 1, endpoints=tuple(endpoints),
                                   values=new_values_map, touched=True)
            plan.append((index, operation, key, 2))
        if len(group) > 1024:
            return Ok(GraphRefused(kind='invalid', detail='group exceeds 1024 engine operations'))
        return tuple(group), plan

    def _live_incident(self, tx, reference, edges):
        """Association edges still incident to a node once earlier operations of this group apply."""
        from .groups import StoredObjectReference

        def same(a, b):
            if type(a) is StoredObjectReference and type(b) is StoredObjectReference:
                return (a.identity.id, a.identity.type_id) == (b.identity.id, b.identity.type_id)
            return a == b
        live = {slot for slot, state in edges.items() if state is not None and any(same(reference, e) for e in state['endpoints'])}
        if type(reference) is StoredObjectReference:
            from .catalog_runtime import _pin_cursor, _release
            manifest, digest, _ = _release()
            after = None
            while True:
                def observe(cursor, observed, after=after):
                    _pin_cursor(cursor)
                    cursor.execute('SELECT truss.person_graph_incident_edges(%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)',
                                   (int(reference.identity.id), int(reference.identity.type_id), 'both', None,
                                    None if after is None else json.dumps(after), 1000, 8388608,
                                    manifest['releaseId'], digest), prepare=False)
                    return json.loads(bytes(cursor.fetchone()[0]))
                page = self._refusal(self._assembly._host._run_operation(tx, observe, function_call=True))
                if not isinstance(page, Ok) or type(page.value) is GraphRefused:
                    return page
                for row in page.value['edges']:
                    slot = (EdgeType(row['documentId'], row['moduleId'], row['relationshipId']), row['key'])
                    if slot not in edges:
                        live.add(slot)
                if not page.value['more']:
                    break
                last = page.value['edges'][-1]
                after = {'documentId': last['documentId'], 'moduleId': last['moduleId'],
                         'relationshipId': last['relationshipId'], 'key': last['key']}
        return Ok(len(live))

    def _association(self, tx, catalog, edge_type):
        """The association record behind an edge type: its properties, key field and definition pins."""
        if type(edge_type) is not EdgeType:
            return None
        for module in catalog.modules:
            if module['documentId'] != edge_type.document_id or module['moduleId'] != edge_type.module_id:
                continue
            relation = next((r for r in module['relationships'] if r['authoredId'] == edge_type.relationship_id), None)
            if relation is None or relation.get('associationTypeId') is None:
                return None
            record_type, primary, names = self._types(catalog).get(relation['associationTypeId'], (None, None, None))
            if record_type is None or primary is None or len(primary['propertyIds']) != 1:
                return None
            record = self._record(catalog, record_type)
            record_pin = next(iter(self._type_pins(tx, record_type)), None)
            relationship_pin = self._relationship_pin(tx, edge_type)
            if record is None or record_pin is None or relationship_pin is None:
                return None
            return {'relationTypeId': int(relation['relationshipId']), 'recordType': record_type, 'recordTypeId': int(relation['associationTypeId']),
                    'documentId': edge_type.document_id, 'properties': record[1],
                    'keyName': names[primary['propertyIds'][0]], 'recordPin': record_pin, 'relationshipPin': relationship_pin,
                    'endpoints': relation['endpoints']}
        return None

    def _edge_row(self, tx, edge_type, key_text):
        from .catalog_runtime import _pin_cursor, _release
        manifest, digest, _ = _release()

        def observe(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_edge_by_key(%s,%s,%s,%s,%s,%s)', (edge_type.document_id, edge_type.module_id,
                           edge_type.relationship_id, key_text, manifest['releaseId'], digest), prepare=False)
            raw = cursor.fetchone()[0]
            return None if raw is None else json.loads(bytes(raw))
        return self._refusal(self._assembly._host._run_operation(tx, observe, function_call=True))

    @staticmethod
    def _refusal(result):
        if isinstance(result, Error) and result.error.code == 'execution_obligation':
            kind = {'P1403': 'authorization_denied', '22023': 'invalid', '54000': 'invalid', '55P03': 'busy', '0A000': 'unsupported'}.get(result.error.sql_state)
            if kind:
                return Ok(GraphRefused(kind=kind, detail=result.error.sql_state))
        return result

    def _edge_state(self, tx, catalog, row):
        from .contracts import QualifiedOwner
        from .groups import StoredObjectReference
        types = self._types(catalog)
        edge_pin = self._relationship_pin(tx, EdgeType(row['documentId'], row['moduleId'], row['relationshipId']))
        record_info = types.get(int(row['object']['typeId']))
        if edge_pin is None or record_info is None:
            return None
        record_type, _, record_names = record_info
        record_pin = next(iter(self._type_pins(tx, record_type)), None)
        if record_pin is None:
            return None

        def identity(entity_id, type_id, pin, owner):
            return TypedIdentity(id=entity_id, type_id=type_id, definition_pin=pin, owner=QualifiedOwner(document_id=owner[0], module_id=owner[1]))

        endpoints = []
        for side in ('source', 'target'):
            node_info = types.get(int(row[side]['typeId']))
            if node_info is None:
                return None
            node_type, _, _ = node_info
            pin = next(iter(self._type_pins(tx, node_type)), None)
            if pin is None:
                return None
            endpoints.append(StoredObjectReference(identity=identity(row[side]['id'], row[side]['typeId'], pin, (node_type.document_id, node_type.module_id))))
        edge_version, object_version = int(row['edgeVersion']), int(row['object']['version'])
        live_values = {record_names[int(p)]: _cell(cell) for p, cell in row['object']['props'].items() if int(p) in record_names}
        return {'edge': StoredObjectReference(identity=identity(row['edgeId'], row['relTypeId'], edge_pin, (row['documentId'], row['moduleId']))),
                'object': StoredObjectReference(identity=identity(row['object']['id'], row['object']['typeId'], record_pin,
                                                                  (record_type.document_id, record_type.module_id))),
                'edgeVersion': edge_version, 'objectVersion': object_version, 'version': edge_version + object_version - 1,
                'endpoints': tuple(endpoints), 'values': live_values, 'touched': False}

    def _relationship_pin(self, tx, edge_type):
        result = self._assembly.get_relationship_reference_in_transaction(tx, document_id=edge_type.document_id, module_id=edge_type.module_id,
                                                                          relationship_id=edge_type.relationship_id)
        if isinstance(result, Ok) and result.value is not None and hasattr(result.value, 'definition_pin'):
            return result.value.definition_pin
        return None

    @staticmethod
    def _types(catalog):
        types = {}
        for module in catalog.modules:
            for selected in module['types']:
                if selected['kind'] == 'record':
                    type_id = selected['typeId']
                    primary = next((k for k in module['keys'] if k['typeId'] == type_id and k['primary']), None)
                    names = {p['propertyId']: p['name'] for p in module['properties'] if p['typeId'] == type_id}
                    types[type_id] = (NodeType(module['documentId'], module['moduleId'], selected['recordId']), primary, names)
        return types

    def _type_pins(self, tx, node_type):
        result = self._assembly.get_type_reference_in_transaction(tx, document_id=node_type.document_id,
                                                                  module_id=node_type.module_id, record_id=node_type.record_id)
        if isinstance(result, Ok) and result.value is not None and hasattr(result.value, 'definition_pin'):
            yield result.value.definition_pin

    def _outcome(self, value, plan, operations):
        from .groups import GroupFailed, GroupOperationFailure, GroupSuccess, GroupUnavailable, InvalidGroupInput, PreconditionFailed, RequestConflict, UnauthorizedPerson
        if type(value) is GroupSuccess:
            semantic = value.response.semantic
            results = []
            revision = ''
            position = 0
            for index, operation, key, count in plan:
                group_results = semantic.results[position:position + count]
                position += count
                versions = [int(r.deletion_version) if r.outcome == 'deleted' else int(r.version) for r in group_results]
                for result in group_results:
                    for event in result.events:
                        revision = event.xid
                # An edge is its row plus its association object; its version counts both (CONTRACT-016).
                primary = group_results[0]
                record = None
                if count == 2:  # put_edge writes [object, edge]; delete_edge writes [edge, object]
                    edge_result, record_result = group_results[::-1] if type(operation) is PutEdge else group_results
                    primary, record = edge_result, record_result.identity
                outcomes = {r.outcome for r in group_results}
                outcome = primary.outcome if len(outcomes) == 1 else next(o for o in ('created', 'deleted', 'changed') if o in outcomes)
                results.append(GraphOperationResult(index=index, type=operation.type, key=key, identity=primary.identity,
                                                    version=sum(versions) - (count - 1), outcome=outcome, record_identity=record))
            return GraphApplied(results=tuple(results), replayed=value.response.disposition == 'replayed', revision=revision)
        if type(value) is GroupFailed:
            failure = value.failure
            if type(failure) is GroupOperationFailure:
                kind = {'invalid_input': 'invalid', 'key_conflict': 'key_conflict', 'expected_version': 'version_conflict',
                        'not_found': 'not_found', 'dependencies': 'has_edges', 'multiplicity': 'multiplicity'}[failure.operation_code]
                index = None if failure.operation_index is ABSENT else self._graph_index(plan, int(failure.operation_index))
                return GraphRefused(kind=kind, index=index)
            if type(failure) is RequestConflict:
                return GraphRefused(kind='request_conflict')
            if type(failure) is UnauthorizedPerson:
                return GraphRefused(kind='authorization_denied')
            if type(failure) is PreconditionFailed:
                return GraphRefused(kind='version_conflict')
            if type(failure) is InvalidGroupInput:
                return GraphRefused(kind='invalid', detail=base64.b64decode(failure.diagnostic.bytes_base64).decode('utf8', 'replace'))
            return GraphRefused(kind='invalid', detail=type(failure).__name__)
        if type(value) is GroupUnavailable:
            kind = {'receipt_expired': 'request_expired', 'observation': 'busy', 'resource': 'invalid'}.get(value.reason, 'catalog_changed')
            return GraphRefused(kind=kind, detail=value.reason)
        return GraphRefused(kind='invalid', detail=type(value).__name__)

    @staticmethod
    def _graph_index(plan, group_index):
        position = 0
        for index, _, _, count in plan:
            if group_index < position + count:
                return index
            position += count
        return None

    # -- replay ----------------------------------------------------------------------------
    def _original(self, tx, request_id):
        from .catalog_runtime import _pin_cursor, _release
        if type(request_id) is not str or not 1 <= len(request_id.encode('utf8')) <= 1024 or '\0' in request_id:
            return Ok(GraphRefused(kind='invalid', detail='request id'))
        manifest, digest, _ = _release()

        def observe(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_original_request(%s,%s,%s)', (request_id, manifest['releaseId'], digest), prepare=False)
            raw = cursor.fetchone()[0]
            return None if raw is None else json.loads(bytes(raw))
        return self._refusal(self._assembly._host._run_operation(tx, observe, function_call=True))

    def _replay(self, tx, original, digest, operations):
        from ._group_runtime import _artifact
        from .groups import FrozenGroupRequest
        if original['outcome'] == 'expired':
            return Ok(GraphRefused(kind='request_expired'))
        raw_input = base64.b64decode(original['inputBase64'], validate=True)
        retained = json.loads(raw_input)
        entries = {e['key']: e['value'] for e in retained.get('assertedOrigin', {}).get('entries', [])}
        if entries.get(GRAPH_ORIGIN_KEY) != {'kind': 'string', 'text': digest}:
            return Ok(GraphRefused(kind='request_conflict'))
        frame = FrozenGroupRequest(input=_artifact(raw_input),
                                   request=_artifact(base64.b64decode(original['requestBase64'], validate=True)),
                                   documents=_artifact(base64.b64decode(original['documentsBase64'], validate=True)))
        result = self._assembly.recover_group_request_in_transaction(tx, frame)
        if not isinstance(result, Ok):
            return result
        plan = []
        for index, operation in enumerate(operations):
            plan.append((index, operation, tuple(_exact(v) for v in operation.key), 2 if type(operation) in (PutEdge, DeleteEdge) else 1))
        return Ok(self._outcome(result.value, plan, operations))

    # -- edges -----------------------------------------------------------------------------
    def read_edge_by_key(self, tx: TransactionHandle, *, edge_type: EdgeType, key: tuple) -> Outcome[GraphEdge | GraphNotFound | GraphRefused]:
        """One association edge by its key, with both endpoints by node type and key."""
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        if self._association(tx, catalog, edge_type) is None:
            return Ok(GraphRefused(kind='invalid', detail='unknown association relationship'))
        try:
            exact = tuple(_exact(v) for v in key)
        except ValueError:
            return Ok(GraphRefused(kind='invalid', detail='key values'))
        if len(exact) != 1 or type(exact[0]) is not TextValue or exact[0].kind != 'string':
            return Ok(GraphRefused(kind='invalid', detail='edge key is one string'))
        found = self._edge_row(tx, edge_type, exact[0].text)
        if not isinstance(found, Ok) or type(found.value) is GraphRefused:
            return found
        if found.value is None:
            return Ok(GraphNotFound())
        return Ok(self._edge(tx, catalog, found.value, {}))

    def list_incident_edges(self, tx: TransactionHandle, *, node_type: NodeType, key: tuple, direction: Literal['out', 'in', 'both'] = 'both',
                            edge_type: EdgeType | None = None, limit: int = 100,
                            continuation: str | None = None,
                            maximum_bytes: int = 8388608) -> Outcome[EdgePageResult | GraphNotFound | GraphRefused]:
        """Association edges at one node, ordered by relationship id, document, module then edge key in byte order; a self-loop appears once."""
        if (direction not in ('out', 'in', 'both') or type(limit) is not int or not 1 <= limit <= 1000
                or type(maximum_bytes) is not int or not 1 <= maximum_bytes <= 16777216):
            return Ok(GraphRefused(kind='invalid', detail='direction or limit'))
        after = None
        if continuation is not None:
            try:
                decoded_cursor = json.loads(base64.urlsafe_b64decode(continuation.encode('ascii')))
                if (type(decoded_cursor) is not dict
                        or set(decoded_cursor) != {'documentId', 'moduleId', 'relationshipId', 'key'}
                        or not all(type(v) is str and v for v in decoded_cursor.values())):
                    raise ValueError
                after = decoded_cursor
            except (ValueError, TypeError, UnicodeError):
                return Ok(GraphRefused(kind='invalid', detail='continuation'))
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        selected_rel_type = None
        if edge_type is not None:
            association = self._association(tx, catalog, edge_type) if type(edge_type) is EdgeType else None
            if association is None:
                return Ok(GraphRefused(kind='invalid', detail='unknown association relationship'))
            selected_rel_type = association['relationTypeId']
        node = self._read(tx, catalog, node_type, key)
        if not isinstance(node, Ok) or type(node.value) is not GraphObject:
            return node
        from .catalog_runtime import _pin_cursor, _release
        manifest, digest, _ = _release()

        def observe(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_incident_edges(%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)',
                           (int(node.value.identity.id), int(node.value.identity.type_id), direction,
                            selected_rel_type, None if after is None else json.dumps(after), limit, maximum_bytes,
                            manifest['releaseId'], digest), prepare=False)
            return json.loads(bytes(cursor.fetchone()[0]))
        page = self._refusal(self._assembly._host._run_operation(tx, observe, function_call=True))
        if not isinstance(page, Ok) or type(page.value) is GraphRefused:
            return page
        pins = {}
        edges = tuple(self._edge(tx, catalog, row, pins) for row in page.value['edges'])
        token = None
        if page.value['more'] and edges:
            last = page.value['edges'][-1]
            cursor_obj = {'documentId': last['documentId'], 'moduleId': last['moduleId'],
                          'relationshipId': last['relationshipId'], 'key': last['key']}
            token = base64.urlsafe_b64encode(json.dumps(cursor_obj, sort_keys=True, separators=(',', ':')).encode('utf8')).decode('ascii')
        return Ok(EdgePageResult(edges=edges, continuation=token))

    def _edge(self, tx, catalog, row, pins):
        from .contracts import QualifiedOwner
        types = self._types(catalog)

        def decoded(type_id, props):
            _, _, names = types[int(type_id)]
            return tuple(sorted(((names[int(p)], _cell(cell)) for p, cell in props.items() if int(p) in names), key=lambda e: e[0]))

        def endpoint(side):
            node_type, primary, names = types[int(row[side]['typeId'])]
            props = row[side]['props']
            if primary is None:
                return NodeRef(type=node_type, key=())
            return NodeRef(type=node_type, key=tuple(_cell(props[str(p)]) for p in primary['propertyIds'] if str(p) in props))
        edge_type = EdgeType(row['documentId'], row['moduleId'], row['relationshipId'])
        if edge_type not in pins:
            pins[edge_type] = self._relationship_pin(tx, edge_type)
        identity = TypedIdentity(id=row['edgeId'], type_id=row['relTypeId'], definition_pin=pins[edge_type],
                                 owner=QualifiedOwner(document_id=row['documentId'], module_id=row['moduleId']))
        return GraphEdge(type=edge_type, key=(TextValue(kind='string', text=row['key']),), identity=identity,
                         source=endpoint('source'), target=endpoint('target'),
                         values=decoded(row['object']['typeId'], row['object']['props']),
                         version=int(row['edgeVersion']) + int(row['object']['version']) - 1)

    # -- history ---------------------------------------------------------------------------
    def entity_revisions(self, tx: TransactionHandle, *, node_type: NodeType | None = None, edge_type: EdgeType | None = None,
                         key: tuple | None = None, identity: TypedIdentity | None = None, record_identity: TypedIdentity | None = None,
                         limit: int = 100, continuation: int | None = None) -> Outcome[RevisionPage | GraphNotFound | GraphRefused | HistoryNotAvailable]:
        """Revisions newest first with decoded values, actor and database role (CONTRACT-016 history.revisions).

        Pass ``node_type`` for a node or ``edge_type`` for an association edge, and its key or the identity
        returned when it was written (an edge's identity is its edge row; ``record_identity`` is optional).
        """
        if (node_type is None) == (edge_type is None):
            return Ok(GraphRefused(kind='invalid', detail='node_type or edge_type required'))
        if type(limit) is not int or not 1 <= limit <= 1000 or continuation is not None and (type(continuation) is not int or continuation < 1):
            return Ok(GraphRefused(kind='invalid', detail='limit or continuation'))
        if identity is None and key is None:
            return Ok(GraphRefused(kind='invalid', detail='key or identity required'))
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        if node_type is not None:
            record = self._record(catalog, node_type)
            if record is None:
                return Ok(GraphRefused(kind='invalid', detail='unknown node type'))
            if identity is None:
                found = self._read(tx, catalog, node_type, key)
                if not isinstance(found, Ok) or type(found.value) is not GraphObject:
                    return found
                identity = found.value.identity
            events = self._events(tx, 'object', node_type.document_id, node_type.module_id, node_type.record_id, int(identity.id))
            if type(events) is not list:
                return events
            names = {p['propertyId']: p['name'] for p in record[1].values()}
            revisions = [r for r in (self._revision([e], names) for e in events) if r is not None]
        else:
            association = self._association(tx, catalog, edge_type)
            if association is None:
                return Ok(GraphRefused(kind='invalid', detail='unknown association relationship'))
            edge_id = object_id = None
            if identity is None:
                try:
                    exact = tuple(_exact(v) for v in key)
                except ValueError:
                    return Ok(GraphRefused(kind='invalid', detail='key values'))
                if len(exact) != 1 or type(exact[0]) is not TextValue or exact[0].kind != 'string':
                    return Ok(GraphRefused(kind='invalid', detail='edge key is one string'))
                row = self._edge_row(tx, edge_type, exact[0].text)
                if not isinstance(row, Ok) or type(row.value) is GraphRefused:
                    return row
                if row.value is None:
                    return Ok(GraphNotFound())
                edge_id, object_id = int(row.value['edgeId']), int(row.value['object']['id'])
            else:
                edge_id = int(identity.id)
                object_id = None if record_identity is None else int(record_identity.id)
            revisions = self._edge_history(tx, catalog, edge_type, association, edge_id, object_id, {})
            if type(revisions) is not list:
                return revisions
        revisions.sort(key=lambda r: r.version, reverse=True)
        if continuation is not None:
            revisions = [r for r in revisions if r.version < continuation]
        selected = revisions[:limit]
        more = len(revisions) > limit
        return Ok(RevisionPage(revisions=tuple(selected), continuation=selected[-1].version if more else None))

    def _events(self, tx, kind, document_id, module_id, definition_id, entity_id):
        """Every retained event of one entity, oldest first, as (xid, seq, event); or a refusal."""
        from .history import HistoryEntity, HistoryPage
        entity = HistoryEntity(kind=kind, document_id=document_id, module_id=module_id, definition_id=definition_id, id=entity_id)
        events, cursor = [], None
        for _ in range(1_000_000):
            page = self._assembly.page_history_in_transaction(tx, entity=entity, cursor=cursor)
            if not isinstance(page, Ok):
                return page
            if type(page.value) is not HistoryPage:
                return Ok(HistoryNotAvailable(reason=page.value.reason))
            events.extend(page.value.events)
            cursor = page.value.continuation
            if cursor is None or not page.value.events:
                break
        return sorted(events, key=lambda e: (int(e.writer_xid), int(e.seq)))

    def _feed_raw(self, tx, after, limit, documents, maximum_bytes=8388608):
        from .catalog_runtime import _pin_cursor, _release
        manifest, digest, _ = _release()

        def observe(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_read_after(%s,%s,%s::jsonb,%s,%s,%s)',
                           (after, limit, json.dumps(list(documents)), maximum_bytes, manifest['releaseId'], digest), prepare=False)
            return json.loads(bytes(cursor.fetchone()[0]))
        result = self._assembly._host._run_operation(tx, observe, function_call=True)
        if isinstance(result, Error) and result.error.code == 'execution_obligation':
            kind = {'P1403': 'authorization_denied', '22023': 'invalid', '55P03': 'catalog_changed', '54000': 'invalid'}.get(result.error.sql_state)
            if kind:
                return Ok(GraphRefused(kind=kind, detail=result.error.sql_state))
        return result

    def _partner(self, tx, edge_type, xid, kind, key_text):
        """The other half of an association edge, created in transaction xid with the same key."""
        from .catalog_runtime import _pin_cursor, _release
        manifest, digest, _ = _release()

        def observe(cursor, observed):
            _pin_cursor(cursor)
            cursor.execute('SELECT truss.person_graph_association_partner(%s,%s,%s,%s,%s,%s,%s,%s)',
                           (str(xid), edge_type.document_id, edge_type.module_id, edge_type.relationship_id,
                            kind, key_text, manifest['releaseId'], digest), prepare=False)
            return cursor.fetchone()[0]
        return self._refusal(self._assembly._host._run_operation(tx, observe, function_call=True))

    @staticmethod
    def _image(event):
        return event['before'] if event.get('operation') == 'delete' else event['after']

    def _event_key(self, event, association):
        if event.get('operation') not in ('create', 'metadata', 'delete'):
            return None
        image = self._image(event)
        if image.get('kind') == 'edge':
            return (image.get('orderKey') or {}).get('text')
        key_property = next(int(p) for p, d in association['properties'].items() if d['name'] == association['keyName'])
        for item in image['properties']:
            if int(item['propertyId']) == key_property:
                return _cell(item['value']).text
        return None

    def _node_key(self, tx, catalog, endpoint, cache):
        """An endpoint {id, typeId} as a node reference by type and key, from the node's retained history."""
        slot = (endpoint['typeId'], endpoint['id'])
        if slot not in cache:
            info = self._types(catalog).get(int(endpoint['typeId']))
            if info is None:
                return Ok(GraphRefused(kind='authorization_denied', detail='unreadable endpoint type'))
            node_type, primary, _ = info
            events = self._events(tx, 'object', node_type.document_id, node_type.module_id, node_type.record_id, int(endpoint['id']))
            if type(events) is not list:
                return events
            key = ()
            if primary is not None:
                first_event = next((ev for retained in events
                                    if (ev := json.loads(retained.content)).get('operation') in ('create', 'metadata', 'delete')), None)
                if first_event is not None:
                    image = self._image(first_event)
                    by_id = {int(p['propertyId']): _cell(p['value']) for p in image['properties']}
                    key = tuple(by_id.get(int(p)) for p in primary['propertyIds'])
            cache[slot] = NodeRef(type=node_type, key=key)
        return cache[slot]

    def _edge_history(self, tx, catalog, edge_type, association, edge_id, object_id, cache):
        """One history for an association edge: its object's and edge row's events merged per operation, oldest first."""
        relationship_id, record_type = edge_type.relationship_id, association['recordType']
        edge_events = self._events(tx, 'edge', edge_type.document_id, edge_type.module_id, relationship_id, edge_id) if edge_id is not None else []
        if type(edge_events) is not list:
            return edge_events
        object_events = self._events(tx, 'object', record_type.document_id, record_type.module_id, record_type.record_id, object_id) \
            if object_id is not None else []
        if type(object_events) is not list:
            return object_events

        def first_semantic(retained_events):
            for retained in retained_events:
                ev = json.loads(retained.content)
                if ev.get('operation') in ('create', 'metadata', 'delete'):
                    return retained, ev
            return None, None

        if object_id is None and edge_events:
            first_retained, first_ev = first_semantic(edge_events)
            key_text = None if first_ev is None else self._event_key(first_ev, association)
            if key_text is not None:
                partner = self._partner(tx, edge_type, first_retained.writer_xid, 'o', key_text)
                if not isinstance(partner, Ok) or type(partner.value) is GraphRefused:
                    return partner
                object_id = partner.value
            if object_id is not None:
                object_events = self._events(tx, 'object', record_type.document_id, record_type.module_id, record_type.record_id, object_id)
                if type(object_events) is not list:
                    return object_events
        if edge_id is None and object_events:
            first_retained, first_ev = first_semantic(object_events)
            key_text = None if first_ev is None else self._event_key(first_ev, association)
            if key_text is not None:
                partner = self._partner(tx, edge_type, first_retained.writer_xid, 'e', key_text)
                if not isinstance(partner, Ok) or type(partner.value) is GraphRefused:
                    return partner
                edge_id = partner.value
            if edge_id is not None:
                edge_events = self._events(tx, 'edge', edge_type.document_id, edge_type.module_id, relationship_id, edge_id)
                if type(edge_events) is not list:
                    return edge_events
        if not edge_events and not object_events:
            return []  # nothing retained yet (history reads committed events below the snapshot xmin), as for a node
        if not edge_events or not object_events:
            return Ok(HistoryNotAvailable(reason='association pair'))
        cache[('edge-of', record_type, object_id)] = edge_id
        names = {p['propertyId']: p['name'] for p in association['properties'].values()}
        semantic = []
        for side, retained in [('o', e) for e in object_events] + [('e', e) for e in edge_events]:
            ev = json.loads(retained.content)
            if ev.get('operation') in ('create', 'metadata', 'delete'):
                semantic.append((side, retained, ev))
        semantic.sort(key=lambda item: (int(item[1].writer_xid), int(item[1].seq)))
        revisions, state = [], {'o': None, 'e': None, 'oVersion': 0, 'eVersion': 0}
        # The journal does not record which graph operation wrote an event, so adjacency cannot tell one
        # put_edge that changed both halves from two put_edges that each changed one. Within one transaction
        # a create (object then edge row) and a delete (edge row then object) are always written as a pair;
        # every update between them is merged into one revision with the state after the last of them.
        index = 0
        while index < len(semantic):
            side, retained, event = semantic[index]
            xid = retained.writer_xid
            raw_op = event['operation']
            state[side] = self._image(event)
            state[side + 'Version'] = int(event['eventVersion'])
            origin = event.get('origin', {})
            index += 1
            while index < len(semantic):
                next_side, next_retained, next_event = semantic[index]
                if next_retained.writer_xid != xid or next_event['operation'] != raw_op:
                    break
                if raw_op != 'metadata' and next_side == side:
                    break
                state[next_side] = self._image(next_event)
                state[next_side + 'Version'] = int(next_event['eventVersion'])
                origin = next_event.get('origin', origin)
                index += 1
                if raw_op != 'metadata':
                    break
            if state['o'] is None or state['e'] is None:
                continue
            source_ref = self._node_key(tx, catalog, state['e']['source'], cache)
            if type(source_ref) is not NodeRef:
                return source_ref
            target_ref = self._node_key(tx, catalog, state['e']['target'], cache)
            if type(target_ref) is not NodeRef:
                return target_ref
            operation = {'create': 'create', 'metadata': 'update', 'delete': 'delete'}[raw_op]
            asserted = origin.get('asserted', {}).get('entries', [])
            values = tuple(sorted(((names.get(int(p['propertyId']), p['propertyId']), _cell(p['value'])) for p in state['o']['properties']),
                                  key=lambda item: item[0]))
            revisions.append(Revision(version=state['oVersion'] + state['eVersion'] - 1, operation=operation, values=values,
                                      actor=tuple((e['key'], _cell(e['value'])) for e in asserted if e['key'] != GRAPH_ORIGIN_KEY),
                                      database_role=origin.get('databaseRole', ''),
                                      committed_at=max(state['o'].get('updatedAt', ''), state['e'].get('updatedAt', '')), revision=xid,
                                      source=source_ref, target=target_ref))
        return revisions

    # -- feed ------------------------------------------------------------------------------
    def read_feed_after(self, tx: TransactionHandle, *, after: str | None = None, limit: int = 100,
                        document_ids: tuple[str, ...] | None = None, maximum_bytes: int = 8388608) -> Outcome[FeedPage | GraphRefused]:
        """Whole committed transactions after a position, oldest first (CONTRACT-016 feed.read_after).

        An association edge appears once per operation as an edge change (its key, endpoints by node key and its
        object's values), never as its record object and edge row.
        """
        if type(limit) is not int or not 1 <= limit <= 1000 or after is not None and type(after) is not str:
            return Ok(GraphRefused(kind='invalid', detail='limit or position'))
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        documents = tuple(document_ids) if document_ids else tuple(sorted({m['documentId'] for m in catalog.modules}))
        selected_docs = set(documents)
        types = self._types(catalog)
        by_record, by_relation = {}, {}
        for module in catalog.modules:
            if module['documentId'] not in selected_docs:
                continue
            for relation in module['relationships']:
                if relation.get('associationTypeId') is not None:
                    edge_type = EdgeType(module['documentId'], module['moduleId'], relation['authoredId'])
                    association = self._association(tx, catalog, edge_type)
                    if association is not None:
                        by_record[int(relation['associationTypeId'])] = (edge_type, association)
                        by_relation[int(relation['relationshipId'])] = (edge_type, association)
        result = self._feed_raw(tx, after, limit, documents, maximum_bytes)
        if not isinstance(result, Ok) or type(result.value) is GraphRefused:
            return result
        transactions, histories, nodes = [], {}, {}
        for transaction in result.value['transactions']:
            changes, touched = [], []

            def record_touch(edge_type, key_text, association, side_key, entity_id):
                for entry in reversed(touched):
                    if entry['edgeType'] == edge_type and entry['key'] == key_text:
                        existing = entry.get(side_key)
                        if existing is None or existing == entity_id:
                            entry[side_key] = entity_id
                            return
                        break
                touched.append({'edgeType': edge_type, 'key': key_text, 'association': association, side_key: entity_id})

            for fact in transaction['facts']:
                event = json.loads(base64.b64decode(fact['eventBase64'], validate=True))
                if event.get('operation') not in ('create', 'metadata', 'delete'):
                    continue
                type_id = int(fact['typeId'])
                if fact['kind'] == 'e':
                    if type_id in by_relation:
                        edge_type, association = by_relation[type_id]
                        record_touch(edge_type, self._event_key(event, association), association, 'edge', int(fact['id']))
                    continue
                if type_id in by_record:
                    edge_type, association = by_record[type_id]
                    record_touch(edge_type, self._event_key(event, association), association, 'object', int(fact['id']))
                    continue
                selected = types.get(type_id)
                if selected is None:
                    continue
                node_type, primary, names = selected
                image = self._image(event)
                by_id = {int(p['propertyId']): _cell(p['value']) for p in image['properties']}
                key = tuple(by_id.get(pid) for pid in primary['propertyIds']) if primary else ()
                origin = event.get('origin', {})
                changes.append(FeedChange(type=node_type, key=key, id=fact['id'],
                    operation={'create': 'create', 'metadata': 'update', 'delete': 'delete'}[event['operation']],
                    version=int(fact['version']),
                    values=tuple(sorted(((names.get(pid, str(pid)), value) for pid, value in by_id.items()), key=lambda item: item[0])),
                    actor=tuple((e['key'], _cell(e['value'])) for e in origin.get('asserted', {}).get('entries', []) if e['key'] != GRAPH_ORIGIN_KEY),
                    database_role=origin.get('databaseRole', ''), at=fact['at']))
            for slot in touched:
                edge_type, key_text = slot['edgeType'], slot['key']
                cache_key = (edge_type, slot.get('edge'), slot.get('object'))
                if cache_key not in histories:
                    histories[cache_key] = self._edge_history(tx, catalog, edge_type, slot['association'], slot.get('edge'), slot.get('object'), nodes)
                history = histories[cache_key]
                if type(history) is not list:
                    if not isinstance(history, Ok) or type(history.value) is GraphRefused:
                        return history
                    kind = 'authorization_denied' if getattr(history.value, 'reason', '') == 'authorization' else 'invalid'
                    return Ok(GraphRefused(kind=kind, detail=f'history_unavailable:{getattr(history.value, "reason", "")}'))
                edge_id = slot.get('edge')
                if edge_id is None:
                    edge_id = nodes.get(('edge-of', slot['association']['recordType'], slot.get('object')), '')
                for revision in history:
                    if revision.revision != transaction['writerXid']:
                        continue
                    changes.append(FeedChange(type=edge_type, key=(TextValue(kind='string', text=key_text),), id=str(edge_id),
                                              operation=revision.operation, version=revision.version, values=revision.values,
                                              actor=revision.actor, database_role=revision.database_role, at=revision.committed_at,
                                              source=revision.source, target=revision.target))
            transactions.append(FeedTransaction(position=transaction['position'], changes=tuple(changes)))
        return Ok(FeedPage(transactions=tuple(transactions), next=result.value['next']))

    @staticmethod
    def _revision(events, names):
        for retained in events:
            event = json.loads(retained.content)
            operation = event.get('operation')
            if operation not in ('create', 'metadata', 'delete'):
                continue
            image = event['before'] if operation == 'delete' else event['after']
            values = tuple(sorted(((names.get(int(p['propertyId']), p['propertyId']), _cell(p['value'])) for p in image['properties']),
                                  key=lambda item: item[0]))
            origin = event.get('origin', {})
            asserted = origin.get('asserted', {}).get('entries', [])
            actor = tuple((e['key'], _cell(e['value'])) for e in asserted if e['key'] != GRAPH_ORIGIN_KEY)
            return Revision(version=int(event['eventVersion']),
                            operation={'create': 'create', 'metadata': 'update', 'delete': 'delete'}[operation],
                            values=values, actor=actor, database_role=origin.get('databaseRole', ''),
                            committed_at=image.get('updatedAt', ''), revision=retained.writer_xid)
        return None
