# SPDX-License-Identifier: MIT OR Apache-2.0
"""``truss-py``: the Python host's CONTRACT-015 command-line program.

``truss-py <operation> [--database-url URL] [--input JSON]``. Exit codes: 0 ok,
1 error, 2 refused, 3 configuration or usage error. Prints one JSON line.
"""
import json
import os
import sys

from .host_operations import run_operation

USAGE = ('usage: truss-py <operation> [--database-url URL] [--input JSON]\n'
         'operations: inspect-installation\n'
         'Without --database-url, the standard PG* environment variables are used.')
OPERATIONS = {'inspect-installation': 'installation.inspect'}


def _usage(message: str) -> int:
    print(f'{message}\n{USAGE}', file=sys.stderr)
    return 3


def _emit(outcome: dict) -> int:
    print(json.dumps(outcome, separators=(',', ':')))
    return {'ok': 0, 'refused': 2}.get(outcome.get('outcome'), 1)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    operation = url = None
    raw_input = '{}'
    while args:
        arg = args.pop(0)
        if arg in ('-h', '--help'):
            print(USAGE)
            return 0
        if arg in ('--database-url', '--input'):
            if not args:
                return _usage(f'{arg} requires a value')
            value = args.pop(0)
            if arg == '--database-url':
                url = value
            else:
                raw_input = value
        elif operation is None and not arg.startswith('-'):
            operation = arg
        else:
            return _usage(f'unexpected argument: {arg}')
    if operation is None:
        return _usage('an operation is required')
    if operation not in OPERATIONS:
        return _usage(f'unknown operation: {operation}')
    try:
        input_value = json.loads(raw_input)
    except ValueError:
        return _usage('--input must be JSON')
    if url is None and 'PGHOST' not in os.environ:
        return _usage('no database configured')

    import psycopg
    try:
        connection = psycopg.connect(url or '', autocommit=False)
    except psycopg.Error:
        return _emit({'outcome': 'error', 'class': 'connection_failed',
                      'message': 'Could not connect to the database'})
    try:
        outcome = None
        try:
            with connection.transaction():
                outcome = run_operation(connection, OPERATIONS[operation], input_value)
                if outcome.get('outcome') != 'ok':
                    raise psycopg.Rollback()
        except psycopg.Error:
            outcome = {'outcome': 'error', 'class': 'transport_lost',
                       'message': 'Transaction settlement unknown'}
        return _emit(outcome)
    finally:
        connection.close()


if __name__ == '__main__':
    sys.exit(main())
