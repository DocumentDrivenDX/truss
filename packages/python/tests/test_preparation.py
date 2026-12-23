# SPDX-License-Identifier: MIT OR Apache-2.0
"""Public preparation with original owner assets; no native acceptance claims."""
import base64
import hashlib
import json
from pathlib import Path
import unittest
import sys
import subprocess
from truss.catalog_preparation import _configuration
from unittest.mock import patch
from truss import CatalogDocument, PreparationRejected, prepare_acceptance

ROOT=Path(__file__).resolve().parents[3]
CONFIG=_configuration()

def document(identity):
    value={'umf':'0.10.0','id':identity,'vocabularies':{},'extensions':{},'modules':[{'id':'m','namespace':'m','elements':[
        {'id':'Item','name':'Item','kind':'record','members':[{'module':'m','element':'label'}],'extensions':{}},
        {'id':'label','name':'label','kind':'field','scalarType':'string','nullability':'required','cardinality':'one','extensions':{}}]}]}
    return CatalogDocument(identity,'r1',(' \n'+json.dumps(value)+'\n').encode())

def prepare(documents,configuration=None):
    return prepare_acceptance(documents,json.dumps(CONFIG if configuration is None else configuration).encode(),bun_executable=__import__('bun_path').BUN)

class PreparationTests(unittest.TestCase):
    def test_registration_names_report_every_element_across_documents(self):
        from truss import prepare_catalog
        originals=[]
        for identity in ('first','second'):
            original=document(identity);source=json.loads(original.content)
            for element in source['modules'][0]['elements']:del element['name']
            originals.append(CatalogDocument(identity,'r1',json.dumps(source).encode()))
        # Both public entrypoints must refuse before issuing an acceptance input.
        for method in (prepare,prepare_catalog):
            with self.subTest(method=method.__name__):
                from truss._umf_validation import validate_document
                validations=[]
                def validate(source):
                    result=validate_document(source)
                    validations.append(result)
                    return result
                with patch('truss._umf_validation.validate_document',side_effect=validate):
                    with self.assertRaises(PreparationRejected) as caught:method(tuple(originals))
                self.assertEqual(len(validations),2)
                self.assertTrue(all(v['valid'] for v in validations))
                self.assertEqual(caught.exception.reason,'invalid_document')
                entries=[json.loads(raw) for raw in caught.exception.diagnostics]
                self.assertEqual([(d['documentId'],d['documentRevision'],d['moduleId'],d['elementId'],d['kind'],d['path']) for d in entries],
                    [(identity,'r1','m',element,kind,f'/modules/0/elements/{index}/name')
                     for identity in ('first','second') for index,(element,kind) in enumerate((('Item','record'),('label','field')))])
                self.assertTrue(all(d['code']=='TRUSS-NAME-MISSING' and d['severity']=='error' for d in entries))
                self.assertTrue(all(d['elementId'] in d['message'] for d in entries))

    def test_empty_registration_name_and_unreferenced_field_are_rejected(self):
        original=document('first');source=json.loads(original.content)
        source['modules'][0]['elements'][0]['name']=''
        source['modules'].append({'id':'other/~','namespace':'other','elements':[
            {'id':'unused/~','kind':'field','scalarType':'string','nullability':'required','cardinality':'one','extensions':{}}]})
        with self.assertRaises(PreparationRejected) as caught:
            prepare((CatalogDocument('first','r1',json.dumps(source).encode()),))
        entries=[json.loads(raw) for raw in caught.exception.diagnostics]
        self.assertEqual([(d['moduleId'],d['elementId'],d['path']) for d in entries],
            [('m','Item','/modules/0/elements/0/name'),('other/~','unused/~','/modules/1/elements/0/name')])

    def test_public_original_documents_and_qualified_declarations(self):
        documents=(document('first'),document('second'))
        result=prepare(documents)
        self.assertFalse(result.provenance.installation_profiles_verified)
        self.assertEqual(result.provenance.scope,'original_umf_preparation_only')
        self.assertEqual([d['records'][0]['documentId'] for d in json.loads(result.declarations_bytes)],['first','second'])
        for original,carrier,observed in zip(documents,result.input()['documents'],result.documents):
            self.assertNotIn('bytesBase64',carrier['artifact'])
            self.assertEqual(observed.document.content,original.content)
            self.assertEqual(carrier['artifact']['sha256'],hashlib.sha256(original.content).hexdigest())
            self.assertEqual(observed.document,original)
            observation=observed.observation()
            self.assertEqual(observation['source']['umf'],'0.10.0')
            self.assertTrue(observation['sourceValidation']['valid'])
        copy=result.input();copy['documents'].clear()
        self.assertEqual(len(result.input()['documents']),2)
        self.assertNotIn('acceptedIds',result.input())
        from jsonschema import Draft202012Validator
        schema=json.loads((ROOT/'docs/helix/02-design/contracts/acceptance-input-v0.2.schema.json').read_bytes())
        Draft202012Validator(schema).validate(result.input())

    def test_all_entrypoints_share_the_same_summary(self):
        from truss import prepare_catalog
        from truss.preparation import prepare_core10_acceptance
        from truss.catalog_preparation import _configuration
        from truss._catalog_report_semantics import canonical_numeric_free
        for version in ('0.10.0',):
            source=json.loads(document('same').content);source['umf']=version
            original=CatalogDocument('same','r1',json.dumps(source).encode())
            configuration=canonical_numeric_free(_configuration())
            methods=(prepare_acceptance,prepare_core10_acceptance)
            for method in methods:
                with self.subTest(version=version),patch.object(subprocess,'Popen',side_effect=AssertionError('No external process')):
                    legacy=method((original,),configuration,bun_executable='/missing/bun')
                    catalog=prepare_catalog((original,),source_version=version,bun_executable='/missing/bun')
                    self.assertEqual(legacy.input_bytes,catalog.input_bytes)
                    self.assertEqual(legacy.declarations_bytes,catalog.declarations_bytes)
                    self.assertEqual(legacy.report_evidence_bytes,catalog.report_evidence_bytes)
                    summary=json.loads(legacy.report_evidence_bytes)
                    self.assertEqual(set(summary),{'interfaceVersion','documents'})
                    self.assertEqual(summary['interfaceVersion'],'truss-registration-preparation/2.0')
                    self.assertEqual(summary['documents'][0]['contentSha256'],hashlib.sha256(original.content).hexdigest())
                    self.assertLess(len(legacy.report_evidence_bytes),4096)

    def test_summary_executes_from_copied_package_outside_checkout(self):
        import os,shutil,tempfile
        with tempfile.TemporaryDirectory(prefix='truss-summary-package-') as directory:
            shutil.copytree(ROOT/'packages/python/src/truss',Path(directory)/'truss',ignore=shutil.ignore_patterns('__pycache__'))
            request={'documents':[{'identity':'outside','content':base64.b64encode(document('outside').content).decode()}],'configuration':CONFIG}
            code="""import sys,json,base64
from truss import CatalogDocument,prepare_acceptance
request=json.load(sys.stdin)
prepared=prepare_acceptance(tuple(CatalogDocument(d['identity'],'r1',base64.b64decode(d['content'])) for d in request['documents']),json.dumps(request['configuration']).encode(),bun_executable='/missing/bun')
print(json.loads(prepared.report_evidence_bytes)['interfaceVersion'])
"""
            environment=dict(os.environ,PYTHONPATH=directory)
            result=subprocess.run([sys.executable,'-c',code],input=json.dumps(request).encode(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,cwd=directory,env=environment,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr.decode())
            self.assertEqual(result.stdout.strip(),b'truss-registration-preparation/2.0')

    def test_unknown_extension_original_is_preserved(self):
        source=document('future')
        value=json.loads(source.content)
        value['vocabularies']={'future.vendor':{'version':'99.0.0'}}
        value['extensions']={'future.vendor':{'opaque':['keep',{'text':'雪'}]}}
        raw=json.dumps(value,ensure_ascii=False).encode()
        result=prepare((CatalogDocument('future','r1',raw),))
        self.assertNotIn('bytesBase64',result.input()['documents'][0]['artifact'])
        self.assertEqual(result.documents[0].document.content,raw)
        archived=json.loads(result.archive_documents_bytes)[0]
        self.assertEqual(archived['originalText'],raw.decode())
        self.assertEqual(result.documents[0].observation()['source']['extensions'],value['extensions'])

    def test_inspector_unavailability_does_not_prevent_preparation(self):
        value=json.loads(document('ext').content)
        value['vocabularies']={f'vendor{i}':{'version':'99.0.0'} for i in range(70)}
        value['extensions']={f'vendor{i}':{'opaque':True} for i in range(70)}
        value['future_padding']='x'*60000
        raw=json.dumps(value).encode()
        prepared=prepare((CatalogDocument('ext','r1',raw),))
        self.assertEqual(prepared.documents[0].document.content,raw)
        self.assertEqual(set(json.loads(prepared.report_evidence_bytes)),{'interfaceVersion','documents'})

    def test_inspector_expansion_cannot_refuse_valid_source(self):
        value=json.loads(document('ext').content)
        value['vocabularies']={f'vendor{i}':{'version':'99.0.0'} for i in range(40)}
        value['extensions']={f'vendor{i}':{'opaque':True} for i in range(40)}
        value['future_padding']='x'*60000
        value.update({f'future_extra_{i}':True for i in range(20)})
        raw=json.dumps(value).encode()
        prepared=prepare((CatalogDocument('ext','r1',raw),))
        self.assertEqual(prepared.documents[0].document.content,raw)
        self.assertEqual(set(json.loads(prepared.report_evidence_bytes)),{'interfaceVersion','documents'})

    def test_duplicate_json_key_cannot_be_silently_overwritten(self):
        with self.assertRaises(PreparationRejected):
            prepare_acceptance((document('first'),),b'{"binding":{"state":"absent"},"binding":{"state":"absent"}}',bun_executable=__import__('bun_path').BUN)

    def test_unsafe_numeric_source_is_not_rounded(self):
        source=document('number')
        raw=source.content.replace(b'"extensions": {}',b'"extensions": {"future": {"n": 9007199254740993}}',1)
        with self.assertRaises(PreparationRejected):
            prepare((CatalogDocument('number','r1',raw),))

    def test_unsupported_version_refuses(self):
        source=document('future');value=json.loads(source.content);value['umf']='99.0.0'
        with self.assertRaises(PreparationRejected) as raised:
            prepare((CatalogDocument('future','r1',json.dumps(value).encode()),))
        self.assertEqual(raised.exception.reason,'unsupported_profile')

    def test_duplicate_document_identity_refuses(self):
        with self.assertRaises(PreparationRejected) as raised:prepare((document('same'),document('same')))
        self.assertEqual(raised.exception.reason,'invalid_input')

    def test_invalid_document_refuses(self):
        with self.assertRaises(PreparationRejected) as raised:prepare((CatalogDocument('bad','r1',b'{"umf":"0.10.0","id":"bad"}'),))
        self.assertEqual(raised.exception.reason,'invalid_document')
        self.assertTrue(raised.exception.diagnostics)
        self.assertFalse(json.loads(raised.exception.diagnostics[0])['validation']['valid'])

    def test_invalid_utf8_refuses(self):
        with self.assertRaises(PreparationRejected):prepare((CatalogDocument('bad','r1',b'\xff'),))

    def test_source_identity_mismatch_refuses(self):
        source=document('original')
        with self.assertRaises(PreparationRejected):prepare((CatalogDocument('other','r1',source.content),))

    def test_missing_configuration_refuses(self):
        with self.assertRaises(PreparationRejected):prepare((document('first'),),{})

    def test_external_runtime_is_unnecessary(self):
        result=prepare_acceptance((document('first'),),json.dumps(CONFIG).encode(),bun_executable='/missing/truss-bun')
        self.assertEqual(result.documents[0].document.content,document('first').content)

    def test_altered_asset_refuses(self):
        original=Path.read_bytes
        def read(path):
            value=original(path)
            return value+b' ' if str(path).endswith('/_umf_core10/acceptance-input-v0.1.schema.json') else value
        with patch.object(Path,'read_bytes',read):
            with self.assertRaises(PreparationRejected) as raised:prepare((document('first'),))
        self.assertEqual(raised.exception.reason,'producer_unavailable')

    def test_umf_core_is_the_validator(self):
        from truss._umf_validation import validator_profile
        prepared=prepare((document('first'),))
        profile=validator_profile()
        self.assertEqual(profile['version'],'umf-core==0.10.24')
        self.assertEqual(prepared.provenance.runtime_version,'umf-core==0.10.24')
        self.assertEqual(prepared.provenance.owner_bundle_sha256,profile['sha256'])
        self.assertEqual([d['umfProfile'] for d in prepared.input()['documents']],[prepared.input()['validatorProfile']])

    def test_forged_validator_profile_refuses_before_the_wire_is_built(self):
        from truss._installation_spec import installation_spec
        pinned=installation_spec()['settings']['validatorProfile']
        self.assertEqual(CONFIG['validatorProfile'],pinned)
        forged=[{**pinned,'version':'0'*40},{**pinned,'sha256':'f'*64},{**pinned,'extra':'x'},
                {'identity':pinned['identity']},{**pinned,'identity':'umf-ddd-document-validation'},
                {**pinned,'version':'umf-core==0.10.24'},None,'umf-core-document-validation']
        for profile in forged:
            with self.subTest(profile=profile),patch('truss.preparation._check_acceptance_input') as wire:
                with self.assertRaises(PreparationRejected) as raised:
                    prepare((document('first'),),{**CONFIG,'validatorProfile':profile})
                self.assertEqual(raised.exception.reason,'invalid_input')
                wire.assert_not_called()
        prepared=prepare((document('first'),))
        self.assertEqual(prepared.input()['documents'][0]['umfProfile'],pinned)

    def test_missing_or_other_umf_core_refuses_as_runtime_unavailable(self):
        from importlib.metadata import PackageNotFoundError
        for observed in (PackageNotFoundError('umf-core'),'0.10.23'):
            def version(name,observed=observed):
                if name!='umf-core':raise AssertionError(name)
                if isinstance(observed,Exception):raise observed
                return observed
            from truss._umf_validation import validator_profile
            validator_profile.cache_clear()
            try:
                with self.subTest(observed=observed),patch('importlib.metadata.version',version):
                    with self.assertRaises(PreparationRejected) as raised:prepare((document('first'),))
                    self.assertEqual(raised.exception.reason,'runtime_unavailable')
            finally:validator_profile.cache_clear()

if __name__=='__main__':unittest.main()
