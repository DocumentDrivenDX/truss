"""Truss UMFK1 codec over UMF 0.10 source validated by umf-core; no uniqueness authority."""
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
import base64
from .contracts import TextValue, BooleanValue
from ._umfk1 import encode_key_tuple_bytes, KeyTupleRefused
from ._owner_evidence_json import decode_owner_evidence_json


@dataclass(frozen=True,slots=True)
class KeyTupleRequest:
    module_id: str
    record_id: str
    key_id: str
    values: tuple[str | TextValue | BooleanValue,...]


@dataclass(frozen=True,slots=True)
class OriginalKeyTuple:
    request: KeyTupleRequest
    document_sha256: str
    original_receipt_bytes: bytes
    tuple_bytes: bytes


def _same_json_meaning(left,right):
    # The owner's JSON parser may normalize 1.0 to 1, but boolean is never a
    # number. Original source bytes remain independently retained and hashed.
    if type(left) in (int,Decimal) and type(right) in (int,Decimal):return left==right
    if type(left) is not type(right):return False
    if type(left) is dict:return left.keys()==right.keys() and all(_same_json_meaning(left[key],right[key]) for key in left)
    if type(left) is list:return len(left)==len(right) and all(_same_json_meaning(a,b) for a,b in zip(left,right))
    return left==right


def key_value_from_cell(cell):
    """Carry native exact cells to UMF without interpreting numeric tokens."""
    if type(cell) is not dict:raise ValueError('Exact key cell required')
    if set(cell)=={'kind','value'} and cell['kind']=='boolean' and type(cell['value']) is bool:
        return BooleanValue(value=cell['value'])
    if set(cell)=={'kind','text'} and cell['kind'] in ('string','integer','decimal','binary') and type(cell['text']) is str:
        return TextValue(kind=cell['kind'],text=cell['text'])
    raise ValueError('Admitted exact key family required')


def _owner_key_value(value):
    if type(value) is str:return {'string':value}
    if type(value) is BooleanValue and type(value.value) is bool:return {'boolean':value.value}
    if type(value) is TextValue and type(value.text) is str:
        if value.kind=='string':return {'string':value.text}
        if value.kind=='integer':return {'integerToken':value.text}
        if value.kind=='decimal':return {'decimalToken':value.text}
        if value.kind=='binary':return {'binaryHex':base64.b64decode(value.text,validate=True).hex()}
    raise ValueError('Exact UMF key carrier required')


def encode_string_key_tuples(original_document: bytes,requests: tuple[KeyTupleRequest,...],*,bun_executable: str='bun',deadline=None) -> tuple[OriginalKeyTuple,...]:
    if type(requests) is not tuple or any(type(r) is not KeyTupleRequest or type(r.values) is not tuple or any(type(v) is not str for v in r.values) for r in requests):
        raise ValueError('Immutable string key requests required')
    return encode_key_tuples(original_document,requests,bun_executable=bun_executable,deadline=deadline)


def encode_key_tuples(original_document: bytes,requests: tuple[KeyTupleRequest,...],*,bun_executable: str='bun',deadline=None) -> tuple[OriginalKeyTuple,...]:
    if type(original_document) is not bytes or not 0<len(original_document)<=1048576:
        raise ValueError('Bounded original accepted document bytes required')
    source=decode_owner_evidence_json(original_document)
    if type(source) is not dict or source.get('umf')!='0.10.0':raise ValueError('Current UMF 0.10 original source required')
    document_sha256=sha256(original_document).hexdigest()
    if type(requests) is not tuple or not 1<=len(requests)<=512:raise ValueError('Bounded ordered key batch required')
    wire=[]
    for request in requests:
        if type(request) is not KeyTupleRequest or type(request.values) is not tuple or not request.values:
            raise ValueError('Immutable string key request required')
        for value in (request.module_id,request.record_id,request.key_id):
            if type(value) is not str:raise ValueError('Exact string key identities and values required')
            value.encode('utf-8')
        if not all((request.module_id,request.record_id,request.key_id)) or any('\0' in value for value in (request.module_id,request.record_id,request.key_id)):
            raise ValueError('Qualified Record/Key identity required')
        wire.append({'identity':{'module':request.module_id,'element':request.record_id,'key':request.key_id},
            'values':[_owner_key_value(value) for value in request.values]})
    if sum(len(json.dumps(item,ensure_ascii=True)) for item in wire)+len(original_document)>1048576:
        raise ValueError('Aggregate key input budget exceeded')
    if deadline is not None:deadline.check()
    receipts=_encode_receipts(original_document,wire)
    if deadline is not None:deadline.check()
    outputs=[]
    for request,(raw,key) in zip(requests,receipts,strict=True):
        outputs.append(OriginalKeyTuple(request,document_sha256,raw,key))
    return tuple(outputs)


@dataclass(frozen=True,slots=True)
class OriginalLiteralKeyTuple:
    original_document: bytes
    identity: tuple[str,str,str]
    literal_texts: tuple[str,...]
    original_receipt_bytes: bytes
    tuple_bytes: bytes


def encode_literal_key_tuple(original_document:bytes,identity:tuple[str,str,str],literal_texts:tuple[str,...],*,bun_executable:str='bun')->OriginalLiteralKeyTuple:
    """Actual UMF 0.10 validates source; Truss realizes the native UMFK1 subset."""
    if type(original_document) is not bytes or not 1<=len(original_document)<=1048576:
        raise ValueError('Bounded original source required')
    source_text=original_document.decode('utf8',errors='strict')
    source=decode_owner_evidence_json(original_document)
    if type(source) is not dict or source.get('umf')!='0.10.0':raise ValueError('Current UMF 0.10 source required')
    if (type(identity) is not tuple or len(identity)!=3 or any(type(v) is not str or not 1<=len(v.encode('utf8'))<=4096 or '\0' in v for v in identity)
            or type(literal_texts) is not tuple or not 1<=len(literal_texts)<=32
            or any(type(v) is not str or not 1<=len(v.encode('utf8'))<=65536 for v in literal_texts)
            or sum(len(v.encode('utf8')) for v in literal_texts)>1048576):
        raise ValueError('Exact ordered original literal texts required')
    selected={'module':identity[0],'element':identity[1],'key':identity[2]}
    if len(original_document)+sum(len(v.encode('utf8')) for v in literal_texts)>1048576:
        raise ValueError('Aggregate original key input budget exceeded')
    from ._umf_validation import read_document
    values=[read_document(text) for text in literal_texts]
    raw,key=_encode_receipts(original_document,[{'identity':selected,'values':values}])[0]
    # This is a Truss codec carrier, not a version-specific UMF owner receipt.
    return OriginalLiteralKeyTuple(original_document,identity,literal_texts,raw,key)


def _encode_receipts(original_document,requests):
    """Validate the source once with umf-core, then encode each request as a source-bound receipt."""
    from ._umf_validation import read_document, validate_document
    text=original_document.decode('utf-8')
    source=read_document(text)
    if type(source) is not dict or source.get('umf')!='0.10.0':raise ValueError('Current UMF 0.10 source required')
    validation=validate_document(source)
    if not validation['valid']:raise ValueError('Valid UMF source required for key encoding')
    source_sha256=sha256(original_document).hexdigest()
    results=[]
    for request in requests:
        try:
            key_path,key=encode_key_tuple_bytes(source,request['identity'],request['values'],validation['diagnostics'])
        except KeyTupleRefused as error:
            raise ValueError('UMF key tuple refused: '+error.code) from error
        carrier={'operation':'truss-encode-key-tuple','version':'1.0.0','profile':'umf-key-tuple-v1',
                 'sourceSha256':source_sha256,'identity':request['identity'],'values':request['values'],
                 'keyPath':key_path,'bytesHex':key.hex()}
        raw=json.dumps(carrier,ensure_ascii=False,separators=(',',':')).encode('utf-8')
        if len(raw)>8388608:raise ValueError('Bounded key receipt required')
        results.append((raw,key))
    return results
