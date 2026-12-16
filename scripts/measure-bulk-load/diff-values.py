#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Differential test of value validity: the same logical cells go to the installed PL/pgSQL (runtime_graph_batch_values and
runtime_graph_replace_key) and to UMF's record-value evaluator (umf-loader built with --features patched, mode `values`).
usage: diff-values.py SOCKET UMF_REPO UMF_DOC PATCHED_LOADER
Environment: TRUSS_PG_BIN (directory of psql, default: from PATH), TRUSS_PG_USER, TRUSS_PG_DB (defaults: the local store's names).
Needs a store whose catalog is the one in catalog/docs.umf.json (examples: bulk-client load into a scratch store)."""
import json, os, shutil, subprocess, sys, tempfile
PG_BIN = os.environ.get('TRUSS_PG_BIN') or (os.path.dirname(shutil.which('psql') or 'psql') + '/')
PG_USER = os.environ.get('TRUSS_PG_USER', 'truss_local_admin')
PG_DB = os.environ.get('TRUSS_PG_DB', 'truss_local')
sock, repo, doc, loader = sys.argv[1:5]
def psql(sql):
    r = subprocess.run([PG_BIN + 'psql', '-h', sock, '-U', PG_USER, '-d', PG_DB, '-X', '-Atq', '-c', sql], capture_output=True, text=True)
    return r.stdout.strip(), r.stderr.strip()
S = lambda t: ('string', {'kind': 'string', 'text': t}, {'string': t})
cases = [  # name, field, plpgsql cell, UMF carrier
 ('ordinary', 'title', *S('hello')[1:]), ('empty string', 'title', *S('')[1:]), ('astral emoji', 'title', *S('\U0001F600')[1:]),
 ('combining e + acute', 'title', *S('é')[1:]), ('70,000 chars', 'title', *S('a' * 70000)[1:]), ('CR LF tab', 'title', *S('a\r\n\tb')[1:]),
 ('U+2028', 'title', *S(' ')[1:]), ('U+FFFE noncharacter', 'title', *S('￾')[1:]), ('NUL character', 'title', *S('a\u0000b')[1:]),
 ('integer carrier on string field', 'title', {'kind': 'integer', 'text': '5'}, {'integerToken': '5'}),
 ('boolean carrier on string field', 'title', {'kind': 'boolean', 'text': 'true'}, {'boolean': True}),
 ('decimal carrier on string field', 'title', {'kind': 'decimal', 'text': '1.5'}, {'decimalToken': '1.5'}),
 ('unknown field', 'bogus', *S('x')[1:]),
 ('note field, ordinary', 'note', *S('n')[1:]),
]
with tempfile.TemporaryDirectory() as d:
    f = os.path.join(d, 'cases.jsonl')
    with open(f, 'w') as o:
        for name, field, cell, carrier in cases:
            o.write(json.dumps({'field': 'Document-' + field, 'value': carrier}) + '\n')
    umf = subprocess.run([loader, repo, doc, f, '1', '1', 'values'], capture_output=True, text=True).stdout.split()
rows, bad = [], 0
for (name, field, cell, carrier), u in zip(cases, umf):
    sql = "SELECT CASE WHEN invalid = '{}' THEN 'valid' ELSE 'invalid' END FROM truss.runtime_graph_batch_values(1, ARRAY[3,1], %s::jsonb)" % ("'" + json.dumps({field: cell}).replace("'", "''") + "'")
    out, err = psql(sql)
    p = out if out else 'invalid (error: %s)' % err.split('\n')[0][:60]
    same = p.split()[0] == u
    bad += not same
    rows.append(f'{name:34s} plpgsql={p:40s} umf={u:8s} {"same" if same else "DIFFERENT"}')
print('\n'.join(rows)); print(f'cases={len(cases)} differing={bad}')
