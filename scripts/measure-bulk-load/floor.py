#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Measure the COPY floor for a bulk load into the real copy-store tables.

Measurement tool, not shipped. It needs a private PostgreSQL on a Unix socket
(never TCP) that already has a `floor` database, and four binary COPY files
exported from a store loaded through ApplyBatch with invented documents
(see README.md in this directory). It never touches the `truss` schema.

usage: floor.py SOCKET_DIR DATA_DIR SCENARIO [SCENARIO ...]
scenarios: copy_only idx_first idx_after_logged idx_after_unlogged parallel4
Output: one `STEP name seconds` line per step, and `TOTAL seconds`.
"""
import shutil, subprocess, sys, time, os, textwrap

sock, data = (sys.argv[1], sys.argv[2]) if len(sys.argv) > 2 else ('', '')
PG_BIN = os.environ.get('TRUSS_PG_BIN') or (os.path.dirname(shutil.which('psql') or 'psql') + '/')   # directory of psql
PG_USER = os.environ.get('TRUSS_PG_USER', 'truss_local_admin')
PG_DB = os.environ.get('TRUSS_PG_DB', 'truss_local')
PSQL = [PG_BIN + 'psql', '-h', sock, '-U', PG_USER, '-d', 'floor', '-X', '-Atq', '-v', 'ON_ERROR_STOP=1']

TABLES = {
 'object': """CREATE {u}TABLE {s}.object (id bigint NOT NULL, type_id int NOT NULL, props jsonb NOT NULL DEFAULT '{{}}',
   retained jsonb, root_id bigint, root_type int, rev int NOT NULL, ver bigint NOT NULL,
   created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL)""",
 'guard': """CREATE {u}TABLE {s}.key_bucket_guard (namespace_sha256 bytea NOT NULL, key_sha256 bytea NOT NULL, generation bigint NOT NULL)""",
 'bucket': """CREATE {u}TABLE {s}.object_key_bucket (storage_row_id bigint NOT NULL, type_id int NOT NULL, key_num smallint NOT NULL,
   object_id bigint NOT NULL, namespace_bytes bytea NOT NULL, key_bytes bytea NOT NULL, original_context_bytes bytea NOT NULL,
   namespace_sha256 bytea GENERATED ALWAYS AS (pg_catalog.sha256(namespace_bytes)) STORED,
   key_sha256 bytea GENERATED ALWAYS AS (pg_catalog.sha256(key_bytes)) STORED)""",
 'item': """CREATE {u}TABLE {s}.graph_copy_item (kind text NOT NULL, type_id int NOT NULL,
   key_sha256 bytea GENERATED ALWAYS AS (sha256(key_bytes)) STORED, key_bytes bytea NOT NULL, live boolean NOT NULL,
   object_id bigint, edge_id bigint, version bigint NOT NULL, xid xid8 NOT NULL, item text NOT NULL)""",
}
COPY = {
 'object': ("{s}.object(id,type_id,props,retained,root_id,root_type,rev,ver,created_at,updated_at)", 'object.bin'),
 'guard': ("{s}.key_bucket_guard(namespace_sha256,key_sha256,generation)", 'guard.bin'),
 'bucket': ("{s}.object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)", 'bucket.bin'),
 'item': ("{s}.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)", 'item.bin'),
}
# The twelve indexes and unique constraints of the real tables, plus the CHECKs.
INDEXES = {
 'object': ["ALTER TABLE {s}.object ADD CONSTRAINT object_pkey PRIMARY KEY (id, type_id)",
            "CREATE INDEX object_type_id ON {s}.object (type_id, id)",
            "CREATE INDEX object_root ON {s}.object (root_id, root_type) WHERE root_id IS NOT NULL",
            "CREATE INDEX object_query_cells_gin ON {s}.object USING gin (props jsonb_path_ops) WITH (fastupdate=off)"],
 'guard': ["ALTER TABLE {s}.key_bucket_guard ADD CONSTRAINT key_bucket_guard_pkey PRIMARY KEY (namespace_sha256, key_sha256)"],
 'bucket': ["ALTER TABLE {s}.object_key_bucket ADD CONSTRAINT object_key_bucket_pkey PRIMARY KEY (storage_row_id)",
            "ALTER TABLE {s}.object_key_bucket ADD CONSTRAINT one_per_object UNIQUE (object_id, type_id, key_num)",
            "CREATE INDEX object_key_bucket_route ON {s}.object_key_bucket (namespace_sha256, key_sha256, storage_row_id)",
            "CREATE UNIQUE INDEX object_key_query_string_order ON {s}.object_key_bucket (type_id, key_num, truss.runtime_query_single_string_key(key_bytes) COLLATE \"C\") WHERE truss.runtime_query_single_string_key(key_bytes) IS NOT NULL",
            "CREATE INDEX object_key_query_string_exception ON {s}.object_key_bucket (type_id, key_num) WHERE truss.runtime_query_single_string_key(key_bytes) IS NULL"],
 'item': ["ALTER TABLE {s}.graph_copy_item ADD CONSTRAINT graph_copy_item_pkey PRIMARY KEY (kind, type_id, key_sha256)",
          "CREATE INDEX graph_copy_item_xid ON {s}.graph_copy_item (xid)"],
}
FKS = ["ALTER TABLE {s}.object_key_bucket ADD CONSTRAINT b_obj FOREIGN KEY (object_id, type_id) REFERENCES {s}.object (id, type_id) ON DELETE CASCADE",
       "ALTER TABLE {s}.object_key_bucket ADD CONSTRAINT b_guard FOREIGN KEY (namespace_sha256, key_sha256) REFERENCES {s}.key_bucket_guard (namespace_sha256, key_sha256)"]

def step(name):
    return f"SELECT 'STEP {name} ' || round(extract(epoch FROM clock_timestamp() - :'t0')::numeric, 2);\nSELECT clock_timestamp() AS t0 \\gset\n"

def script(s, unlogged, indexes_first, extra_set=os.environ.get('FLOOR_SET', ''), build=True):
    u = 'UNLOGGED ' if unlogged else ''
    out = ["SELECT clock_timestamp() AS t0 \\gset", "SELECT clock_timestamp() AS tstart \\gset", "BEGIN;", extra_set,
           f"DROP SCHEMA IF EXISTS {s} CASCADE; CREATE SCHEMA {s};"]
    for k in TABLES:
        out.append(TABLES[k].format(u=u, s=s) + ";")
    if os.environ.get('FLOOR_POST_CREATE'):
        out.append(os.environ['FLOOR_POST_CREATE'].format(s=s))
    if indexes_first:
        for k in TABLES:
            for d in INDEXES[k]:
                out.append(d.format(s=s) + ";")
        out.append(step('create_tables_and_indexes'))
    else:
        out.append(step('create_tables'))
    for k in ['object', 'guard', 'bucket', 'item']:
        t, f = COPY[k]
        out.append(f"COPY {t.format(s=s)} FROM '{data}/{f}' (FORMAT binary);")
        out.append(step('copy_' + k))
    if not indexes_first and build:
        for k in ['object', 'guard', 'bucket', 'item']:
            for d in INDEXES[k]:
                out.append(d.format(s=s) + ";")
            out.append(step('index_' + k))
    if build:
        for d in FKS:
            out.append(d.format(s=s) + ";")
        out.append(step('fk_validate'))
    out += ["COMMIT;", step('commit'), "SELECT 'TOTAL ' || round(extract(epoch FROM clock_timestamp() - :'tstart')::numeric, 2);"]
    return "\n".join(out)

def run_sql(sql):
    t = time.time()
    p = subprocess.run(PSQL, input=sql, capture_output=True, text=True)
    if p.returncode:
        sys.exit(p.stderr)
    return p.stdout, time.time() - t

def parallel4(s):
    """Four sessions, one per table, each its own transaction (not one atomic unit)."""
    t0 = time.time()
    run_sql(f"DROP SCHEMA IF EXISTS {s} CASCADE; CREATE SCHEMA {s};")
    procs = []
    for k in ['object', 'guard', 'bucket', 'item']:
        sql = "\n".join(["SELECT clock_timestamp() AS t0 \\gset", "BEGIN;", TABLES[k].format(u='', s=s) + ";",
            f"COPY {COPY[k][0].format(s=s)} FROM '{data}/{COPY[k][1]}' (FORMAT binary);", step('copy_' + k)] +
            [d.format(s=s) + ";" for d in INDEXES[k]] + [step('index_' + k), "COMMIT;", step('commit')])
        procs.append((k, subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True), sql))
    for k, p, sql in procs:
        p.stdin.write(sql); p.stdin.close()
    for k, p, sql in procs:
        out = p.stdout.read(); err = p.stderr.read(); p.wait()
        if p.returncode: sys.exit(err)
        print(k, out.replace("\n", " | "))
    print(f"TOTAL_parallel_wall {time.time()-t0:.2f}")

def parallel_split(s, parts=4):
    """Each big table loaded by `parts` sessions (own files), small tables by one session each; indexes
    built afterwards with parallel workers. Each session commits on its own: the tables are shadow
    tables nobody reads until a publish step, so this is not one atomic unit."""
    t0 = time.time()
    run_sql(f"DROP SCHEMA IF EXISTS {s} CASCADE; CREATE SCHEMA {s};" + ";".join(TABLES[k].format(u='', s=s) for k in TABLES) + ";")
    jobs = []
    for k in ['object', 'item']:
        for j in range(parts):
            f = COPY[k][1].replace('.bin', f'.{j}.bin')
            jobs.append((f'{k}{j}', f"COPY {COPY[k][0].format(s=s)} FROM '{data}/{f}' (FORMAT binary);"))
    for k in ['guard', 'bucket']:
        jobs.append((k, f"COPY {COPY[k][0].format(s=s)} FROM '{data}/{COPY[k][1]}' (FORMAT binary);"))
    procs = [(n, subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True), q) for n, q in jobs]
    for n, p, q in procs:
        p.stdin.write("SET max_parallel_maintenance_workers=8; " + q); p.stdin.close()
    for n, p, q in procs:
        p.stdout.read(); err = p.stderr.read(); p.wait()
        if p.returncode: sys.exit(err)
    t1 = time.time()
    print(f"copy_wall {t1-t0:.2f}")
    idx = [d.format(s=s) for k in TABLES for d in INDEXES[k]] + [d.format(s=s) for d in FKS]
    # one session per table builds that table's indexes; FKs after.
    procs = []
    for k in ['object', 'guard', 'bucket', 'item']:
        procs.append(subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        procs[-1].stdin.write("SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=4;" + ";".join(d.format(s=s) for d in INDEXES[k]) + ";"); procs[-1].stdin.close()
    for p in procs:
        p.stdout.read(); err = p.stderr.read(); p.wait()
        if p.returncode: sys.exit(err)
    t2 = time.time()
    print(f"index_wall {t2-t1:.2f}")
    run_sql(";".join(d.format(s=s) for d in FKS) + ";")
    print(f"fk_wall {time.time()-t2:.2f}")
    print(f"TOTAL_split{parts} {time.time()-t0:.2f}")

def main():
    for sc in sys.argv[3:]:
        print('==', sc, flush=True)
        s = 'sc_' + sc
        if sc == 'copy_only':
            out, w = run_sql(script(s, False, False, build=False))
        elif sc == 'idx_first':
            out, w = run_sql(script(s, False, True))
        elif sc == 'idx_after_logged':
            out, w = run_sql(script(s, False, False))
        elif sc == 'idx_after_unlogged':
            out, w = run_sql(script(s, True, False))
        elif sc == 'parallel4':
            parallel4(s); continue
        elif sc == 'parallel_split':
            parallel_split(s); continue
        else:
            sys.exit('unknown ' + sc)
        print(out, 'wall', round(w, 2))


if __name__ == '__main__':
    main()
