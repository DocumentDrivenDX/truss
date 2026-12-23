# SPDX-License-Identifier: MIT OR Apache-2.0
"""Static original query-source correspondence, never consumer admission."""
from dataclasses import dataclass
from hashlib import sha256
import json
from ._owner_evidence_json import decode_owner_evidence_json, same_owner_evidence
from ._umf_key_tuples import _same_json_meaning


@dataclass(frozen=True, slots=True)
class CurrentQueryOriginals:
    opaque_sources_bytes: bytes
    consumer_bytes: bytes


def _actual_consumer_json():
    raise ValueError('Current-query computation is unavailable: UMF security evaluation has no native (non-JavaScript) implementation')


def _actual_consumer():
    # The selected native module and installed UMF assets are immutable for
    # this process. Return a fresh mapping so callers cannot mutate the cache.
    return decode_owner_evidence_json(_actual_consumer_json())


def _match_consumer(consumer):
    # Compare the whole retained selection with the actual module's exact
    # cohort. Another known wheel still requires explicit source migration.
    if not same_owner_evidence(consumer,_actual_consumer()):
        raise ValueError('Unsupported exact query consumer selection')


def prepare_current_query_originals(opaque_sources_bytes):
    """Select known installed computation bytes; native registration validates sources."""
    if type(opaque_sources_bytes) is not bytes or not 1<=len(opaque_sources_bytes)<=4194304:
        raise ValueError('Bounded immutable original opaque source bytes required')
    consumer=_actual_consumer()
    _match_consumer(consumer)
    return CurrentQueryOriginals(opaque_sources_bytes,json.dumps(consumer,separators=(',',':')).encode())


def require_current_model_correspondence(initialize_bytes,accepted_request_bytes):
    sources=decode_owner_evidence_json(initialize_bytes)['sources']
    request=decode_owner_evidence_json(accepted_request_bytes)
    if type(sources) is not dict or type(request) is not dict or type(request.get('modules')) is not list:
        raise ValueError('Complete original query model sources required')
    modules={}
    for module in request['modules']:
        if type(module) is not dict or type(module.get('pin')) is not dict or type(module.get('documentJson')) is not str:
            raise ValueError('Original accepted model source required')
        pin=module['pin'];name=pin['documentId']
        if type(name) is not str or not name or name in modules:
            raise ValueError('Distinct original accepted model documents required')
        if sha256(module['documentJson'].encode()).hexdigest()!=pin['sha256']:
            raise ValueError('Original accepted model document hash required')
        modules[name]=module
    closure=sources.get('closure')
    if (type(closure) is not dict or set(closure)!={'documents','pins'}
            or type(closure['documents']) is not list or type(closure['pins']) is not list
            or not modules or len(closure['documents'])!=len(modules) or len(closure['pins'])!=len(modules)):
        raise ValueError('Complete original query model closure required')
    expected={name:module['pin']['revision'] for name,module in modules.items()}
    seen=set()
    for pin in closure['pins']:
        if (type(pin) is not dict or set(pin)!={'documentId','revision'}
                or type(pin['documentId']) is not str or pin['documentId'] in seen
                or pin['documentId'] not in expected or pin['revision']!=expected[pin['documentId']]):
            raise ValueError('Exact distinct original closure pins required')
        seen.add(pin['documentId'])
    seen=set()
    for entry in closure['documents']:
        if (type(entry) is not dict or set(entry)!={'document','revision'} or type(entry['document']) is not dict
                or type(entry['document'].get('id')) is not str):
            raise ValueError('Closed original model closure documents required')
        document=entry['document'];name=document['id']
        if (name in seen or name not in modules or entry['revision']!=expected[name]
                or not _same_json_meaning(document,decode_owner_evidence_json(modules[name]['documentJson'].encode()))):
            raise ValueError('Original accepted model/closure document correspondence required')
        seen.add(name)
    return modules


def check_query_originals(originals, initialize_bytes, accepted_request_bytes):
    """Check retained transport and source correspondence; owners check semantics."""
    if type(originals) is not CurrentQueryOriginals:
        raise ValueError('Immutable original query sources required')
    for raw in (originals.opaque_sources_bytes, originals.consumer_bytes):
        if type(raw) is not bytes or not 1 <= len(raw) <= 4*1024*1024:
            raise ValueError('Bounded original query sources required')
    rows=decode_owner_evidence_json(originals.opaque_sources_bytes)
    roles=('policy','ontology','catalog','owner','native-binding','query-designation')
    if type(rows) is not list or len(rows)!=len(roles):
        raise ValueError('Complete original query-source roles required')
    by_role={}
    for row in rows:
        if (type(row) is not dict or set(row)!={'role','identity','mediaType','utf8','sha256'}
                or row['role'] not in roles or row['role'] in by_role
                or row['mediaType']!='application/json' or type(row['utf8']) is not str
                or type(row['identity']) is not dict or set(row['identity'])!={'documentId','revision'}
                or any(type(v) is not str or not v for v in row['identity'].values())
                or sha256(row['utf8'].encode()).hexdigest()!=row['sha256']):
            raise ValueError('Exact original query-source transport required')
        by_role[row['role']]=row
    decoded={role:decode_owner_evidence_json(row['utf8'].encode()) for role,row in by_role.items()}
    initialize=decode_owner_evidence_json(initialize_bytes)['sources']
    require_current_model_correspondence(initialize_bytes,accepted_request_bytes)
    for role in ('policy','ontology','catalog'):
        if not same_owner_evidence(decoded[role],initialize[role]):
            raise ValueError('Original initializer/query source correspondence required')
    for role in ('policy','catalog','owner','query-designation'):
        source=decoded[role]
        if type(source) is not dict or by_role[role]['identity']!={'documentId':source.get('id'),'revision':source.get('revision')}:
            raise ValueError('Original query-source identity required')
    ontology=decoded['ontology']
    if (type(ontology) is not dict
            or by_role['ontology']['identity']!={'documentId':ontology.get('documentId'),'revision':ontology.get('revision')}):
        raise ValueError('Original query ontology identity required')
    profile=decoded['query-designation']
    pins=[m['pin'] for m in decode_owner_evidence_json(accepted_request_bytes)['modules']]
    if (profile.get('version')!='weft.current-query.designation-profile/0.1-candidate'
            or not same_owner_evidence(profile.get('modelPins'),pins)
            or not same_owner_evidence(profile.get('sources'),[
                {k:by_role[role][k] for k in ('role','identity','sha256')}
                for role in ('policy','ontology','catalog','owner')])):
        raise ValueError('Original Weft designation/model/source correspondence required')
    binding=profile.get('binding')
    if (type(binding) is not dict or set(binding)!={'backendId','backendVersion','targetProfile','source','sha256'}
            or binding['source']!=by_role['native-binding']['identity']
            or binding['sha256']!=by_role['native-binding']['sha256']):
        raise ValueError('Original static Weft binding correspondence required')
    consumer=decode_owner_evidence_json(originals.consumer_bytes)
    _match_consumer(consumer)
    # Exact installed computation bytes do not authenticate a native query,
    # admit the policy, or qualify a private executor's result release.
    return originals
