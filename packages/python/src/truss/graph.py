# SPDX-License-Identifier: MIT OR Apache-2.0
"""Graph interface over accepted UMF records and association relationships (CONTRACT-016, ADR-011).

A thin host over Weft's graph compile/check pairs (CONTRACT-020, ADR-010). Each
method builds the pair's input from its typed arguments, runs the pair in the
caller's transaction under host custody and decodes the outcome. Weft owns
planning, statements, validation and decoding of native payloads. The host owns
commit, rollback and the connection.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from ._group_runtime import _wire
from .contracts import (BooleanValue, ExactValue, LocalTimestampValue, MapEntry, MapValue, NullValue, QualifiedOwner, SequenceValue,
                        TextValue, TypedIdentity)
from .execution import Error, ExecutionFailure, Ok, Outcome, TransactionHandle
from .host_operations import run_operation_in_transaction

__all__ = (
    'ExpectAny', 'ExpectAbsent', 'ExpectVersion', 'Expectation', 'NodeType', 'PutObject', 'DeleteObject', 'GraphOperation',
    'GraphOperationResult', 'GraphApplied', 'GraphRefused', 'GraphObject', 'GraphNotFound', 'Revision', 'RevisionPage',
    'GraphInterface', 'FeedChange', 'FeedTransaction', 'FeedPage', 'EdgeType', 'NodeRef', 'PutEdge', 'DeleteEdge',
    'GraphEdge', 'EdgePageResult',
)

GRAPH_ORIGIN_KEY = 'truss.graph.request'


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
    changed_at: str
    revision: str
    source: NodeRef | None = None
    target: NodeRef | None = None

    @property
    def committed_at(self) -> str:
        """Compatibility alias for changed_at."""
        return self.changed_at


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
    changed_at: str
    source: NodeRef | None = None
    target: NodeRef | None = None

    @property
    def at(self) -> str:
        """Compatibility alias for changed_at."""
        return self.changed_at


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


# -- typed arguments to CONTRACT-020 input -------------------------------------------------------
def _cells(key):
    return [_wire(_exact(v)) for v in key]


def _type(t):
    if type(t) is NodeType:
        return {'document_id': t.document_id, 'module_id': t.module_id, 'record_id': t.record_id}
    if type(t) is EdgeType:
        return {'document_id': t.document_id, 'module_id': t.module_id, 'relationship_id': t.relationship_id}
    raise ValueError('Node or edge type required')


def _ref(ref):
    if type(ref) is not NodeRef or type(ref.type) is not NodeType:
        raise ValueError('Endpoint node required')
    return {'type': _type(ref.type), 'key': _cells(ref.key)}


def _expected(expected):
    if type(expected) is ExpectVersion:
        return {'state': 'version', 'version': str(expected.version)}
    if type(expected) not in (ExpectAny, ExpectAbsent):
        raise ValueError('Expectation required')
    return {'state': expected.state}


def _operation(operation):
    wire = {'operation': operation.operation, 'type': _type(operation.type), 'key': _cells(operation.key),
            'expected': _expected(operation.expected)}
    if type(operation) is PutEdge:
        wire['source'], wire['target'] = _ref(operation.source), _ref(operation.target)
    if type(operation) in (PutObject, PutEdge):
        wire['values'] = [[name, _wire(_exact(value))] for name, value in operation.values]
    return wire


def _identity_wire(identity):
    if identity is None:
        return None
    return {'id': identity.id, 'type_id': identity.type_id, 'definition_pin': identity.definition_pin,
            'owner': {'document_id': identity.owner.document_id, 'module_id': identity.owner.module_id}}


def _text(value):
    return str(value) if type(value) is int else value  # a non-integer stays as given: Weft refuses it


def _release():
    from .catalog_runtime import _verified_release
    return {'manifest_base64': base64.b64encode(_verified_release()[0]).decode('ascii')}


# -- outcome JSON to typed results ---------------------------------------------------------------
def _cell(cell):
    kind = cell['kind']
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


def _decoded_type(t):
    if 'record_id' in t:
        return NodeType(t['document_id'], t['module_id'], t['record_id'])
    return EdgeType(t['document_id'], t['module_id'], t['relationship_id'])


def _decoded_key(key):
    return tuple(None if cell is None else _cell(cell) for cell in key)  # a feed node key may hold null (CONTRACT-020 R-9)


def _decoded_ref(ref):
    return None if ref is None else NodeRef(type=_decoded_type(ref['type']), key=_decoded_key(ref['key']))


def _decoded_identity(identity):
    if identity is None:
        return None
    owner = identity['owner']
    return TypedIdentity(id=identity['id'], type_id=identity['type_id'], definition_pin=identity['definition_pin'],
                         owner=QualifiedOwner(document_id=owner['document_id'], module_id=owner['module_id']))


def _pairs(pairs):
    return tuple((name, _cell(cell)) for name, cell in pairs)


def _decoded_edge(v):
    return GraphEdge(type=_decoded_type(v['type']), key=_decoded_key(v['key']), identity=_decoded_identity(v['identity']),
                     source=_decoded_ref(v['source']), target=_decoded_ref(v['target']), values=_pairs(v['values']),
                     version=int(v['version']))


def _decoded_object(v):
    return GraphObject(type=_decoded_type(v['type']), key=_decoded_key(v['key']), identity=_decoded_identity(v['identity']),
                       values=_pairs(v['values']), version=int(v['version']), catalog_revision=int(v['catalog_revision']))


def _decoded_applied(v):
    return GraphApplied(replayed=v['replayed'], revision=v['revision'], results=tuple(
        GraphOperationResult(index=int(r['index']), type=_decoded_type(r['type']), key=_decoded_key(r['key']),
                             identity=_decoded_identity(r['identity']), version=int(r['version']), outcome=r['outcome'],
                             record_identity=_decoded_identity(r['record_identity'])) for r in v['results']))


def _decoded_edges(v):
    return EdgePageResult(edges=tuple(_decoded_edge(e) for e in v['edges']), continuation=v['continuation'])


def _revision(r):
    return Revision(version=int(r['version']), operation=r['operation'], values=_pairs(r['values']), actor=_pairs(r['actor']),
                    database_role=r['database_role'], changed_at=r['committed_at'], revision=r['revision'],
                    source=_decoded_ref(r['source']), target=_decoded_ref(r['target']))


def _decoded_revisions(v):
    return RevisionPage(revisions=tuple(_revision(r) for r in v['revisions']),
                        continuation=None if v['continuation'] is None else int(v['continuation']))


def _change(c):
    return FeedChange(type=_decoded_type(c['type']), key=_decoded_key(c['key']), id=c['id'], operation=c['operation'],
                      version=int(c['version']), values=_pairs(c['values']), actor=_pairs(c['actor']),
                      database_role=c['database_role'], changed_at=c['at'], source=_decoded_ref(c['source']), target=_decoded_ref(c['target']))


def _decoded_feed(v):
    return FeedPage(next=v['next'], transactions=tuple(
        FeedTransaction(position=t['position'], changes=tuple(_change(c) for c in t['changes'])) for t in v['transactions']))


_REFUSALS = frozenset({'version_conflict', 'key_conflict', 'not_found', 'has_edges', 'endpoint_violation', 'multiplicity', 'invalid',
                       'request_conflict', 'request_expired', 'catalog_changed', 'authorization_denied', 'busy', 'unsupported'})


def graph_outcome(outcome, decode):
    """Map a Weft outcome envelope (inside the host's Ok) to the typed result (CONTRACT-020 T2)."""
    if isinstance(outcome, Error):
        return outcome
    envelope = outcome.value
    try:
        kind = envelope['outcome']
        if kind == 'ok':
            value = envelope['value']
            if value['kind'] == 'not_found':
                return Ok(GraphNotFound())
            if value['kind'] == 'history_unavailable':
                return Ok(HistoryNotAvailable(reason=value['reason']))
            return Ok(decode(value))
        if kind == 'refused' and envelope['code'] in _REFUSALS:
            detail = envelope.get('detail', {})
            index = detail.get('index')
            return Ok(GraphRefused(kind=envelope['code'], index=None if index is None else int(index), detail=detail.get('message', '')))
        if kind == 'error' and envelope.get('class') == 'cancelled':
            return Error(ExecutionFailure('cancelled', envelope['message']))
        if kind == 'error' and envelope.get('class') == 'native':
            return Error(ExecutionFailure('execution_obligation', envelope['message'], sql_state=envelope['sqlstate']))
        return Error(ExecutionFailure('execution_obligation', f'{envelope.get("code") or envelope.get("class")}: {envelope.get("message", "")}'))
    except (KeyError, TypeError, ValueError, AttributeError):
        return Error(ExecutionFailure('execution_obligation', 'Weft outcome has an unexpected shape'))


class GraphInterface:
    """CONTRACT-016 operations over one reference assembly and its accepted documents."""

    def __init__(self, assembly, *, documents, bun_executable: str = 'bun'):
        self._assembly = assembly
        self._documents = tuple(documents)  # bun_executable is accepted and ignored (CONTRACT-020 T2)

    def _run(self, tx, operation, build, decode):
        try:
            payload = {'release': _release(), **build()}
        except (ValueError, TypeError, AttributeError):
            return Ok(GraphRefused(kind='invalid', detail='operation shape' if operation == 'graph.apply' else 'key values'))
        return graph_outcome(run_operation_in_transaction(self._assembly._host, tx, operation, payload), decode)

    def read_object_by_key(self, tx: TransactionHandle, *, node_type: NodeType, key: tuple) -> Outcome[GraphObject | GraphNotFound | GraphRefused]:
        return self._run(tx, 'object.read_by_key', lambda: {'type': _type(node_type), 'key': _cells(key)}, _decoded_object)

    def apply(self, tx: TransactionHandle, operations: tuple[GraphOperation, ...], *, request_id: str | None = None,
              actor: str | None = None, now: str | None = None) -> Outcome[GraphApplied | GraphRefused]:
        """Apply key-addressed operations as one atomic group (ADR-005 receipts when request_id is given)."""
        if type(operations) is not tuple:
            return Ok(GraphRefused(kind='invalid', detail='operations'))
        documents = lambda: [{'document_id': d.document_id, 'source_text': d.content.decode('utf8')} for d in self._documents]
        return self._run(tx, 'graph.apply', lambda: {'documents': documents(), 'operations': [_operation(o) for o in operations],
                                                     'request_id': request_id, 'actor': actor, 'now': now}, _decoded_applied)

    def read_edge_by_key(self, tx: TransactionHandle, *, edge_type: EdgeType, key: tuple) -> Outcome[GraphEdge | GraphNotFound | GraphRefused]:
        """One association edge by its key, with both endpoints by node type and key."""
        return self._run(tx, 'edge.read_by_key', lambda: {'type': _type(edge_type), 'key': _cells(key)}, _decoded_edge)

    def list_incident_edges(self, tx: TransactionHandle, *, node_type: NodeType, key: tuple, direction: Literal['out', 'in', 'both'] = 'both',
                            edge_type: EdgeType | None = None, limit: int = 100,
                            continuation: str | None = None,
                            maximum_bytes: int = 8388608) -> Outcome[EdgePageResult | GraphNotFound | GraphRefused]:
        """Association edges at one node, ordered by relationship id, document, module then edge key in byte order; a self-loop appears once."""
        return self._run(tx, 'edges.neighborhood', lambda: {
            'node': {'type': _type(node_type), 'key': _cells(key)}, 'direction': direction,
            'relationship': None if edge_type is None else _type(edge_type), 'limit': _text(limit),
            'continuation': continuation, 'maximum_bytes': _text(maximum_bytes)}, _decoded_edges)

    def entity_revisions(self, tx: TransactionHandle, *, node_type: NodeType | None = None, edge_type: EdgeType | None = None,
                         key: tuple | None = None, identity: TypedIdentity | None = None, record_identity: TypedIdentity | None = None,
                         limit: int = 100, continuation: int | None = None) -> Outcome[RevisionPage | GraphNotFound | GraphRefused | HistoryNotAvailable]:
        """Revisions newest first with decoded values, actor and database role (CONTRACT-016 history.revisions).

        Pass ``node_type`` for a node or ``edge_type`` for an association edge, and its key or the identity
        returned when it was written (an edge's identity is its edge row; ``record_identity`` is optional).
        """
        if (node_type is None) == (edge_type is None):
            return Ok(GraphRefused(kind='invalid', detail='node_type or edge_type required'))
        return self._run(tx, 'history.revisions', lambda: {
            'type': _type(node_type or edge_type), 'key': None if key is None else _cells(key),
            'identity': _identity_wire(identity), 'record_identity': _identity_wire(record_identity),
            'limit': _text(limit), 'continuation': _text(continuation)}, _decoded_revisions)

    def read_feed_after(self, tx: TransactionHandle, *, after: str | None = None, limit: int = 100,
                        document_ids: tuple[str, ...] | None = None, maximum_bytes: int = 8388608) -> Outcome[FeedPage | GraphRefused]:
        """Whole committed transactions after a position, oldest first (CONTRACT-016 feed.read_after).

        An association edge appears once per operation as an edge change (its key, endpoints by node key and its
        object's values), never as its record object and edge row.
        """
        return self._run(tx, 'feed.read_after', lambda: {
            'after': after, 'limit': _text(limit), 'document_ids': None if document_ids is None else list(document_ids),
            'maximum_bytes': _text(maximum_bytes)}, _decoded_feed)
