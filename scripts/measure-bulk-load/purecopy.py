#!/usr/bin/env python3
"""Pure COPY floor: binary COPY of the stored rows of a published store into empty,
index-free, trigger-free, logged tables (generated columns computed), 1 session vs 10.
usage: purecopy.py PSQL_CMD_PREFIX...   (e.g. /tmp/tbs/psqlw.sh)"""
import subprocess, sys, time, os, concurrent.futures as cf
P = sys.argv[1:]
D = '/tmp/tbs/pc'; os.makedirs(D, exist_ok=True)
def q(sql): return subprocess.run(P + ['-qAtc', sql], check=True, capture_output=True, text=True).stdout
COLS = {}
TABLES = ['object', 'object_key_bucket', 'key_bucket_guard', 'graph_copy_item', 'edge']
for t in TABLES:
    COLS[t] = q(f"select string_agg(quote_ident(attname), ',' order by attnum) from pg_attribute where attrelid='truss.{t}'::regclass and attnum>0 and not attisdropped and attgenerated=''").strip()
K = 10
def export(args):
    t, k = args
    sub = f"select {COLS[t]} from truss.{t} where ((ctid::text::point)[0]::bigint*7 + (ctid::text::point)[1]::bigint) % {K} = {k}"
    subprocess.run(P + ['-qc', f"\\copy ({sub}) to '{D}/{t}.{k}.bin' with (format binary)"], check=True)
with cf.ThreadPoolExecutor(10) as ex: list(ex.map(export, [(t, k) for t in TABLES for k in range(K)]))
size = sum(os.path.getsize(f'{D}/{f}') for f in os.listdir(D)) / 1e6
rows = {t: int(q(f'select count(*) from truss.{t}')) for t in TABLES}
def fresh():
    q('drop schema if exists pc cascade; create schema pc')
    for t in TABLES: q(f'create table pc.{t} (like truss.{t} including generated including defaults)')
def load(ks):
    for t in TABLES:
        for k in ks:
            subprocess.run(P + ['-qc', f"\\copy pc.{t} ({COLS[t]}) from '{D}/{t}.{k}.bin' with (format binary)"], check=True)
for label, groups in (('1 session', [list(range(K))]), ('10 sessions', [[k] for k in range(K)])):
    ts = []
    for _ in range(3):
        fresh(); t0 = time.time()
        with cf.ThreadPoolExecutor(len(groups)) as ex: list(ex.map(load, groups))
        ts.append(time.time() - t0)
    print(f'pure COPY (binary, no indexes, logged), {label}: ' + ' '.join(f'{x:.2f}' for x in ts) + f' s   rows={rows} binary_mb={size:.0f}')
q('drop schema pc cascade')
