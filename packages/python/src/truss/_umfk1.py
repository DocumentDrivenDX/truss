# SPDX-License-Identifier: MIT OR Apache-2.0
"""Clean-room `umf-key-tuple-v1` (UMFK1) encoder written from UMF CONTRACT-040.

Truss realizes the subset its catalog stores: required singular boolean,
integer (unbounded or signed 64-bit), fixed-scale decimal, string and binary
components without other facets. Anything outside that subset is refused
before any byte is produced.
"""
import re

TEXT_LIMIT = 4000000
_TOKEN = re.compile(r'(-?)(0|[1-9][0-9]*)(?:\.([0-9]+))?(?:[eE]([+-]?[0-9]+))?')
_HEX = re.compile(r'[0-9a-fA-F]*')
_WRAPPERS = {'boolean': 'boolean', 'integer': 'integerToken', 'decimal': 'decimalToken',
             'string': 'string', 'binary': 'binaryHex'}
_UNKNOWN_QUALIFIERS = ('UNKNOWN_KEY_QUALIFIER', 'UNKNOWN_FACET', 'UNKNOWN_FACET_UNIT')


class KeyTupleRefused(ValueError):
    def __init__(self, code, message, path):
        super().__init__(f'{code} at {path}: {message}')
        self.code = code
        self.path = path


def uleb128(value):
    if type(value) is not int or value < 0:
        raise KeyTupleRefused('KEY_TUPLE_VALUE', 'Unsigned length required', '')
    out = bytearray()
    while True:
        rest, value = value & 0x7f, value >> 7
        out.append(rest | (0x80 if value else 0))
        if not value:
            return bytes(out)


def coefficient(token, scale, precision, path):
    """Exact integer coefficient of a JSON numeric token at `scale`, as minimal signed ASCII."""
    match = _TOKEN.fullmatch(token) if type(token) is str else None
    if match is None:
        raise KeyTupleRefused('KEY_TUPLE_TOKEN', 'Expected exact JSON numeric token', path)
    sign, whole, fraction, exponent = match.group(1), match.group(2), match.group(3) or '', match.group(4) or '0'
    digits = (whole + fraction).lstrip('0')
    if not digits:
        return '0'
    if len(exponent.lstrip('+-').lstrip('0')) > 32:
        raise KeyTupleRefused('LIMIT', 'Nonzero exponent exceeds bounded tuple domain', path)
    shift = int(exponent) - len(fraction) + scale
    if shift < 0:
        cut = -shift
        if cut > len(digits) or digits[len(digits) - cut:].strip('0'):
            raise KeyTupleRefused('KEY_TUPLE_ROUNDING', 'Value is not exactly representable at declared scale', path)
        digits = digits[:len(digits) - cut] or '0'
    else:
        length = len(digits) + shift
        if precision is not None and length > precision:
            raise KeyTupleRefused('KEY_TUPLE_DOMAIN', 'Decimal coefficient exceeds precision', path)
        if length + len(sign) > TEXT_LIMIT:
            raise KeyTupleRefused('LIMIT', 'Numeric expansion exceeds tuple limit', path)
        digits += '0' * shift
    if precision is not None and len(digits) > precision:
        raise KeyTupleRefused('KEY_TUPLE_DOMAIN', 'Decimal coefficient exceeds precision', path)
    return ('-' if sign and digits != '0' else '') + digits


def _component(field, value, path):
    if type(value) is not dict or len(value) != 1:
        raise KeyTupleRefused('KEY_TUPLE_ABSENT', 'Key component must be present and typed', path)
    expected = _WRAPPERS[field['scalarType']]
    if expected not in value:
        raise KeyTupleRefused('KEY_TUPLE_VALUE', 'Value wrapper does not match key component', path)
    item, facets = value[expected], field.get('facets') or {}
    if expected == 'boolean':
        if type(item) is not bool:
            raise KeyTupleRefused('KEY_TUPLE_VALUE', 'Expected boolean', path)
        return 1, b'\x01' if item else b'\x00'
    if type(item) is not str:
        raise KeyTupleRefused('KEY_TUPLE_VALUE', 'Numeric and binary values require exact lexical strings', path)
    if expected == 'integerToken':
        token = coefficient(item, 0, None, path)
        width = facets.get('integerWidth')
        if width is not None:
            magnitude = abs(int(token))
            bits = magnitude.bit_length()
            negative = token.startswith('-')
            if width['signed']:
                fits = bits < width['bits'] or (negative and bits == width['bits'] and magnitude & (magnitude - 1) == 0)
            else:
                fits = not negative and bits <= width['bits']
            if not fits:
                raise KeyTupleRefused('KEY_TUPLE_DOMAIN', 'Integer exceeds declared width/signedness', path)
        return 2, token.encode('ascii')
    if expected == 'decimalToken':
        token = coefficient(item, facets['scale'], facets['precision'], path)
        return 3, uleb128(facets['scale']) + token.encode('ascii')
    if expected == 'string':
        try:
            encoded = item.encode('utf-8')
        except UnicodeEncodeError as error:
            raise KeyTupleRefused('KEY_TUPLE_UNICODE', 'Unpaired surrogate', path) from error
        if len(encoded) > TEXT_LIMIT:
            raise KeyTupleRefused('LIMIT', 'UTF-8 payload exceeds tuple limit', path)
        return 4, encoded
    if len(item) % 2 or not _HEX.fullmatch(item):
        raise KeyTupleRefused('KEY_TUPLE_VALUE', 'Binary input must be whole hexadecimal bytes', path)
    return 5, bytes.fromhex(item)


def _same_keys(value, keys):
    return type(value) is dict and set(value) == set(keys)


def _qualified(field):
    if (type(field) is not dict or field.get('kind') != 'field' or field.get('cardinality') != 'one'
            or field.get('nullability') != 'required' or field.get('scalarType') not in _WRAPPERS):
        return False
    facets = field.get('facets', {})
    if field['scalarType'] == 'integer':
        return facets == {} or (_same_keys(facets, ('integerWidth',))
                                and facets['integerWidth'] == {'bits': 64, 'signed': True})
    if field['scalarType'] == 'decimal':
        precision, scale = (facets.get('precision'), facets.get('scale')) if type(facets) is dict else (None, None)
        return (_same_keys(facets, ('precision', 'scale')) and type(precision) is int and type(scale) is int
                and 1 <= precision <= 2147483647 and 0 <= scale <= precision)
    return facets == {}


def encode_key_tuple_bytes(source, identity, values, diagnostics=()):
    """Return (keyPath, UMFK1 bytes) for one key tuple of a validated UMF 0.10 document."""
    if not _same_keys(identity, ('module', 'element', 'key')):
        raise KeyTupleRefused('KEY_TUPLE_MISSING', 'Explicit Record/Key identity required', '/identity')
    elements, selected = {}, None
    for mi, module in enumerate(source['modules']):
        for ei, element in enumerate(module['elements']):
            path = f'/modules/{mi}/elements/{ei}'
            elements[(module['id'], element['id'])] = (element, path)
            if element.get('kind') != 'record' or (module['id'], element['id']) != (identity['module'], identity['element']):
                continue
            for ki, key in enumerate(element.get('keys') or ()):
                if key['id'] == identity['key']:
                    selected = (element, path, key, f'{path}/keys/{ki}')
    if selected is None:
        raise KeyTupleRefused('KEY_TUPLE_MISSING', 'Explicit Record/Key identity does not resolve', '/identity')
    record, record_path, key, key_path = selected
    references = key.get('fields')
    if type(references) is not list or not 1 <= len(references) <= 1024:
        raise KeyTupleRefused('KEY_TUPLE_MISSING', 'Key components required', key_path)
    members = {(r['module'], r['element']): f'{record_path}/members/{i}' for i, r in enumerate(record.get('members') or ())}
    components, relevant = [], [key_path]
    for reference in references:
        address = (reference['module'], reference['element'])
        found = elements.get(address)
        if found is None or address not in members or not _qualified(found[0]):
            raise KeyTupleRefused('KEY_TUPLE_UNSUPPORTED', 'Key component outside the supported UMFK1 subset', key_path)
        components.append(found[0])
        relevant += [found[1] + '/facets', members[address]]
    for diagnostic in diagnostics:
        if (diagnostic.get('severity') == 'warning' and diagnostic.get('code') in _UNKNOWN_QUALIFIERS
                and any(diagnostic['path'] == p or diagnostic['path'].startswith(p + '/') for p in relevant)):
            raise KeyTupleRefused('KEY_TUPLE_UNKNOWN', 'Relevant qualifier has no defined encoding meaning', diagnostic['path'])
    if type(values) is not list or len(values) != len(components):
        raise KeyTupleRefused('KEY_TUPLE_ARITY', 'Expected one value per key component', '/values')
    text = sum(len(v) for value in values if type(value) is dict for v in value.values() if type(v) is str)
    if text > TEXT_LIMIT:
        raise KeyTupleRefused('LIMIT', 'Aggregate key value text exceeds limit', '/values')
    out = bytearray(b'UMFK1' + uleb128(len(values)))
    for index, (field, value) in enumerate(zip(components, values)):
        tag, payload = _component(field, value, f'/values/{index}')
        out += bytes((tag,)) + uleb128(len(payload)) + payload
        if len(out) > TEXT_LIMIT:
            raise KeyTupleRefused('LIMIT', 'Encoded tuple exceeds limit', '/values')
    return key_path, bytes(out)
