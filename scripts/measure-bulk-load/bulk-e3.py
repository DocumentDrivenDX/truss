#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""App-side pipeline: validate, derive keys and render rows in the loader (Rust, UMF native library) and let
PostgreSQL only store: COPY of ready rows, index build, constraint checks, optional full verify, publish.
Needs an emptied scratch store (empty-store.sql).

usage: bulk-e3.py SOCKET_DIR CORPUS_DIR N UMF_REPO UMF_DOC LOADER_BIN [--verify full|none] [--novalidate] [--keep-rows]
                  [--live [--copy-sessions S]] [--single-txn] [--stdin] [--pipeline] [--keep-rows]

--live is the simplest variant: no shadow set and no table swap. The writer role is the same session advisory lock; the
guard triggers are disabled and the indexes and constraints dropped on the (empty) live tables, the rows are COPYed into them
by S committed sessions, the indexes and constraints are rebuilt, the triggers restored, and the open transaction that owns the
xid commits. A failure before the final commit leaves rows in the live tables: the empty graph is truncated again.

--single-txn uses one writer transaction and leaves the guard triggers enabled. Full verification
is opt-in for this mode and uses the owner connection.
"""
import importlib.util, json, os, re, shutil, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bulk_sql
spec = importlib.util.spec_from_file_location('e2', os.path.join(HERE, 'bulk-e2e2.py'))
e2 = importlib.util.module_from_spec(spec); spec.loader.exec_module(e2)

CTX_SQL = r"""
SELECT jsonb_build_object(
 'idbase', :base, 'rev', (SELECT rev FROM truss.schema_head), 'ts', to_char(now(), 'YYYY-MM-DD HH24:MI:SS.US+00'),
 'types', (SELECT jsonb_object_agg(t.element, jsonb_build_object('type_id', t.type_id, 'key_num', k.key_num, 'doc', t.document_id, 'module', t.module,
     'ns', encode(truss.runtime_graph_copy_key_namespace(t.type_id, k.key_num), 'hex'), 'key_props', to_jsonb(k.prop_ids),
     'props', (SELECT jsonb_object_agg(p.name, p.prop_id) FROM truss.prop_def p WHERE p.type_id = t.type_id AND p.retired_rev IS NULL)))
   FROM truss.type_def t JOIN truss.key_def k ON k.type_id = t.type_id AND k.is_primary AND k.retired_rev IS NULL WHERE t.retired_rev IS NULL),
 'rels', (SELECT jsonb_object_agg(rd.rel_id, jsonb_build_object('rel_type', rd.rel_type_id, 'assoc', rd.assoc_type_id, 'key_num', k.key_num, 'doc', rd.document_id, 'module', rd.module,
     'ns', encode(truss.runtime_graph_copy_key_namespace(rd.assoc_type_id, k.key_num), 'hex'), 'key_prop', k.prop_ids[1],
     'src', (SELECT t.element FROM truss.rel_endpoint e JOIN truss.type_def t ON t.type_id = e.source_type WHERE e.rel_type_id = rd.rel_type_id),
     'tgt', (SELECT t.element FROM truss.rel_endpoint e JOIN truss.type_def t ON t.type_id = e.target_type WHERE e.rel_type_id = rd.rel_type_id)))
   FROM truss.rel_def rd JOIN truss.key_def k ON k.type_id = rd.assoc_type_id AND k.is_primary AND k.retired_rev IS NULL WHERE rd.retired_rev IS NULL))
"""

COPY = {'object': 'object(id,type_id,props,retained,root_id,root_type,rev,ver,created_at,updated_at)',
        'guard': 'key_bucket_guard(namespace_sha256,key_sha256,generation)',
        'bucket': 'object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)',
        'edge': 'edge(id,rel_type_id,source_id,source_type,target_id,target_type,order_key,rev)',
        'item': 'graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)'}


def main():
    sock, corpus, N, repo, umfdoc, loader = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5], sys.argv[6]
    args = sys.argv[7:]
    single = '--single-txn' in args
    verify = args[args.index('--verify') + 1] if '--verify' in args else ('none' if single else 'full')
    live = '--live' in args or single
    S = int(args[args.index('--copy-sessions') + 1]) if '--copy-sessions' in args else N
    shadow = 'truss' if live else 'bulk_shadow'
    rows_dir = os.environ.get('BULK_ROWS_DIR', '/tmp/bulk-rows')
    layout = e2.capture_layout(sock)  # untimed
    pre = [] if live else bulk_sql.statements(bulk_sql.to_shadow(layout['pre-data'], shadow))
    idx, fks, trig = bulk_sql.classify(bulk_sql.statements(bulk_sql.to_shadow(layout['post-data'], shadow) if not live else layout['post-data']))
    if not single:
        e2.oneshot(sock, "CREATE SCHEMA IF NOT EXISTS bulk_scratch; " + ("" if live else "DROP SCHEMA IF EXISTS %s CASCADE;" % shadow) +
                   "CREATE TABLE IF NOT EXISTS bulk_scratch.bulk_load(id bigserial PRIMARY KEY, state text NOT NULL, leader_pid int, started timestamptz DEFAULT now(), shadow text, writer_xid xid8);")
    shutil.rmtree(rows_dir, ignore_errors=True)
    marks = []
    t_start = t_last = time.time()

    def phase(name):
        nonlocal t_last
        now = time.time(); marks.append((name, now - t_last)); print(f'PHASE {name} {now - t_last:.2f}', flush=True); t_last = now

    L = e2.Psql(sock)
    load_id = None
    if single:
        L.run("BEGIN;")
        if L.run(f"SELECT pg_try_advisory_xact_lock({e2.LOCKKEY})") != 't':
            sys.exit('busy: another writer holds the lock')
        tables = bulk_sql.TABLES + ['object_key_reservation_bucket']
        occupied = ' OR '.join(f'EXISTS (SELECT 1 FROM truss.{table})' for table in tables)
        if L.run(f"SELECT {occupied}") == 't':
            sys.exit('BULK_GRAPH_NOT_EMPTY: the scratch graph or its reservations are nonempty')
        base = int(L.run("SELECT last_value FROM truss.id_seq")) + 10
        # Reserve the benchmark's explicit ID range transactionally.
        L.run(f"ALTER SEQUENCE truss.id_seq RESTART WITH {base + 1000001};")
    else:
        if L.run(f"SELECT pg_try_advisory_lock({e2.LOCKKEY})") != 't':
            sys.exit('busy: another writer holds the lock')
        base = int(L.run("SELECT last_value FROM truss.id_seq")) + 10
        L.run("BEGIN;")
        load_id = L.run("INSERT INTO bulk_scratch.bulk_load(state, leader_pid, shadow) VALUES ('staging', pg_backend_pid(), '%s') RETURNING id" % shadow)
        if not live:
            L.run(f"CREATE SCHEMA {shadow};")
        for st in pre:
            L.run(st)
        L.run(f"SELECT setval('truss.id_seq', {base} + 1000000);")
        L.run("COMMIT;")
        phase('begin_commit')
        L.run("BEGIN;")
    xid = L.run("SELECT pg_current_xact_id()")
    phase('open_publish_txn')
    read_sql = L.run if single else lambda sql, **params: e2.oneshot(sock, sql, **params)

    # catalog context (a real loader reads it once from the installed catalog)
    os.makedirs(rows_dir, exist_ok=True)
    ctxfile = os.path.join(rows_dir, 'context.json')
    read_context = read_sql(CTX_SQL, base=base)
    open(ctxfile, 'w').write(read_context)
    rev = json.loads(read_context)['rev']
    phase('catalog_context')

    if live:
        # Prepare the empty live tables: record and disable the guard triggers, drop constraints and indexes.
        names = ' ,'.join(f"'truss.{t}'::regclass" for t in bulk_sql.TABLES + ['object_key_reservation_bucket'])
        triggers = f"FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN ({names})"
        assert read_sql(f"SELECT count(*) {triggers} AND tgenabled='D'") == '0', 'triggers already disabled: restore the scratch store'
        if not single:
            e2.oneshot(sock, f"DROP TABLE IF EXISTS bulk_scratch.trg; CREATE TABLE bulk_scratch.trg AS SELECT tgrelid::regclass::text AS rel, tgname, tgenabled {triggers};")
        drops = []
        for st in fks + [x for t in bulk_sql.TABLES for x in idx[t]]:
            m = re.search(r'ALTER TABLE (?:ONLY )?(\w+\.\w+)\s+ADD CONSTRAINT (\w+)', st)
            if m:
                drops.append((0 if 'FOREIGN KEY' in st else 1, f"ALTER TABLE {m.group(1)} DROP CONSTRAINT {m.group(2)} CASCADE;"))
            else:
                m = re.search(r'CREATE (?:UNIQUE )?INDEX (\w+) ON', st)
                drops.append((2, f"DROP INDEX truss.{m.group(1)};"))
        if single:
            # one transaction, one connection, guard triggers stay enabled: the guard accepts only the writer's own xid.
            L.run("SELECT truss.runtime_graph_copy_begin();")
            L.run(' '.join(d for _, d in sorted(drops)))
        else:
            e2.oneshot(sock, "SELECT format('ALTER TABLE %s DISABLE TRIGGER %I', rel, tgname) FROM bulk_scratch.trg \\gexec\n" + ' '.join(d for _, d in sorted(drops)))
        phase('live_prepare')

    # LOADER: validate, derive keys, render, write COPY files
    cmd = [loader, repo, umfdoc, corpus, str(N), '500', 'rows', ctxfile, rows_dir, xid] + (['novalidate'] if '--novalidate' in args else [])
    def copy_sql(c):
        # --stdin: psql's \\copy sends the file over the connection (COPY FROM STDIN), as a host-supplied connection must;
        # default: server-side COPY FROM 'file' (needs superuser or pg_read_server_files and a shared filesystem).
        if '--stdin' in args:
            return '\n'.join(f"\\copy {shadow}.{COPY[t]} FROM '{rows_dir}/{t}.{c}'" for t in COPY)
        return ' '.join(f"COPY {shadow}.{COPY[t]} FROM '{rows_dir}/{t}.{c}';" for t in COPY)
    if '--pipeline' in args:
        # COPY sessions consume finished chunk files while the loader is still producing the next ones.
        import queue, threading
        q, errs = queue.Queue(), []
        sessions = [L] if single else [e2.Psql(sock) for _ in range(S)]
        def worker(sess):
            while True:
                c = q.get()
                if c is None:
                    return
                try:
                    sess.run(copy_sql(c))
                except Exception as ex:
                    errs.append(ex)
        ths = [threading.Thread(target=worker, args=(x,)) for x in sessions]
        [t.start() for t in ths]
        pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env=dict(os.environ, UMF_CHUNK=os.environ.get('UMF_CHUNK', '20000')))
        for line in pr.stdout:
            if line.startswith('CHUNK '):
                q.put(line.split()[1])
            elif line.startswith('ROWS'):
                print(line.strip())
        pr.wait()
        [q.put(None) for _ in ths]; [t.join() for t in ths]; [x.close() for x in sessions if x is not L]
        if pr.returncode or errs:
            sys.exit('loader or copy failed: %s' % (errs[:1],))
        phase('loader_and_copy_pipelined')
    else:
        out = subprocess.run(cmd, capture_output=True, text=True)
        if out.returncode:
            sys.exit(out.stderr)
        print(out.stdout.strip().splitlines()[-1])
        phase('loader_validate_render')
        if single:
            for i in range(N):
                L.run(copy_sql(f'{i}.0'))
        else:
            jobs = []
            for k in range(S):
                sql = ' '.join(f"COPY {shadow}.{COPY[t]} FROM '{rows_dir}/{t}.{i}.0';" for i in range(k, N, S) for t in COPY)
                jobs.append((sql, {}))
            e2.par(sock, jobs)
        phase('copy')

    pm = "SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=2;"
    par_jobs = [(pm + st, {}) for t in bulk_sql.TABLES for st in idx[t]]
    if single:
        L.run("SET CONSTRAINTS ALL IMMEDIATE;")   # fire the deferred commit checks now: CREATE INDEX refuses pending trigger events
        phase('deferred_checks')
        L.run("SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=8;")
        for j in par_jobs: L.run(j[0][len(pm):])
    elif '--serial-build' in args:
        e2.oneshot(sock, pm + ' '.join(st for _, st in [(0, j[0][len(pm):]) for j in par_jobs]))
    else:
        e2.par(sock, par_jobs)
    phase('build_indexes')
    (L.run if single else (lambda q: e2.oneshot(sock, q)))(' '.join(fks))
    phase('build_foreign_keys')
    if live:
        (L.run if single else (lambda q: e2.oneshot(sock, q)))("ALTER TABLE truss.edge_limit ADD CONSTRAINT edge_limit_edge_id_fkey FOREIGN KEY (edge_id) REFERENCES truss.edge(id) ON DELETE CASCADE;"
                   "ALTER TABLE truss.object_key_reservation_bucket ADD CONSTRAINT object_key_reservation_guard_fk FOREIGN KEY (namespace_sha256, key_sha256) REFERENCES truss.key_bucket_guard(namespace_sha256, key_sha256);")
        if not single:
            # Psql.run appends a semicolon, which would turn a trailing \gexec into an invalid meta-command.
            restore = e2.oneshot(sock, """
                SELECT format('ALTER TABLE %s %s TRIGGER %I;', rel,
                    CASE tgenabled WHEN 'A' THEN 'ENABLE ALWAYS'
                                   WHEN 'R' THEN 'ENABLE REPLICA'
                                   WHEN 'D' THEN 'DISABLE'
                                   ELSE 'ENABLE' END,
                    tgname)
                FROM bulk_scratch.trg
            """)
            e2.oneshot(sock, restore)
    else:
        e2.oneshot(sock, ' '.join(trig))
    if single:
        L.run(' '.join(f"ANALYZE {shadow}.{t};" for t in bulk_sql.TABLES))   # other sessions would wait for the open transaction's locks
    else:
        e2.par(sock, [(f"ANALYZE {shadow}.{t};", {}) for t in bulk_sql.TABLES])
    phase('build_triggers_analyze')

    expected = int(read_sql(f"SELECT count(*) FROM {shadow}.graph_copy_item"))
    if verify == 'full':
        lo0 = base + 1
        hi0 = int(read_sql(f"SELECT coalesce(max(id), {base}) FROM {shadow}.object"))
        workers = 1 if single else N
        jobs = [(bulk_sql.VERIFY, dict(lo=lo0 + (hi0 - lo0 + 1) * i // workers, hi=lo0 + (hi0 - lo0 + 1) * (i + 1) // workers - 1, rev=rev, shadow=shadow)) for i in range(workers)]
        outs = [L.run(sql, **params) for sql, params in jobs] if single else e2.par(sock, jobs)
        assert all('mismatches=0' in o for o in outs), outs
        phase('verify_full')
    else:
        phase('verify_skipped')
    if '--keep-rows' not in args:
        shutil.rmtree(rows_dir, ignore_errors=True)
    ctx = e2.Ctx(); ctx.__dict__.update(L=L, sock=sock, shadow=shadow, xid=xid, load_id=load_id, expected=expected, t_start=t_start, t_last=t_last, marks=marks)
    if '--keep-open' in args:
        return ctx
    if live:
        t = time.time()
        L.run("SELECT truss.runtime_graph_copy_end();" if single else "SELECT truss.runtime_graph_copy_begin(); SELECT truss.runtime_graph_copy_end();")
        if not single:
            L.run(f"UPDATE bulk_scratch.bulk_load SET state = 'published' WHERE id = {load_id};")
        L.run("COMMIT;")
        if single:
            L.close()
        else:
            L.run(f"SELECT pg_advisory_unlock({e2.LOCKKEY});")
        print(f'PHASE publish_commit {time.time() - t:.2f}')
        print(f'TOTAL {time.time() - t_start:.2f}')
        return ctx
    e2.publish(ctx)
    return ctx


if __name__ == '__main__':
    main()
