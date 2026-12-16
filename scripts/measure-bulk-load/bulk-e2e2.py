#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Second-generation prototype of the bulk-load pipeline (docs/helix/02-design/graph-bulk-load.md).

Differences from bulk-e2e.py: two node types plus two link relationships with an association
record each; documents are read from disk and staged by the Go client (bulk-client); the load
state is committed in its own transaction and the writer role is held by a session advisory lock
(not by an open transaction); the item xid is the xid of the publish transaction; indexes, foreign
keys and triggers come from the installed layout (pg_dump of the real tables) and are rebuilt on
the shadow tables; publish drops the empty live tables, moves the shadow tables in and recreates
the dependents, in one transaction with lock_timeout. Runs against a COPY of a loaded store.

usage: bulk-e2e2.py SOCKET_DIR CORPUS_DIR N [--keep-open] [--rss FILE]
Output: PHASE lines, TOTAL, and checks. Needs an emptied store (empty-store.sql), env BULK_CLIENT.
"""
import os, re, shutil, subprocess, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bulk_sql

HERE = os.path.dirname(os.path.abspath(__file__))
PG_BIN = os.environ.get('TRUSS_PG_BIN') or (os.path.dirname(shutil.which('psql') or 'psql') + '/')   # directory of psql
PG_USER = os.environ.get('TRUSS_PG_USER', 'truss_local_admin')
PG_DB = os.environ.get('TRUSS_PG_DB', 'truss_local')
PSQL_BIN = PG_BIN
LOCKKEY = '1953658227,1735549296'


class Psql:
    """A persistent psql session: send SQL, read output up to a sentinel."""
    def __init__(self, sock, user=PG_USER, db=PG_DB):
        self.p = subprocess.Popen([PSQL_BIN + 'psql', '-h', sock, '-U', user, '-d', db, '-X', '-Atq'], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.n = 0

    def run(self, sql, **v):
        self.n += 1
        mark = f'@@END{self.n}@@'
        pre = ''.join(f'\\set {k} {val}\n' for k, val in v.items())
        sql = sql.rstrip()
        if not sql.endswith(';'):
            sql += ';'
        self.p.stdin.write(pre + sql + f'\n\\echo {mark}\n'); self.p.stdin.flush()
        out = []
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError('psql died: ' + ''.join(out))
            if line.strip() == mark:
                break
            out.append(line)
        text = ''.join(out).strip()
        if 'ERROR:' in text:
            raise RuntimeError(text)
        return text

    def close(self):
        try:
            self.p.stdin.close(); self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def oneshot(sock, sql, **v):
    s = Psql(sock)
    try:
        return s.run(sql, **v)
    finally:
        s.close()


def par(sock, jobs):
    """jobs: list of (sql, vars). One new session each, concurrently. Returns outputs."""
    sessions = [Psql(sock) for _ in jobs]
    res = [None] * len(jobs)
    err = []
    def go(i):
        try:
            res[i] = sessions[i].run(jobs[i][0], **jobs[i][1])
        except Exception as e:
            err.append(e)
    th = [threading.Thread(target=go, args=(i,)) for i in range(len(jobs))]
    [t.start() for t in th]; [t.join() for t in th]
    [s.close() for s in sessions]
    if err:
        raise err[0]
    return res


class Ctx:
    pass


def capture_layout(sock):
    """Installed layout of the five live tables, as pg_dump prints it (not timed; the real routine reads the catalog)."""
    out = {}
    for sec in ('pre-data', 'post-data'):
        args = [PSQL_BIN + 'pg_dump', '-h', sock, '-U', PG_USER, '-d', PG_DB, '-s', f'--section={sec}']
        for t in bulk_sql.TABLES:
            args += ['-t', f'truss.{t}']
        out[sec] = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    return out


def main():
    sock, corpus, N = sys.argv[1], sys.argv[2], int(sys.argv[3])
    client = os.environ['BULK_CLIENT']
    shadow = 'bulk_shadow'
    layout = capture_layout(sock)   # untimed
    pre = bulk_sql.statements(bulk_sql.to_shadow(layout['pre-data'], shadow))
    idx, fks, trig = bulk_sql.classify(bulk_sql.statements(bulk_sql.to_shadow(layout['post-data'], shadow)))
    oneshot(sock, "CREATE SCHEMA IF NOT EXISTS bulk_scratch; DROP SCHEMA IF EXISTS %s CASCADE; DROP TABLE IF EXISTS bulk_scratch.stage_node, bulk_scratch.stage_link;"
            "CREATE TABLE IF NOT EXISTS bulk_scratch.bulk_load(id bigserial PRIMARY KEY, state text NOT NULL, leader_pid int, started timestamptz DEFAULT now(), shadow text, writer_xid xid8);" % shadow)
    rev = oneshot(sock, "SELECT rev FROM truss.schema_head")
    docs = int(oneshot(sock, "SELECT 0") or 0)
    marks = []
    t_start = t_last = time.time()

    def phase(name):
        nonlocal t_last
        now = time.time(); marks.append((name, now - t_last)); print(f'PHASE {name} {now - t_last:.2f}', flush=True); t_last = now

    # BEGIN: leader takes the writer role (session advisory lock), commits the load row and the shadow set.
    L = Psql(sock)
    got = L.run(f"SELECT pg_try_advisory_lock({LOCKKEY})")
    if got != 't':
        sys.exit('busy: another writer holds the lock')
    base = int(L.run("SELECT last_value FROM truss.id_seq")) + 10
    L.run("BEGIN;")
    load_id = L.run("INSERT INTO bulk_scratch.bulk_load(state, leader_pid, shadow) VALUES ('staging', pg_backend_pid(), '%s') RETURNING id" % shadow)
    L.run(f"CREATE SCHEMA {shadow};")
    for s in pre:
        L.run(s)
    L.run("CREATE UNLOGGED TABLE bulk_scratch.stage_node (seq int, kind text, key_cells jsonb, vals jsonb);"
          "CREATE UNLOGGED TABLE bulk_scratch.stage_link (seq int, kind text, key_cell jsonb, src_key jsonb, tgt_key jsonb);")
    L.run(f"SELECT setval('truss.id_seq', {base} + 1000000);")
    L.run("COMMIT;")
    phase('begin_commit')

    # Publish transaction opens now: it owns the xid that the items carry.
    L.run("BEGIN;")
    xid = L.run("SELECT pg_current_xact_id()")
    phase('open_publish_txn')
    print(f'load_id={load_id} writer_xid={xid} idbase={base}')

    # STAGE: Go client reads the corpus from disk and COPYs it into the staging tables.
    out = subprocess.run([client, 'stage', '-dir', corpus, '-sock', sock, '-workers', str(N)], env=dict(os.environ, TRUSS_BATCH_SCALE='1'), capture_output=True, text=True)
    if out.returncode:
        sys.exit(out.stderr)
    print(out.stdout.strip())
    oneshot(sock, "CREATE INDEX ON bulk_scratch.stage_node (seq); CREATE INDEX ON bulk_scratch.stage_link (seq); ANALYZE bulk_scratch.stage_node; ANALYZE bulk_scratch.stage_link;")
    nd = int(oneshot(sock, "SELECT count(*) FROM bulk_scratch.stage_node WHERE kind='doc'"))
    nl = int(oneshot(sock, "SELECT count(*) FROM bulk_scratch.stage_link"))
    phase('stage_go_client')

    # NODES
    jobs = [(bulk_sql.NODE_WORK, dict(lo=nd * i // N + 1, hi=nd * (i + 1) // N, first=1 if i == 0 else 0, idbase=base, rev=rev, shadow=shadow, xid=f"'{xid}'")) for i in range(N)]
    outs = par(sock, [(j[0], {k: (v if k != 'xid' else v) for k, v in j[1].items()}) for j in jobs])
    assert all(o.endswith('invalid=0') for o in outs), outs
    phase('nodes_validate_write')
    # lookup index for link ends
    ddl = ' '.join(s for s in idx['graph_copy_item'] if 'graph_copy_item_pkey' in s)
    oneshot(sock, ddl + f' ANALYZE {shadow}.graph_copy_item;')
    phase('node_lookup_index')

    if os.environ.get('BULK_EXPLAIN_LINKS'):
        # Diagnostic for the N=4 link-phase anomaly: print the plan the link statement gets for each session's range.
        for n in (4, 8, 12):
            lo, hi = 1, nl // n
            plan = oneshot(sock, 'EXPLAIN ' + bulk_sql.LINK_WORK, lo=lo, hi=hi, idbase=base, rev=rev, shadow=shadow, xid=f"'{xid}'")
            print(f'--- PLAN for a range of {hi} of {nl} links (N={n}) ---')
            print('\n'.join(l for l in plan.split('\n') if re.search(r'Join|Loop|Hash|Scan|Sort|rows=', l))[:3500])
        sys.exit(0)
    # LINKS
    jobs = [(bulk_sql.LINK_WORK, dict(lo=nl * i // N + 1, hi=nl * (i + 1) // N, idbase=base, rev=rev, shadow=shadow, xid=f"'{xid}'")) for i in range(N)]
    outs = par(sock, jobs)
    assert all(o.endswith('invalid=0') for o in outs), outs
    phase('links_validate_write')

    # BUILD: remaining indexes and key constraints (one session per table), then foreign keys, triggers, ANALYZE.
    pm = "SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=2;"
    jobs = [(pm + st, {}) for t in bulk_sql.TABLES for st in idx[t] if not (t == 'graph_copy_item' and 'graph_copy_item_pkey' in st)]
    par(sock, jobs)
    phase('build_indexes')
    oneshot(sock, ' '.join(fks))
    phase('build_foreign_keys')
    oneshot(sock, ' '.join(trig))
    par(sock, [(f"ANALYZE {shadow}.{t};", {}) for t in bulk_sql.TABLES])
    phase('build_triggers_analyze')

    # VERIFY over object-id ranges.
    lo0, hi0 = base + 1, base + 101000 + nl
    jobs = [(bulk_sql.VERIFY, dict(lo=lo0 + (hi0 - lo0 + 1) * i // N, hi=lo0 + (hi0 - lo0 + 1) * (i + 1) // N - 1, rev=rev, shadow=shadow)) for i in range(N)]
    outs = par(sock, jobs)
    assert all('mismatches=0' in o for o in outs), outs
    phase('verify')
    expected = int(oneshot(sock, f"SELECT count(*) FROM {shadow}.graph_copy_item"))

    ctx = Ctx(); ctx.__dict__.update(L=L, sock=sock, shadow=shadow, xid=xid, load_id=load_id, expected=expected, t_start=t_start, t_last=t_last, marks=marks)
    if '--keep-open' in sys.argv:
        return ctx
    publish(ctx)
    return ctx


SWAP = """
DO $$ BEGIN IF EXISTS (SELECT 1 FROM truss.graph_copy_item) OR EXISTS (SELECT 1 FROM truss.object) THEN RAISE EXCEPTION 'live graph not empty'; END IF; END $$;
DROP TABLE truss.edge, truss.object_key_bucket, truss.key_bucket_guard, truss.graph_copy_item, truss.object CASCADE;
ALTER TABLE {s}.object SET SCHEMA truss; ALTER TABLE {s}.edge SET SCHEMA truss; ALTER TABLE {s}.object_key_bucket SET SCHEMA truss;
ALTER TABLE {s}.key_bucket_guard SET SCHEMA truss; ALTER TABLE {s}.graph_copy_item SET SCHEMA truss;
ALTER TABLE truss.edge_limit ADD CONSTRAINT edge_limit_edge_id_fkey FOREIGN KEY (edge_id) REFERENCES truss.edge(id) ON DELETE CASCADE;
ALTER TABLE truss.object_key_reservation_bucket ADD CONSTRAINT object_key_reservation_guard_fk FOREIGN KEY (namespace_sha256, key_sha256) REFERENCES truss.key_bucket_guard(namespace_sha256, key_sha256);
{recreate}
SELECT truss.runtime_graph_copy_begin();
SELECT truss.runtime_graph_copy_end();
DO $$ BEGIN IF (SELECT count(*) FROM truss.graph_copy_item WHERE xid = '{xid}'::xid8) <> {expected} THEN RAISE EXCEPTION 'item count by xid differs'; END IF; END $$;
UPDATE bulk_scratch.bulk_load SET state = 'published' WHERE id = {load_id};
"""

LOCK = """SAVEPOINT pub; SET LOCAL lock_timeout = '{lt}';
LOCK TABLE truss.object, truss.edge, truss.object_key_bucket, truss.key_bucket_guard, truss.graph_copy_item, truss.edge_limit, truss.object_key_reservation_bucket IN ACCESS EXCLUSIVE MODE;"""


def publish(ctx, lock_timeout='2s', attempts=1, pause=0.5):
    """The second, short transaction (already open since BEGIN, so it owns the writer xid). The table lock is taken inside a
    savepoint: a lock timeout rolls back to it and keeps the xid, so a retry writes nothing twice. Returns a dict, or None when
    every attempt timed out (the load stays staged; the caller may retry, wait or abandon)."""
    waited = 0.0
    for attempt in range(attempts):
        t = time.time()
        try:
            ctx.L.run(LOCK.format(lt=lock_timeout))
            waited += time.time() - t
            break
        except RuntimeError as e:
            waited += time.time() - t
            if 'lock timeout' not in str(e):
                raise
            ctx.L.run('ROLLBACK TO SAVEPOINT pub;')
            ctx.attempts = attempt + 1
            time.sleep(pause)
    else:
        return None
    t = time.time()
    before = ctx.L.run(bulk_sql.DEPENDENT_FUNCTIONS)
    ctx.L.run(SWAP.format(s=ctx.shadow, xid=ctx.xid, expected=ctx.expected, load_id=ctx.load_id, recreate=bulk_sql.recreate_statements(before)))
    after = ctx.L.run(bulk_sql.DEPENDENT_FUNCTIONS)
    if before != after:
        import difflib
        d = [l for l in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm='', n=0)][:8]
        raise AssertionError('recreated functions differ from the originals: ' + ' | '.join(x[:300] for x in d))
    swap = time.time() - t
    t = time.time()
    ctx.L.run("COMMIT;")
    commit = time.time() - t
    ctx.L.run(f"SELECT pg_advisory_unlock({LOCKKEY});")
    print(f'PHASE publish_lock_wait {waited:.2f}')
    print(f'PHASE publish_swap_and_recreate {swap:.2f} (functions recreated: {before.count(chr(10)) + 1}, identical after: yes)')
    print(f'PHASE publish_commit {commit:.2f}')
    print(f'TOTAL {time.time() - ctx.t_start:.2f}')
    return dict(lock_wait=waited, swap=swap, commit=commit)


if __name__ == '__main__':
    main()
