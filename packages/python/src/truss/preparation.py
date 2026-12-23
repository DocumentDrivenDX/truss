# SPDX-License-Identifier: MIT OR Apache-2.0
"""Public original UMF preparation. No catalog acceptance or database effects.

UMF's Rust package (`umf-core`) reads and validates each document in process.
Returned bytes are the existing Truss AcceptanceInput wire, ready for subsequent
catalog admission; caller-selected installation/policy profiles are not verified.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import base64
import json
import weakref
from ._core10_catalog_release import MANIFEST_SHA256 as CORE10_MANIFEST_SHA256
from ._acceptance_json import decode_acceptance_json

MAX_INPUT=16777216
MAX_DOCUMENT=4194304
MAX_OUTPUT=67108864

@dataclass(frozen=True,slots=True)
class CatalogDocument:
    document_id: str
    document_revision: str
    content: bytes
    artifact_identity: str | None = None

@dataclass(frozen=True,slots=True)
class DocumentInterpretation:
    document: CatalogDocument
    observation_bytes: bytes

    def observation(self) -> dict[str, object]:
        """Fresh source and the exact current UMF validation result."""
        evidence=json.loads(self.observation_bytes)
        if evidence.get('interfaceVersion') in ('truss-registration-preparation/2.0','truss-registration-preparation/2.1'):
            entry=next(d for d in evidence['documents'] if d['documentId']==self.document.document_id)
            if entry['contentSha256']!=sha256(self.document.content).hexdigest():raise ValueError('Original source digest required')
            result={'originalText':self.document.content.decode('utf8'),'source':self.source(),
                'sourceValidation':entry['validation']}
            if evidence['interfaceVersion']=='truss-registration-preparation/2.1':
                result['inspection']=entry['inspection']
            if 'dddProfile' in entry:result.update(dddProfile=entry['dddProfile'],dddValidation=entry['dddValidation'])
            return result
        return evidence

    def source(self) -> dict[str,object]:
        """Fresh original schema; no retained duplicate source representation."""
        return json.loads(self.document.content)

@dataclass(frozen=True,slots=True)
class PreparationProvenance:
    owner_revision: str
    owner_bundle_sha256: str
    acceptance_schema_sha256: str
    release_manifest_sha256: str
    runtime_version: str
    scope: str = 'original_umf_preparation_only'
    installation_profiles_verified: bool = False

@dataclass(frozen=True,slots=True,weakref_slot=True)
class PreparedAcceptance:
    input_bytes: bytes
    documents: tuple[DocumentInterpretation,...]
    provenance: PreparationProvenance
    report_evidence_bytes: bytes

    @property
    def declarations_bytes(self) -> bytes:
        """Compatibility projection, derived on demand from the one original source."""
        summary=json.loads(self.report_evidence_bytes)
        if summary.get('interfaceVersion')=='truss-registration-preparation/2.1':
            from ._temporal_preparation import temporal_declarations, support_profile
            if self.input()['supportProfile']!=support_profile():raise ValueError('Exact temporal support profile required')
            entries=summary['documents']
            if len(entries)!=len(self.documents):raise ValueError('Complete original temporal documents required')
            return _json([temporal_declarations(d.document,entry['inspection'])
                for d,entry in zip(self.documents,entries,strict=True)])
        return _json([_catalog_declarations(d.document.document_id,d.source()) for d in self.documents])

    @property
    def archive_documents_bytes(self) -> bytes:
        summary=json.loads(self.report_evidence_bytes)
        validations={d['documentId']:d for d in summary['documents']}
        def stored_validation(document_id):
            entry=validations[document_id]
            result={'storageFormat':'truss-catalog-source/2','sourceValidation':entry['validation'],'transition':None}
            if summary.get('interfaceVersion')=='truss-registration-preparation/2.1':
                result.update(storageFormat='truss-catalog-source/2.1',inspection=entry['inspection'])
            if 'dddProfile' in entry:result.update(dddProfile=entry['dddProfile'],dddValidation=entry['dddValidation'])
            return result
        return _json([{'documentId':d.document.document_id,'revision':d.document.document_revision,
            'umfVersion':d.source()['umf'],'originalText':d.document.content.decode('utf8'),
            'validation':stored_validation(d.document.document_id)}
            for d in self.documents])

    def input(self) -> dict[str, object]:
        """Fresh AcceptanceInput dictionary; exact source remains in artifacts."""
        return json.loads(self.input_bytes)

# Producer provenance only: these private records grant no database authority.
_original_preparations = {}
def _snapshot(prepared):
    if (type(prepared) is not PreparedAcceptance
            or any(type(getattr(prepared,name)) is not bytes for name in
                   ('input_bytes','report_evidence_bytes'))
            or type(prepared.documents) is not tuple
            or type(prepared.provenance) is not PreparationProvenance):
        raise ValueError('Exact original preparation carrier required')
    for item in prepared.documents:
        if (type(item) is not DocumentInterpretation or type(item.document) is not CatalogDocument
                or type(item.observation_bytes) is not bytes
                or type(item.document.content) is not bytes
                or type(item.document.document_id) is not str
                or type(item.document.document_revision) is not str
                or (item.document.artifact_identity is not None and type(item.document.artifact_identity) is not str)):
            raise ValueError('Exact original document carrier required')
    for name in PreparationProvenance.__dataclass_fields__:
        expected=bool if name=='installation_profiles_verified' else str
        if type(getattr(prepared.provenance,name)) is not expected:
            raise ValueError('Exact original provenance carrier required')
    return (prepared.input_bytes, prepared.report_evidence_bytes,
            tuple((d.document.document_id, d.document.document_revision,
                   d.document.content, d.document.artifact_identity, d.observation_bytes)
                  for d in prepared.documents),
            tuple(getattr(prepared.provenance, name)
                  for name in PreparationProvenance.__dataclass_fields__))

def _retain_original(prepared):
    key = id(prepared)
    _original_preparations[key] = (weakref.ref(prepared, lambda ref: _original_preparations.pop(key, None)),
                                   _snapshot(prepared))
    return prepared

def _require_original_preparation(prepared):
    entry = _original_preparations.get(id(prepared))
    if (type(prepared) is not PreparedAcceptance or entry is None
            or entry[0]() is not prepared or entry[1] != _snapshot(prepared)):
        raise ValueError('Original unchanged UMF preparation required')

class PreparationRejected(ValueError):
    def __init__(self,reason: str,*,diagnostics: tuple[bytes, ...]=(),
                 produced_bytes: int | None=None,limit_bytes: int | None=None) -> None:
        super().__init__('Truss preparation refused: '+reason)
        self.reason=reason
        self.diagnostics=diagnostics
        self.produced_bytes=produced_bytes
        self.limit_bytes=limit_bytes

def _reject(reason):raise PreparationRejected(reason)
def _text(value):
    if type(value) is not str or not 1<=len(value)<=4096 or '\0' in value:_reject('invalid_input')
    try:value.encode('utf8')
    except UnicodeError:_reject('invalid_input')

def _json(value):return json.dumps(value,ensure_ascii=True,separators=(',',':')).encode('utf8')

def _check_acceptance_input(wire):
    """Shape-check the AcceptanceInput wire against the pinned schema; return the schema digest."""
    raw=(Path(__file__).parent/'_umf_core10'/'acceptance-input-v0.1.schema.json').read_bytes()
    try:
        manifest_bytes=(Path(__file__).parent/'_umf_core10'/'manifest.json').read_bytes()
        if sha256(manifest_bytes).hexdigest()!=CORE10_MANIFEST_SHA256:_reject('producer_unavailable')
        digest=sha256(raw).hexdigest()
        if json.loads(manifest_bytes)['files']['acceptance-input-v0.1.schema.json']!=digest:_reject('producer_unavailable')
    except (OSError,KeyError,ValueError) as error:
        if isinstance(error,PreparationRejected):raise
        _reject('producer_unavailable')
    from jsonschema import Draft202012Validator
    if not Draft202012Validator(json.loads(raw)).is_valid(wire):_reject('invalid_input')
    total=0
    for document in wire['documents']:
        artifact=document['artifact'];content=base64.b64decode(artifact['bytesBase64'],validate=True)
        if base64.b64encode(content).decode('ascii')!=artifact['bytesBase64'] or sha256(content).hexdigest()!=artifact['sha256']:
            _reject('invalid_input')
        total+=len(content)
        if len(content)>MAX_DOCUMENT or total>MAX_INPUT:_reject('resource')
    return digest

def prepare_acceptance(documents: tuple[CatalogDocument, ...],configuration:bytes | None=None,*,bun_executable: str='bun') -> PreparedAcceptance:
    if configuration is None:
        from .catalog_preparation import prepare_catalog
        return prepare_catalog(documents,bun_executable=bun_executable)
    return _prepare_acceptance(documents,configuration,bun_executable=bun_executable)

def prepare_core10_acceptance(documents: tuple[CatalogDocument, ...],configuration:bytes | None=None,*,bun_executable: str='bun') -> PreparedAcceptance:
    """Current UMF 0.10.0 preparation entrypoint."""
    return prepare_acceptance(documents,configuration,bun_executable=bun_executable)

def _prepare_acceptance(documents: tuple[CatalogDocument, ...],configuration:bytes,*,bun_executable: str='bun') -> PreparedAcceptance:
    """Prepare original native JSON UMF documents under explicit acceptance choices.

    configuration is the numeric-free AcceptanceInput JSON object without its
    interfaceVersion/documents fields. It must include layoutProfile,
    acceptanceProfile, validatorProfile, supportProfile, binding, policy and
    transforms. These explicit choices are preserved, not endorsed as installed.
    No database is opened, and no accepted identity or report is produced.
    """
    if (type(documents) is not tuple or not 1<=len(documents)<=512
            or type(configuration) is not bytes or not 1<=len(configuration)<=MAX_INPUT
            or type(bun_executable) is not str or not bun_executable or len(bun_executable)>4096):
        _reject('invalid_input')
    carriers=[];seen=set();total=0
    for document in documents:
        if type(document) is not CatalogDocument:_reject('invalid_input')
        _text(document.document_id);_text(document.document_revision)
        identity=document.document_id if document.artifact_identity is None else document.artifact_identity
        _text(identity)
        if document.document_id in seen:_reject('invalid_input')
        seen.add(document.document_id)
        if type(document.content) is not bytes or not 1<=len(document.content)<=MAX_DOCUMENT:_reject('resource')
        total+=len(document.content)
        if total>MAX_INPUT:_reject('resource')
        try:
            source=json.loads(document.content.decode('utf8'))
            version=source.get('umf') if type(source) is dict else None
        except (ValueError,UnicodeError,RecursionError):_reject('invalid_document')
        if version is None:_reject('invalid_document')
        if version!='0.10.0':_reject('unsupported_profile')
        carriers.append({'documentId':document.document_id,'documentRevision':document.document_revision,
                         'artifact':{'identity':identity,'bytesBase64':base64.b64encode(document.content).decode('ascii'),
                                     'sha256':sha256(document.content).hexdigest()}})
    request=_json({'configurationHex':configuration.hex(),'documents':carriers})
    if len(request)>MAX_INPUT:_reject('resource')
    from ._umf_validation import (UmfValidatorUnavailable, UmfDocumentUnreadable, validator_profile,
                                  read_document, validate_document, declares_ddd, validate_ddd_document)
    try:validator_profile()
    except UmfValidatorUnavailable:_reject('runtime_unavailable')
    try:configuration_value=decode_acceptance_json(configuration)
    except ValueError:_reject('invalid_input')
    if (type(configuration_value) is not dict or 'documents' in configuration_value
            or 'interfaceVersion' in configuration_value):_reject('invalid_input')
    from ._installation_spec import installation_spec
    pinned=installation_spec()['settings']['validatorProfile']
    profile=configuration_value.get('validatorProfile')
    if type(profile) is not dict or profile!=pinned:_reject('invalid_input')
    profile={'identity':profile['identity'],'version':profile['version'],'sha256':profile['sha256']}
    ddd_profile={**profile,'identity':'umf-ddd-document-validation'}
    wire={'interfaceVersion':'truss-acceptance-input/0.1.0',**configuration_value,
          'documents':[{**carrier,'umfProfile':profile,'ingress':{'kind':'native'}} for carrier in carriers]}
    schema_sha256=_check_acceptance_input(wire)
    observed=[]
    for document in documents:
        def refuse(diagnostic):
            raise PreparationRejected('invalid_document',diagnostics=(_json({'documentId':document.document_id,
                'documentRevision':document.document_revision,**diagnostic}),))
        try:text=document.content.decode('utf8')
        except UnicodeError:_reject('invalid_input')
        try:
            source=read_document(text)
            if type(source) is not dict or source.get('umf')!='0.10.0':_reject('unsupported_profile')
            validation={'validation':validate_document(source)}
            if declares_ddd(source):validation.update(dddProfile=ddd_profile,dddValidation=validate_ddd_document(source))
        except UmfDocumentUnreadable as error:
            message=str(error) or 'Original document refused'
            refuse({'originalError':{'message':message[:8192],'truncated':len(message)>8192,
                **({'code':error.code[:256]} if type(error.code) is str else {})}})
        except UmfValidatorUnavailable:_reject('runtime_unavailable')
        if not validation['validation']['valid'] or not validation.get('dddValidation',{'valid':True})['valid']:
            refuse(validation)
        if source.get('id')!=document.document_id:_reject('invalid_input')
        observed.append(validation)
    try:
        original=_json({**wire,'interfaceVersion':'truss-acceptance-input/0.2.0',
            'documents':[{**item,'artifact':{k:v for k,v in item['artifact'].items() if k!='bytesBase64'}}
                         for item in wire['documents']]})
        report_evidence={'interfaceVersion':'truss-registration-preparation/2.0','documents':[
            {'documentId':document.document_id,'contentSha256':sha256(document.content).hexdigest(),**validation}
            for document,validation in zip(documents,observed,strict=True)]}
        # Truss's executable catalog needs names; UMF itself deliberately does
        # not. Check only after original owner validation/correspondence, before
        # issuing a preparation that can reach native catalog acceptance.
        name_diagnostics=[]
        for document in documents:
            source=json.loads(document.content)
            for module_index,module in enumerate(source['modules']):
                for element_index,element in enumerate(module['elements']):
                    if element.get('kind') not in ('record','field'):
                        continue
                    if type(element.get('name')) is str and element['name']:
                        continue
                    name_diagnostics.append(_json({
                        'code':'TRUSS-NAME-MISSING','severity':'error',
                        'documentId':document.document_id,
                        'documentRevision':document.document_revision,
                        'moduleId':module['id'],'elementId':element['id'],
                        'kind':element['kind'],
                        'path':f'/modules/{module_index}/elements/{element_index}/name',
                        'message':f"Truss catalog registration requires a nonempty name for {element['kind']} {module['id']!r}/{element['id']!r}",
                    }))
        if name_diagnostics:
            raise PreparationRejected('invalid_document',diagnostics=tuple(name_diagnostics))
        summary_bytes=_json(report_evidence)
        evidence=tuple(DocumentInterpretation(document,summary_bytes) for document in documents)
        return _retain_original(PreparedAcceptance(original,evidence,
            PreparationProvenance(validator_profile()['version'],validator_profile()['sha256'],schema_sha256,CORE10_MANIFEST_SHA256,validator_profile()['version']),summary_bytes))
    except (KeyError,ValueError,TypeError) as error:
        if isinstance(error,PreparationRejected):raise
        _reject('producer_unavailable')


def _catalog_declarations(document_id,source):
    """Truss storage references only; original UMF validation owns schema meaning."""
    index={(m['id'],e['id']):e for m in source['modules'] for e in m['elements']}
    records=[];relationships=[]
    for module in source['modules']:
        for element in module['elements']:
            if element['kind']!='record':continue
            fields=[]
            for ref in element.get('members',[]):
                field=index[(ref['module'],ref['element'])]
                if field['kind']!='field':raise ValueError('Original Field member required')
                fields.append({'fieldModule':ref['module'],'fieldId':ref['element'],'reference':ref,'declaration':field})
            records.append({'documentId':document_id,'moduleId':module['id'],'elementId':element['id'],
                'declaration':element,'membership':'declared' if 'members' in element else 'missing',
                'fields':fields,'keys':element.get('keys',[])})
        relationships.extend({'documentId':document_id,'moduleId':module['id'],'declaration':rel} for rel in module.get('relationships',[]))
    return {'records':records,'relationships':relationships,'scope':'original_declaration_correspondence_only'}
