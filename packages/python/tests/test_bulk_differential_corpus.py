# SPDX-License-Identifier: MIT OR Apache-2.0
"""Structural checks on the S1a differential corpus (fixtures/bulk-differential).

The corpus feeds slice S1b, ADR-014 Part A's acceptance gate: UMF's evaluator against the
in-database PL/pgSQL on every case, plus the loader's rows against ApplyBatch. This test keeps
the fixtures honest without reimplementing validation: it checks reference integrity, the
carrier shape against the declared schema, and that every dimension the gate names is covered
(value families, facets, collections, non-string key components, NUL and lone surrogates).
Verdict semantics belong to S1b."""
import json
import unittest
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'bulk-differential'
FAMILIES = {'string', 'integer', 'decimal', 'boolean', 'timestamp', 'date', 'binary'}
# UMF defines key equality only for components whose domain declares it; date/time/
# timestamp carry `equality: false` upstream (US-052 leaves temporal-key equality
# undecided), so the engine refuses them as key components (KEY_EQUALITY, measured by
# the S1b gate). Temporal fields remain declared as values; they cannot join a primary
# key. Boolean declares equality, so it joins the admitted key-component families.
KEY_FAMILIES = {'integer', 'decimal', 'binary', 'boolean'} | {'string'}


def _jsonl(name):
    with open(FIXTURES / name, encoding='utf-8') as fh:
        return [json.loads(line) for line in fh if line.strip()]


class BulkDifferentialCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURES / 'catalog.json', encoding='utf-8') as fh:
            cls.catalog = json.load(fh)
        cls.cases = _jsonl('cases.jsonl')
        cls.records = _jsonl('records.jsonl')
        cls.elements = {}
        for module in cls.catalog['modules']:
            for element in module['elements']:
                key = (module['id'], element['id'])
                assert key not in cls.elements, f'duplicate element {key}'
                cls.elements[key] = element

    def element(self, module, element_id):
        self.assertIn((module, element_id), self.elements, f'unresolved reference {module}/{element_id}')
        return self.elements[(module, element_id)]

    def records_of(self, record_id):
        return self.element('bdiff', record_id)

    def field_family(self, element):
        return element.get('scalarType')

    def check_cell(self, element, cell, depth=0, cross=False, duplicates_ok=False):
        """Carrier shape agrees with the declaration; recursion follows the item chain."""
        self.assertIsInstance(cell, dict)
        self.assertLess(depth, 32)
        if 'itemType' in element:
            self.assertIn(element['cardinality'], ('array', 'map'))
            target = self.element(element['itemType']['module'], element['itemType']['element'])
            if element['cardinality'] == 'array':
                self.assertEqual(set(cell), {'kind', 'items'})
                self.assertEqual(cell['kind'], 'sequence')
                for item in cell['items']:
                    self.check_cell(target, item, depth + 1, cross)
            else:
                self.assertEqual(set(cell), {'kind', 'entries'})
                self.assertEqual(cell['kind'], 'map')
                keys = [entry['key'] for entry in cell['entries']]
                if not duplicates_ok:
                    self.assertEqual(len(keys), len(set(keys)), 'duplicate map entry key')
                for entry in cell['entries']:
                    self.assertEqual(set(entry), {'key', 'value'})
                    self.check_cell(target, entry['value'], depth + 1, cross, duplicates_ok)
            return
        family = self.field_family(element)
        self.assertIn(family, FAMILIES)
        if cell == {'kind': 'null'}:
            self.assertNotEqual(element['nullability'], 'required', 'null cell on a required field')
            return
        if cell['kind'] == 'boolean':
            self.assertEqual(set(cell), {'kind', 'value'})
            self.assertIsInstance(cell['value'], bool)
        else:
            self.assertEqual(set(cell), {'kind', 'text'})
            self.assertIn(cell['kind'], FAMILIES)
            if not cross:
                self.assertEqual(cell['kind'], family, f'{element["id"]}: carrier must match the declared family')

    def singular_fields(self):
        return [e for e in self.elements.values() if e['kind'] == 'field' and 'itemType' not in e]

    def test_catalog_references_resolve(self):
        self.assertEqual(self.catalog['umf'], '0.10.0')
        for element in self.elements.values():
            self.assertEqual(element['kind'] in ('record', 'field'), True)
            if element['kind'] == 'record':
                for member in element['members']:
                    self.element(member['module'], member['element'])
                for key in element['keys']:
                    self.assertTrue(key['primary'])
                    for field in key['fields']:
                        self.element(field['module'], field['element'])
            elif 'itemType' not in element:
                self.assertIn(self.field_family(element), FAMILIES)
                self.assertEqual(element['cardinality'], 'one')
            else:
                self.assertIn(element['cardinality'], ('array', 'map'))
                self.assertNotIn('scalarType', element)

    def test_every_family_facet_and_collection_is_declared(self):
        families = {self.field_family(e) for e in self.singular_fields()}
        self.assertEqual(families, FAMILIES, 'every value family needs a singular field')
        facets = [e.get('facets') or {} for e in self.elements.values() if e['kind'] == 'field']
        self.assertTrue(any({'integerWidth': {'bits': 64, 'signed': True}} == f for f in facets))
        self.assertTrue(any(set(f) == {'precision', 'scale'} for f in facets))
        units = {f['length']['unit'] for f in facets if set(f) == {'length'}}
        self.assertEqual(units, {'unicode-scalar', 'byte'}, 'string and binary length facets')
        arrays = [e for e in self.elements.values() if e.get('cardinality') == 'array']
        maps = [e for e in self.elements.values() if e.get('cardinality') == 'map']
        self.assertTrue(arrays and maps)
        faceted_items = [e for e in self.elements.values()
                         if 'itemType' in e and (self.element(e['itemType']['module'], e['itemType']['element']).get('facets') or {})]
        self.assertTrue(faceted_items, 'a collection item carries facets')
        deepest = max(self.chain_depth(e) for e in arrays + maps)
        self.assertGreaterEqual(deepest, 2, 'a nested item chain beyond a single hop')

    def chain_depth(self, element, depth=0):
        while 'itemType' in element:
            element = self.element(element['itemType']['module'], element['itemType']['element'])
            depth += 1
        return depth

    def leaf_family(self, element):
        while 'itemType' in element:
            element = self.element(element['itemType']['module'], element['itemType']['element'])
        return self.field_family(element)

    def test_non_string_key_components_are_declared(self):
        covered = set()
        for element in self.elements.values():
            if element['kind'] != 'record':
                continue
            for key in element['keys']:
                for field in key['fields']:
                    covered.add(self.field_family(self.element(field['module'], field['element'])))
        self.assertEqual(covered, KEY_FAMILIES, 'primary keys cover string plus every named non-string component')

    def test_cases_reference_the_schema_and_cover_the_gate(self):
        ids = [case['id'] for case in self.cases]
        self.assertEqual(len(ids), len(set(ids)), 'unique case ids')
        families_seen, cross_family, probes = set(), set(), {}
        for case in self.cases:
            self.assertIn(case['expect'], ('valid', 'refused', 'unmeasured'))
            element = self.element('bdiff', case['field'])
            self.check_cell(element, case['value'], cross=bool(case.get('crossFamily')),
                            duplicates_ok=case.get('probe') == 'DUPLICATE_MAP_KEY')
            if 'itemType' not in element:
                families_seen.add(self.field_family(element))
                kind = case['value'].get('kind')
                if case.get('crossFamily'):
                    self.assertNotEqual(kind, self.field_family(element))
                    cross_family.add((self.field_family(element), kind))
            text = case['value'].get('text', '') if isinstance(case['value'], dict) else ''
            if '\x00' in text:
                probes.setdefault('LOADER_NUL_REFUSED', []).append(case['id'])
            if any('\ud800' <= ch <= '\udfff' for ch in text):
                probes.setdefault('LONE_SURROGATE_UNTESTED', []).append(case['id'])
        self.assertEqual(families_seen, FAMILIES, 'every family is probed by a case')
        self.assertGreaterEqual(len(cross_family), 3, 'cross-family carriers are probed')
        self.assertIn('LOADER_NUL_REFUSED', probes)
        self.assertIn('LONE_SURROGATE_UNTESTED', probes)
        for faceted in ('CellSample-s_limited', 'CellSample-i_wide', 'CellSample-d_precise', 'CellSample-x_small'):
            self.assertTrue(any(c['field'] == faceted and c['expect'] == 'refused' for c in self.cases),
                            f'{faceted} has a refusal case at its facet boundary')
        for case in self.cases:
            if case.get('probe') == 'LOADER_NUL_REFUSED':
                self.assertEqual(case['expect'], 'refused')
            if case.get('probe') == 'LONE_SURROGATE_UNTESTED':
                self.assertEqual(case['expect'], 'unmeasured', 'measure before the gate, do not guess')

    def test_records_reference_the_schema_and_cover_the_gate(self):
        ids = [record['id'] for record in self.records]
        self.assertEqual(len(ids), len(set(ids)), 'unique record ids')
        types_seen, families_seen = set(), set()
        for record in self.records:
            definition = self.records_of(record['type'])
            types_seen.add(record['type'])
            members = {self.element(member['module'], member['element'])['name']:
                       self.element(member['module'], member['element'])
                       for member in definition['members']}
            for name, cell in record['values'].items():
                self.assertIn(name, members, f'{record["id"]}: unknown member {name}')
                element = members[name]
                families_seen.add(self.leaf_family(element))
                self.check_cell(element, cell)
            key_members = {self.element(f['module'], f['element'])['name']
                           for key in definition['keys'] for f in key['fields']}
            for name in key_members:
                self.assertIn(name, record['values'], f'{record["id"]}: missing key component {name}')
            for name, element in members.items():
                if element['nullability'] == 'required':
                    self.assertIn(name, record['values'], f'{record["id"]}: missing member {name}')
        self.assertEqual(types_seen, {'CellSample', 'KeyNumeric', 'KeyTemporalBin', 'KeyBoolean'})
        self.assertLessEqual(FAMILIES, families_seen, 'records exercise every family somewhere')
        # key-component families through actual record values
        key_pairs = set()
        for record in self.records:
            definition = self.records_of(record['type'])
            for key in definition['keys']:
                for field in key['fields']:
                    element = self.element(field['module'], field['element'])
                    key_pairs.add((record['type'], self.field_family(element),
                                   record['values'][element['name']]['kind']))
        # Temporal components cannot be key components upstream (KEY_EQUALITY, see
        # KEY_FAMILIES above), so KeyTemporalBin's primary key carries only its string
        # scope component and its binary component; every record type leads with one
        # required string (the copy-store scope field) before its non-string coverage.
        self.assertEqual({(t, f) for t, f, _ in key_pairs},
                         {('KeyNumeric', 'string'), ('KeyNumeric', 'integer'), ('KeyNumeric', 'decimal'),
                          ('KeyTemporalBin', 'string'), ('KeyTemporalBin', 'binary'),
                          ('KeyBoolean', 'string'), ('KeyBoolean', 'boolean'),
                          ('CellSample', 'string')})
        for _, family, carrier_kind in key_pairs:
            self.assertEqual(carrier_kind, family)

    def test_every_record_declares_its_copy_store_scope(self):
        """The corpus installs as a copy-store graph: each record declares the
        truss.graph scope on its first primary-key field, which must be one required
        string (graph-copy.sql admits only such graphs into person_graph_apply_batch)."""
        self.assertEqual(self.catalog['vocabularies'].get('truss.graph'), {'version': '0.1.0'})
        for element in self.elements.values():
            if element['kind'] != 'record':
                continue
            first = self.element(element['keys'][0]['fields'][0]['module'],
                                 element['keys'][0]['fields'][0]['element'])
            self.assertEqual(first['scalarType'], 'string')
            self.assertEqual((first['nullability'], first['cardinality']), ('required', 'one'))
            self.assertEqual(element.get('extensions', {}).get('truss.graph'),
                             {'scope': {'module': 'bdiff', 'element': first['id']}},
                             f'{element["id"]}: scope must name the first primary-key field')

    def test_every_declared_field_is_exercised(self):
        used = {case['field'] for case in self.cases}
        for record in self.records:
            definition = self.records_of(record['type'])
            name_to_id = {self.element(member['module'], member['element'])['name']: member['element']
                          for member in definition['members']}
            used.update(name_to_id[name] for name in record['values'])
        declared = {member['element'] for element in self.elements.values() if element['kind'] == 'record'
                    for member in element['members']}
        self.assertLessEqual(declared - used, set(), 'no dead fixture fields: every field is probed')


if __name__ == '__main__':
    unittest.main()