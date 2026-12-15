#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Behavioural tests of the bulk-load prototype on a COPY of a loaded store (docs/helix/02-design/graph-bulk-load.md):
  A  readers before and across publish (lock wait, lock_timeout, queued readers, snapshots)
  B  the writer role across the open load: session lock, crash of the leader, takeover of a stale load
  C  the change feed: positions taken before and during the load, one xid for the whole load
  D  catalog parity after the swap (constraints, indexes, triggers, ACLs, functions)
usage: bulk-tests.py SOCKET_DIR CORPUS_DIR   (needs BULK_CLIENT)"""
import importlib.util, os, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('e2e', os.path.join(HERE, 'bulk-e2e2.py'))
e2e = importlib.util.module_from_spec(spec); spec.loader.exec_module(e2e)
sock, corpus = sys.argv[1], sys.argv[2]
Psql, oneshot = e2e.Psql, e2e.oneshot
GRAPH = "'truss_local_graph'::regrole::oid"


def empty():
    subprocess.run([e2e.PSQL_BIN + 'psql', '-h', sock, '-U', 'truss_local_admin', '-d', 'truss_local', '-X', '-q', '-f', os.path.join(HERE, 'empty-store.sql')], check=True, capture_output=True)


def load_open(n=4):
    sys.argv = ['x', sock, corpus, str(n), '--keep-open']
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ctx = e2e.main()
    return ctx


def feed(session, after):
    """Answer of graph_changes_answer in one read-only transaction: (item total, parts, position)."""
    a = 'NULL::text' if after is None else "'%s'" % after
    row = session.run(f"BEGIN READ ONLY; SELECT body FROM truss.graph_changes_answer({a}, {GRAPH}) body WHERE body LIKE '{{\"position\"%' OR body LIKE '{{\"outcome\"%'; COMMIT;")
    return row


def sig():
    return oneshot(sock, """SELECT string_agg(x, E'\\n' ORDER BY x) FROM (
 SELECT 'con ' || conrelid::regclass || ' ' || conname || ' ' || pg_get_constraintdef(oid) AS x FROM pg_constraint
   WHERE contype <> 't' AND (conrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass)
      OR confrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass))
 UNION ALL SELECT 'idx ' || pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass)
 UNION ALL SELECT 'trg ' || pg_get_triggerdef(oid) || ' enabled=' || tgenabled::text FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass)
 UNION ALL SELECT 'rel ' || c.relname || ' owner=' || c.relowner::regrole || ' acl=' || coalesce(c.relacl::text, '') || ' persistence=' || c.relpersistence::text || ' opts=' || coalesce(c.reloptions::text, '')
   FROM pg_class c WHERE c.oid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass)
 UNION ALL SELECT 'col ' || a.attrelid::regclass || ' ' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod) || ' ' || a.attnotnull::text || ' ' || coalesce(a.attgenerated::text,'') || ' ' || coalesce(pg_get_expr(d.adbin, d.adrelid), '')
   FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
   WHERE a.attnum > 0 AND NOT a.attisdropped AND a.attrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass)
) q""")


def banner(t):
    print('\n== ' + t, flush=True)


# ---------------------------------------------------------------- D (parity) is checked inside A.
banner('A. readers before and across publish')
empty()
before_sig = sig()
before_fn = oneshot(sock, e2e.bulk_sql.DEPENDENT_FUNCTIONS)
ctx = load_open()
total = ctx.expected
print(f'load staged and verified: {total} items, writer xid {ctx.xid}')
rc_idle = Psql(sock);  rc_idle.run('BEGIN;')                                   # READ COMMITTED, no live table touched yet
rr_idle = Psql(sock);  rr_idle.run('BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT 1;')   # snapshot taken, no live table touched
rc_touch = Psql(sock); rc_touch.run('BEGIN;'); n0 = rc_touch.run('SELECT count(*) FROM truss.object')   # touched the live tables
print(f'reader that touched live tables sees {n0} objects (before publish)')
# publish while that reader is open: the table lock cannot be had
t = time.time(); r = e2e.publish(ctx, lock_timeout='1s', attempts=1); dt = time.time() - t
print(f'publish with an open reader: result={r} after {dt:.2f} s (lock_timeout 1 s); load stays staged: ' + oneshot(sock, "SELECT state FROM bulk_scratch.bulk_load ORDER BY id DESC LIMIT 1"))
# a new reader arriving while publish waits queues behind the pending exclusive request
res = {}
def pending_publish():
    res['pub'] = e2e.publish(ctx, lock_timeout='3s', attempts=1)
th = threading.Thread(target=pending_publish); th.start(); time.sleep(0.6)
newr = Psql(sock); t = time.time(); newr.run('SELECT count(*) FROM truss.object'); queued = time.time() - t
th.join()
print(f'new reader started 0.6 s into a pending publish waited {queued:.2f} s (publish lock_timeout 3 s expired: {res["pub"] is None})')
# the open reader finishes; publish with retries succeeds
rc_touch.run('COMMIT;')
t = time.time(); r = e2e.publish(ctx, lock_timeout='1s', attempts=3); print(f'publish after the reader committed: {r} wall {time.time() - t:.2f} s')
print('same-transaction reader that touched tables before, new statement:', rc_touch.run('SELECT count(*) FROM truss.object'))
print('READ COMMITTED reader idle across publish, first statement after:', rc_idle.run('SELECT count(*) FROM truss.object'))
print('REPEATABLE READ reader (snapshot before publish, first touch after):', rr_idle.run('SELECT count(*) FROM truss.object'))
print('REPEATABLE READ reader, edge table:', rr_idle.run('SELECT count(*) FROM truss.edge'))
for s in (rc_idle, rr_idle, rc_touch, newr):
    s.close()
after_sig = sig(); after_fn = oneshot(sock, e2e.bulk_sql.DEPENDENT_FUNCTIONS)
print('D. catalog parity (constraints, indexes, triggers, ACLs, columns, generated columns, functions):',
      'IDENTICAL' if before_sig == after_sig and before_fn == after_fn else 'DIFFERENT')
if before_sig != after_sig:
    import difflib
    print('\n'.join(list(difflib.unified_diff(before_sig.split('\n'), after_sig.split('\n'), lineterm=''))[:20]))
print(f'stored rows: objects={oneshot(sock, "SELECT count(*) FROM truss.object")} edges={oneshot(sock, "SELECT count(*) FROM truss.edge")} items={oneshot(sock, "SELECT count(*) FROM truss.graph_copy_item")}')

banner('B. writer role across the open load: crash of the leader, takeover')
empty()
ctx = load_open()
other = Psql(sock)
print('another writer (same advisory key, as graph_apply_batch / graph_replace take it): try-lock while the load is open ->', other.run("SELECT pg_try_advisory_xact_lock(1953658227,1735549296)"), '(f = busy)')
print('load row and shadow tables visible to other sessions (committed):', other.run("SELECT state FROM bulk_scratch.bulk_load ORDER BY id DESC LIMIT 1"), other.run("SELECT count(*) FROM bulk_shadow.object"), 'objects in the shadow set')
print('takeover attempt while the leader lives ->', other.run("SELECT pg_try_advisory_lock(1953658227,1735549296)"), '(f = refused)')
ctx.L.p.kill()   # the leader client dies: its backend ends, the lock and the open transaction go with it
time.sleep(1.0)
print('after the leader died: lock free ->', other.run("SELECT pg_try_advisory_lock(1953658227,1735549296)"), '; load row still', other.run("SELECT state FROM bulk_scratch.bulk_load ORDER BY id DESC LIMIT 1"),
      '; shadow objects still', other.run("SELECT count(*) FROM bulk_shadow.object"), '; live objects', other.run("SELECT count(*) FROM truss.object"))
t = time.time()
other.run("BEGIN; DROP SCHEMA bulk_shadow CASCADE; DROP TABLE IF EXISTS bulk_scratch.stage_node, bulk_scratch.stage_link; UPDATE bulk_scratch.bulk_load SET state='abandoned' WHERE state='staging'; COMMIT;")
print(f'takeover cleanup {time.time() - t:.2f} s; states now:', other.run("SELECT string_agg(state, ',' ORDER BY id) FROM bulk_scratch.bulk_load"), '; shadow schema exists:', other.run("SELECT count(*) FROM pg_namespace WHERE nspname='bulk_shadow'"))
other.run("SELECT pg_advisory_unlock(1953658227,1735549296)")
print('writer lock free for a normal writer afterwards ->', other.run("SELECT pg_try_advisory_xact_lock(1953658227,1735549296)"))
other.close()

banner('C. change feed: positions before and during the load, one xid')
empty()
fs = Psql(sock)
x0 = fs.run(f"BEGIN READ ONLY; SELECT (body::json->>'position') FROM truss.graph_changes_answer(NULL::text, {GRAPH}) body WHERE body LIKE '{{\"position\"%'; COMMIT;")
print('position before the load:', x0)
ctx = load_open()
x1 = fs.run(f"BEGIN READ ONLY; SELECT (body::json->>'position') FROM truss.graph_changes_answer(NULL::text, {GRAPH}) body WHERE body LIKE '{{\"position\"%'; COMMIT;")
print('position during the load (publish transaction open, xid %s):' % ctx.xid, x1)
print('full read during the load:', feed(fs, None))
e2e.publish(ctx, lock_timeout='2s', attempts=3)
for name, pos in (('from the position before the load', x0), ('from the position taken during the load', x1), ('full read (no position)', None)):
    print(f'answer {name}:', feed(fs, pos))
full = feed(fs, None)
import json
newpos = json.loads(full)['position']
print('answer from the position that read returned (resume):', feed(fs, newpos))
print('items by writer xid:', oneshot(sock, f"SELECT count(*) || ' of ' || (SELECT count(*) FROM truss.graph_copy_item) || ' items carry xid ' || '{ctx.xid}'  FROM truss.graph_copy_item WHERE xid = '{ctx.xid}'::xid8"),
      '| graph_copy_state:', oneshot(sock, "SELECT 'write_xid=' || write_xid || ' last_replace_xid=' || last_replace_xid || ' writing=' || writing FROM truss.graph_copy_state"))
parts = oneshot(sock, f"SELECT count(*) FROM truss.graph_changes_answer(NULL::text, {GRAPH}) body WHERE body LIKE '{{\"part\"%'")
print('answer parts (256 KiB groups, no order promised within the one xid):', parts)
fs.close()
