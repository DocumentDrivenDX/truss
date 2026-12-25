import argparse
import json
from pathlib import Path
import subprocess
import sys

import psycopg
from truss import LocalPostgres

DUMP = Path(__file__).with_name('canonical-dump.sql').read_text()
MUTATION = ("UPDATE truss.object SET props = jsonb_set(props, '{1,text}', '\"changed\"') "
            "WHERE props -> '1' ->> 'text' = 'second'")


def leaves(value, path=''):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, f'{path}/{key}')
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, f'{path}/{index}')
    else:
        yield path, value


def differences(left, right):
    a, b = dict(leaves(left)), dict(leaves(right))
    return sorted(p for p in a.keys() | b.keys() if a.get(p, ...) != b.get(p, ...))


def dump(directory, mutate=False):
    with LocalPostgres(directory / 'postgres') as runtime:
        with psycopg.connect(runtime.info.connection_uri) as connection:
            if mutate:
                connection.execute('SET LOCAL session_replication_role = replica')
                if connection.execute(MUTATION).rowcount != 1:
                    raise RuntimeError('The mutation did not change exactly one object')
            result = connection.execute(DUMP).fetchone()[0]
            connection.rollback()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('quickstart', type=Path)
    parser.add_argument('first', type=Path)
    parser.add_argument('second', type=Path)
    args = parser.parse_args()
    runs = [subprocess.Popen([sys.executable, str(args.quickstart), str(d)], stdout=subprocess.DEVNULL)
            for d in (args.first, args.second)]
    if any(run.wait() for run in runs):
        raise SystemExit('quickstart failed')
    first, second = dump(args.first), dump(args.second)
    same = differences(first, second)
    if same:
        raise SystemExit(f'independent installs differ at {same}')
    mutated = differences(first, dump(args.second, mutate=True))
    if mutated != ['/object/1/props/1/text']:
        raise SystemExit(f'one-value mutation differs at {mutated}')
    print(json.dumps({'identical': True, 'tables': sorted(k for k in first if k != 'profile'),
                      'mutation_differences': mutated}))


if __name__ == '__main__':
    main()
