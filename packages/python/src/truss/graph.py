# SPDX-License-Identifier: MIT OR Apache-2.0
"""Graph interface over accepted UMF records (CONTRACT-016, ADR-011).

Key-addressed writes, reads by key and decoded history composed from the engine's
group, key-read and history operations. Every call runs in the caller's
transaction; the host owns commit, rollback and the connection.

Scope of this module (0.0.57 draft): nodes are UMF records addressed by their
primary key. Association edges (CONTRACT-016 "Association edges") are not yet
supported by the engine and are refused.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal, TypeAlias

from .contracts import ABSENT, BooleanValue, ExactValue, MapEntry, MapValue, NullValue, SequenceValue, TextValue, TypedIdentity
from .execution import Error, Ok, Outcome, TransactionHandle

__all__ = (
    'ExpectAny', 'ExpectAbsent', 'ExpectVersion', 'Expectation', 'NodeType', 'PutObject', 'DeleteObject', 'GraphOperation',
    'GraphOperationResult', 'GraphApplied', 'GraphRefused', 'GraphObject', 'GraphNotFound', 'Revision', 'RevisionPage',
    'GraphInterface', 'FeedChange', 'FeedTransaction', 'FeedPage',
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


GraphOperation: TypeAlias = PutObject | DeleteObject


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphOperationResult:
    index: int
    type: NodeType
    key: tuple[ExactValue, ...]
    identity: TypedIdentity
    version: int
    outcome: Literal['created', 'changed', 'unchanged', 'deleted']


@dataclass(frozen=True, slots=True, kw_only=True)
class GraphApplied:
    results: tuple[GraphOperationResult, ...]
    replayed: bool
    revision: str
    outcome: Literal['applied'] = field(default='applied', init=False)


RefusalKind: TypeAlias = Literal['version_conflict', 'key_conflict', 'not_found', 'has_edges', 'endpoint_violation',
                                 'multiplicity', 'invalid', 'request_conflict', 'request_expired', 'catalog_changed',
                                 'authorization_denied', 'busy', 'unsupported']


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
    values: tuple[tuple[str, object], ...]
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
    type: NodeType
    key: tuple[ExactValue, ...]
    id: str
    operation: Literal['create', 'update', 'delete']
    version: int
    values: tuple[tuple[str, ExactValue], ...]
    actor: tuple[tuple[str, ExactValue], ...]
    database_role: str
    at: str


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
    if isinstance(value, (TextValue, BooleanValue, NullValue, SequenceValue, MapValue)):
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
    return TextValue(kind=kind, text=cell['text'])


_SCALAR_KINDS = {'string': ('string',), 'integer': ('integer',), 'decimal': ('decimal', 'integer'), 'boolean': ('boolean',),
                 'timestamp': ('timestamp',), 'date': ('date',), 'binary': ('binary',)}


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
        return Ok(GraphObject(type=node_type, key=exact, identity=identity, values=found.values, version=found.version,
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
            if not isinstance(prior, Ok):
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
        from .groups import RequestNone
        group_input = context.value.input(group_operations, origin)
        request = RequestNone() if request_id is None else context.value.request(request_id)
        result = self._assembly.apply_in_transaction(tx, group_input, request, documents=self._documents, bun_executable=self._bun)
        if not isinstance(result, Ok):
            return result
        return Ok(self._outcome(result.value, plan, operations))

    def _operation_wire(self, operation):
        if type(operation) not in (PutObject, DeleteObject) or type(operation.type) is not NodeType:
            raise ValueError('Graph operation required')
        wire = {'operation': operation.operation, 'type': [operation.type.document_id, operation.type.module_id, operation.type.record_id],
                'key': [_exact(v) for v in operation.key], 'expected': {'state': operation.expected.state}}
        if type(operation.expected) is ExpectVersion:
            if type(operation.expected.version) is not int or operation.expected.version < 1:
                raise ValueError('Positive expected version required')
            wire['expected']['version'] = str(operation.expected.version)
        elif type(operation.expected) not in (ExpectAny, ExpectAbsent):
            raise ValueError('Expectation required')
        if type(operation) is PutObject:
            names = [name for name, _ in operation.values]
            if len(set(names)) != len(names) or not all(type(n) is str and n for n in names):
                raise ValueError('Unique field names required')
            wire['values'] = sorted([[name, _exact(value)] for name, value in operation.values], key=lambda e: e[0])
        return wire

    def _translate(self, tx, catalog, operations):
        from .groups import AliasObjectReference, AuthoredValue, CreateObject, Delete, RootlessOwnership, StoredObjectReference, UpdateObject
        local = {}  # (type, canonical key) -> [reference, version or None if deleted, identity or None]
        group = []
        plan = []
        for index, operation in enumerate(operations):
            record = self._record(catalog, operation.type)
            if record is None:
                return Ok(GraphRefused(kind='invalid', index=index, detail='unknown node type'))
            _, properties, primary = record
            key = tuple(_exact(v) for v in operation.key)
            slot = (operation.type, _canonical(list(key)))
            if slot in local:
                reference, version, identity = local[slot]
            else:
                found = self._read(tx, catalog, operation.type, operation.key)
                if not isinstance(found, Ok):
                    return found
                if type(found.value) is GraphRefused:
                    return Ok(GraphRefused(kind=found.value.kind, index=index, detail=found.value.detail))
                if type(found.value) is GraphObject:
                    reference, version, identity = StoredObjectReference(identity=found.value.identity), found.value.version, found.value.identity
                else:
                    reference, version, identity = None, None, None
            expected = operation.expected
            if type(expected) is ExpectAbsent and version is not None:
                return Ok(GraphRefused(kind='key_conflict', index=index))
            if type(expected) is ExpectVersion and version is None:
                return Ok(GraphRefused(kind='not_found', index=index))
            if type(expected) is ExpectVersion and expected.version != version:
                return Ok(GraphRefused(kind='version_conflict', index=index, detail=f'live version {version}'))
            if type(operation) is DeleteObject:
                if version is None:
                    return Ok(GraphRefused(kind='not_found', index=index))
                group.append(Delete(operation='delete_object', target=reference,
                                    expected_version=str(version) if type(reference) is StoredObjectReference else ABSENT))
                plan.append((index, operation, key, identity))
                local[slot] = (None, None, None)
                continue
            declared = {p['name']: p for p in properties.values()}
            for name, value in operation.values:
                problem = _value_problem(declared.get(name), _exact(value))
                if problem:
                    return Ok(GraphRefused(kind='invalid', index=index, detail=f'{name}: {problem}'))
            authored = tuple(AuthoredValue(name=name, value=_exact(value)) for name, value in operation.values)
            if version is None:
                pin = next((t for t in self._type_pins(tx, operation.type)), None)
                if pin is None:
                    return Ok(GraphRefused(kind='authorization_denied', index=index))
                alias = f'graph-{index}'
                group.append(CreateObject(type_definition_pin=pin, values=authored, ownership=RootlessOwnership(), alias=alias))
                local[slot] = (AliasObjectReference(alias=alias), 1, None)
            else:
                given = {name for name, _ in operation.values}
                unset = tuple(sorted(p['name'] for p in properties.values() if p['name'] not in given))
                group.append(UpdateObject(target=reference, set=authored, unset=unset,
                                          expected_version=str(version) if type(reference) is StoredObjectReference else ABSENT))
                local[slot] = (reference, version + 1, identity)
            plan.append((index, operation, key, identity))
        return tuple(group), plan

    def _type_pins(self, tx, node_type):
        result = self._assembly.get_type_reference_in_transaction(tx, document_id=node_type.document_id,
                                                                  module_id=node_type.module_id, record_id=node_type.record_id)
        if isinstance(result, Ok) and result.value is not None and hasattr(result.value, 'definition_pin'):
            yield result.value.definition_pin

    def _outcome(self, value, plan, operations):
        from .groups import GroupFailed, GroupOperationFailure, GroupSuccess, GroupUnavailable, PreconditionFailed, RequestConflict, UnauthorizedPerson
        if type(value) is GroupSuccess:
            semantic = value.response.semantic
            results = []
            revision = ''
            for (index, operation, key, _), result in zip(plan, semantic.results):
                if result.outcome == 'deleted':
                    version = int(result.deletion_version)
                else:
                    version = int(result.version)
                for event in result.events:
                    revision = event.xid
                results.append(GraphOperationResult(index=index, type=operation.type, key=key, identity=result.identity,
                                                    version=version, outcome=result.outcome))
            return GraphApplied(results=tuple(results), replayed=value.response.disposition == 'replayed', revision=revision)
        if type(value) is GroupFailed:
            failure = value.failure
            if type(failure) is GroupOperationFailure:
                kind = {'invalid_input': 'invalid', 'key_conflict': 'key_conflict', 'expected_version': 'version_conflict',
                        'not_found': 'not_found', 'dependencies': 'has_edges', 'multiplicity': 'multiplicity'}[failure.operation_code]
                index = None if failure.operation_index is ABSENT else plan[int(failure.operation_index)][0]
                return GraphRefused(kind=kind, index=index)
            if type(failure) is RequestConflict:
                return GraphRefused(kind='request_conflict')
            if type(failure) is UnauthorizedPerson:
                return GraphRefused(kind='authorization_denied')
            if type(failure) is PreconditionFailed:
                return GraphRefused(kind='version_conflict')
            return GraphRefused(kind='invalid', detail=type(failure).__name__)
        if type(value) is GroupUnavailable:
            kind = {'receipt_expired': 'request_expired', 'observation': 'busy', 'resource': 'invalid'}.get(value.reason, 'catalog_changed')
            return GraphRefused(kind=kind, detail=value.reason)
        return GraphRefused(kind='invalid', detail=type(value).__name__)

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
        result = self._assembly._host._run_operation(tx, observe, function_call=True)
        if isinstance(result, Error) and result.error.code == 'execution_obligation' and result.error.sql_state == 'P1403':
            return Ok(GraphRefused(kind='authorization_denied'))
        return result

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
            plan.append((index, operation, tuple(_exact(v) for v in operation.key), None))
        return Ok(self._outcome(result.value, plan, operations))

    # -- history ---------------------------------------------------------------------------
    def entity_revisions(self, tx: TransactionHandle, *, node_type: NodeType, key: tuple | None = None, identity: TypedIdentity | None = None,
                         limit: int = 100, continuation: int | None = None) -> Outcome[RevisionPage | GraphNotFound | GraphRefused | HistoryNotAvailable]:
        """Revisions newest first with decoded values, actor and database role (CONTRACT-016 history.revisions)."""
        from .history import HistoryEntity, HistoryPage
        if type(limit) is not int or not 1 <= limit <= 1000 or continuation is not None and (type(continuation) is not int or continuation < 1):
            return Ok(GraphRefused(kind='invalid', detail='limit or continuation'))
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        record = self._record(catalog, node_type)
        if record is None:
            return Ok(GraphRefused(kind='invalid', detail='unknown node type'))
        _, properties, _ = record
        if identity is None:
            if key is None:
                return Ok(GraphRefused(kind='invalid', detail='key or identity required'))
            found = self._read(tx, catalog, node_type, key)
            if not isinstance(found, Ok) or type(found.value) is not GraphObject:
                return found
            identity = found.value.identity
        entity = HistoryEntity(kind='object', document_id=node_type.document_id, module_id=node_type.module_id,
                               definition_id=node_type.record_id, id=int(identity.id))
        names = {p['propertyId']: p['name'] for p in properties.values()}
        revisions = []
        cursor = None
        for _ in range(1_000_000):
            page = self._assembly.page_history_in_transaction(tx, entity=entity, cursor=cursor)
            if not isinstance(page, Ok):
                return page
            if type(page.value) is not HistoryPage:
                return Ok(HistoryNotAvailable(reason=page.value.reason))
            if not page.value.events:
                break
            revisions.append(self._revision(page.value.events, names))
            cursor = page.value.continuation
            if cursor is None:
                break
        revisions = [r for r in revisions if r is not None]
        revisions.sort(key=lambda r: r.version, reverse=True)
        if continuation is not None:
            revisions = [r for r in revisions if r.version < continuation]
        selected = revisions[:limit]
        more = len(revisions) > limit
        return Ok(RevisionPage(revisions=tuple(selected), continuation=selected[-1].version if more else None))

    # -- feed ------------------------------------------------------------------------------
    def read_feed_after(self, tx: TransactionHandle, *, after: str | None = None, limit: int = 100,
                        document_ids: tuple[str, ...] | None = None, maximum_bytes: int = 8388608) -> Outcome[FeedPage | GraphRefused]:
        """Whole committed transactions after a position, oldest first (CONTRACT-016 feed.read_after)."""
        from .catalog_runtime import _pin_cursor, _release
        if type(limit) is not int or not 1 <= limit <= 1000 or after is not None and type(after) is not str:
            return Ok(GraphRefused(kind='invalid', detail='limit or position'))
        catalog = self._catalog(tx)
        if catalog is None:
            return Ok(GraphRefused(kind='authorization_denied'))
        documents = tuple(document_ids) if document_ids else tuple(sorted({m['documentId'] for m in catalog.modules}))
        types = {}
        for module in catalog.modules:
            for selected in module['types']:
                if selected['kind'] == 'record':
                    type_id = selected['typeId']
                    primary = next((k for k in module['keys'] if k['typeId'] == type_id and k['primary']), None)
                    names = {p['propertyId']: p['name'] for p in module['properties'] if p['typeId'] == type_id}
                    types[type_id] = (NodeType(module['documentId'], module['moduleId'], selected['recordId']), primary, names)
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
        if not isinstance(result, Ok):
            return result
        transactions = []
        for transaction in result.value['transactions']:
            changes = []
            for fact in transaction['facts']:
                if fact['kind'] != 'o':
                    continue
                event = json.loads(base64.b64decode(fact['eventBase64'], validate=True))
                if event.get('operation') not in ('create', 'metadata', 'delete'):
                    continue
                selected = types.get(int(fact['typeId']))
                if selected is None:
                    continue
                node_type, primary, names = selected
                image = event['before'] if event['operation'] == 'delete' else event['after']
                by_id = {int(p['propertyId']): _cell(p['value']) for p in image['properties']}
                key = tuple(by_id.get(pid) for pid in primary['propertyIds']) if primary else ()
                origin = event.get('origin', {})
                changes.append(FeedChange(type=node_type, key=key, id=fact['id'],
                    operation={'create': 'create', 'metadata': 'update', 'delete': 'delete'}[event['operation']],
                    version=int(fact['version']),
                    values=tuple(sorted(((names.get(pid, str(pid)), value) for pid, value in by_id.items()), key=lambda item: item[0])),
                    actor=tuple((e['key'], _cell(e['value'])) for e in origin.get('asserted', {}).get('entries', []) if e['key'] != GRAPH_ORIGIN_KEY),
                    database_role=origin.get('databaseRole', ''), at=fact['at']))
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
