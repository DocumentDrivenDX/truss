"""Strict JSON envelope decoding for retained current-query source frames."""
import json
from decimal import Decimal


class CurrentQueryPipeError(ValueError):
    """The original computation invocation cannot be used or retried."""


def _envelope(raw):
    def pairs(items):
        value = {}
        for key, child in items:
            if key in value:
                raise CurrentQueryPipeError('Duplicate computation response member')
            value[key] = child
        return value
    def constant(_):
        raise CurrentQueryPipeError('Non-JSON computation value')
    # Only the envelope ID is consumed here. Numeric tokens remain in raw bytes;
    # float parsing is deliberately disabled rather than rounding owner content.
    try:
        value = json.loads(raw.decode('utf8', errors='strict'), object_pairs_hook=pairs,
                           parse_float=Decimal, parse_constant=constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise CurrentQueryPipeError('Original UTF-8 JSON computation frame required') from error
    if type(value) is not dict or type(value.get('requestId')) is not str:
        raise CurrentQueryPipeError('Original computation request correlation required')
    request_id = value['requestId']
    if not 1 <= len(request_id) <= 64 or not request_id.isascii() or not all(
            c.isalnum() or c in '_-' for c in request_id):
        raise CurrentQueryPipeError('Bounded computation request correlation required')
    return value
