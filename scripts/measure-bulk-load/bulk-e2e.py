#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""End-to-end prototype of the bulk-load pipeline, timed per phase, on a COPY of a
loaded measurement store (never a real store). It uses the installed UMF functions
(validation, key derivation, item text) set-based in N concurrent sessions, writes
shadow tables, builds indexes, verifies, and simulates the publish rename.

usage: bulk-e2e.py SOCKET_DIR DATA_DIR N [export]
  export: write the staged documents to DATA_DIR/stage.K.bin (K = 0..23) first.
Output: one `PHASE name seconds` line per phase and `TOTAL seconds`.
Prerequisite: prep-setup.sql has been run (bulk_scratch.stage).
"""
import re, shutil, subprocess, sys, time, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import floor

sock, data, N = sys.argv[1], sys.argv[2], int(sys.argv[3])
PG_BIN = os.environ.get('TRUSS_PG_BIN') or (os.path.dirname(shutil.which('psql') or 'psql') + '/')   # directory of psql
PG_USER = os.environ.get('TRUSS_PG_USER', 'truss_local_admin')
PG_DB = os.environ.get('TRUSS_PG_DB', 'truss_local')
PSQL = [PG_BIN + 'psql', '-h', sock, '-U', PG_USER, '-d', PG_DB, '-X', '-Atq', '-v', 'ON_ERROR_STOP=1']
HERE = os.path.dirname(os.path.abspath(__file__))

def sql(text, **v):
    cmd = PSQL + [x for k, val in v.items() for x in ('-v', f'{k}={val}')]
    p = subprocess.run(cmd, input=text, capture_output=True, text=True)
    if p.returncode:
        sys.exit(p.stderr)
    return p.stdout.strip()

def par(jobs):
    """jobs: list of (sqltext, vars). Run concurrently; return outputs."""
    procs = []
    for text, v in jobs:
        cmd = PSQL + [x for k, val in v.items() for x in ('-v', f'{k}={val}')]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p.stdin.write(text); p.stdin.close(); procs.append(p)
    outs = []
    for p in procs:
        o = p.stdout.read(); e = p.stderr.read(); p.wait()
        if p.returncode:
            sys.exit(e)
        outs.append(o.strip())
    return outs

if len(sys.argv) > 4 and sys.argv[4] == 'export':
    for k in range(24):
        sql(f"\\copy (SELECT seq,key_cells,vals FROM bulk_scratch.stage WHERE seq%24={k}) TO '{data}/stage.{k}.bin' (FORMAT binary)")
    sys.exit(0)

marks = []
t_start = time.time(); t_last = t_start
def phase(name):
    global t_last
    now = time.time(); marks.append((name, now - t_last)); print(f'PHASE {name} {now - t_last:.2f}', flush=True); t_last = now

# P0 (not timed): shadow tables, empty staging.
rev = sql("SELECT max(rev) FROM truss.object")
ddl = "DROP SCHEMA IF EXISTS shadow CASCADE; CREATE SCHEMA shadow; " + ";".join(floor.TABLES[k].format(u='', s='shadow') for k in floor.TABLES) + \
      "; DROP TABLE IF EXISTS bulk_scratch.stage2; CREATE UNLOGGED TABLE bulk_scratch.stage2 (seq int, key_cells jsonb, vals jsonb);"
sql(ddl)
t_start = time.time(); t_last = t_start

# P1: documents reach the server (COPY into an unlogged staging table, N sessions).
jobs = []
for j in range(N):
    files = [k for k in range(24) if k % N == j]
    if files:
        jobs.append(("".join(f"COPY bulk_scratch.stage2 FROM '{data}/stage.{k}.bin' (FORMAT binary);\n" for k in files), {}))
par(jobs); sql("CREATE UNIQUE INDEX ON bulk_scratch.stage2 (seq)")
phase('stage_copy')

# P2: validate, derive keys, render, write shadow rows (N sessions, disjoint seq ranges).
WORK = r"""
WITH t AS MATERIALIZED (SELECT t.type_id, t.document_id, t.module, t.element, k.key_num, k.prop_ids
   FROM truss.type_def t JOIN truss.key_def k USING (type_id)
   WHERE t.element = 'Document' AND k.is_primary AND k.retired_rev IS NULL),
 ns AS MATERIALIZED (SELECT truss.runtime_graph_copy_key_namespace(t.type_id, t.key_num) AS namespace FROM t),
 p AS MATERIALIZED (
  SELECT s.seq, t.type_id, t.key_num, kb.key_bytes,
   convert_to('umf-key-tuple-v1:hex:' || encode(kb.key_bytes, 'hex'), 'UTF8') AS key_transport,
   v.props || (SELECT jsonb_object_agg(q.prop_id::text, s.key_cells->(q.ord::int - 1)) FROM unnest(t.prop_ids) WITH ORDINALITY q(prop_id, ord)) AS props,
   truss.runtime_graph_copy_item_text('node', jsonb_build_object('type', jsonb_build_array(t.document_id, t.module, t.element),
      'key', s.key_cells, 'values', v.named), 1) AS item,
   v.invalid
  FROM bulk_scratch.stage2 s CROSS JOIN t
  CROSS JOIN LATERAL truss.runtime_graph_batch_values(t.type_id, t.prop_ids, s.vals) v
  CROSS JOIN LATERAL (SELECT truss.runtime_graph_replace_key(t.type_id, t.key_num, s.key_cells) AS key_bytes) kb
  WHERE s.seq BETWEEN :lo AND :hi),
 o AS (INSERT INTO shadow.object(id,type_id,props,retained,root_id,root_type,rev,ver,created_at,updated_at)
   SELECT :idbase + p.seq, p.type_id, p.props, NULL, NULL, NULL, :rev, 1, now(), now() FROM p RETURNING 1),
 g AS (INSERT INTO shadow.key_bucket_guard(namespace_sha256,key_sha256,generation)
   SELECT sha256(ns.namespace), sha256(p.key_transport), 0 FROM p, ns RETURNING 1),
 b AS (INSERT INTO shadow.object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)
   SELECT :idbase + p.seq, p.type_id, p.key_num, :idbase + p.seq, ns.namespace, p.key_transport,
          convert_to('{"profile":"truss-graph-copy-key/0.1"}', 'UTF8') FROM p, ns RETURNING 1),
 i AS (INSERT INTO shadow.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)
   SELECT 'node', p.type_id, p.key_bytes, true, :idbase + p.seq, NULL, 1, '123456'::xid8, p.item FROM p RETURNING 1)
SELECT (SELECT count(*) FROM o) || ' ' || (SELECT count(*) FROM g) || ' ' || (SELECT count(*) FROM b) || ' ' || (SELECT count(*) FROM i)
  || ' invalid=' || (SELECT count(*) FILTER (WHERE cardinality(invalid) > 0) FROM p);
"""
DOCS = 100000
jobs = [(WORK, dict(lo=DOCS * i // N + 1, hi=DOCS * (i + 1) // N, idbase=10000000, rev=rev)) for i in range(N)]
outs = par(jobs)
phase('validate_render_write')
assert all(o.endswith('invalid=0') for o in outs), outs

# P3: indexes (one session per table, parallel workers inside), FK validation, ANALYZE.
PM = "SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=4;"
par([(PM + ";".join(d.format(s='shadow') for d in floor.INDEXES[k]) + ";", {}) for k in ['object', 'guard', 'bucket', 'item']])
phase('indexes')
sql(";".join(d.format(s='shadow') for d in floor.FKS) + ";")
phase('fk_validate')
par([(f"ANALYZE shadow.{t};", {}) for t in ['object', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item']])
phase('analyze')

# P4: verification of the stored rows against the checked text, N sessions over id ranges.
vtext = open(os.path.join(HERE, 'verify-range.sql')).read()
vtext = re.sub(r'truss\.(object_key_bucket|graph_copy_item|object)\b', r'shadow.\1', vtext)
lo0, hi0 = 10000001, 10000000 + DOCS
jobs = [(vtext, dict(lo=lo0 + (hi0 - lo0 + 1) * i // N, hi=lo0 + (hi0 - lo0 + 1) * (i + 1) // N - 1)) for i in range(N)]
outs = par(jobs)
phase('verify')
assert all('mismatches=0' in o for o in outs), outs

# P5: publish simulation: renames in one transaction (the real step swaps catalog identities and flips the guard state).
sql("BEGIN; " + "".join(f"ALTER TABLE shadow.{t} RENAME TO {t}_published; " for t in ['object', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item']) + "COMMIT;")
phase('publish_rename')
total = time.time() - t_start
print(f'TOTAL N={N} {total:.2f}')
chk = sql("SELECT count(*) FROM shadow.graph_copy_item_published s JOIN truss.graph_copy_item r ON r.kind='node' AND r.live AND r.key_bytes = s.key_bytes AND r.item = s.item")
print('items_identical_to_real_store', chk)
