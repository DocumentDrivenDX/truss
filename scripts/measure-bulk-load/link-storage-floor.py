#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""Replay a loaded 400,498-record scratch graph over STDIN, then build its indexes.

Usage: link-storage-floor.py SOCKET_DIR [--runs 3]
Uses the same TRUSS_PG_* settings as bulk-e3.py. Exports one format at a time
under TMPDIR. The replay schema and exports are temporary.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import bulk_sql

spec = importlib.util.spec_from_file_location("e2", Path(__file__).with_name("bulk-e2e2.py"))
e2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e2)

SHARDS = 8
EXPECTED = dict.fromkeys(bulk_sql.TABLES, 400_498)
EXPECTED["edge"] = 299_998
INDEX_SETTINGS = "SET maintenance_work_mem='1GB'; SET max_parallel_maintenance_workers=2;"


def table_counts(sock, schema):
    selects = [f"(SELECT count(*) FROM {schema}.{table})" for table in EXPECTED]
    return dict(zip(EXPECTED, map(int, e2.oneshot(sock, "SELECT " + ", ".join(selects)).split("|"))))


def export(sock, fmt, folder):
    jobs = {table: [] for table in EXPECTED}
    for table in EXPECTED:
        rel = f"truss.{table}"
        columns, blocks = e2.oneshot(sock, f"""
            SELECT string_agg(quote_ident(attname), ',' ORDER BY attnum),
              pg_relation_size('{rel}') / current_setting('block_size')::integer
            FROM pg_attribute WHERE attrelid='{rel}'::regclass
              AND attnum > 0 AND NOT attisdropped AND attgenerated=''
        """).split("|")
        blocks = int(blocks)
        for shard in range(SHARDS):
            low, high = blocks * shard // SHARDS, blocks * (shard + 1) // SHARDS
            path = folder / f"{table}.{shard}"
            e2.oneshot(sock, rf"\copy (SELECT {columns} FROM {rel} WHERE ctid >= '({low},0)'::tid AND ctid < '({high},0)'::tid) TO '{path}' WITH (FORMAT {fmt})")
            jobs[table].append(f"({columns}) FROM '{path}' WITH (FORMAT {fmt})")
    print(f"{fmt} wire_bytes={sum(p.stat().st_size for p in folder.iterdir())}", flush=True)
    return jobs


def replay(sock, schema, files, sessions, indexes):
    e2.oneshot(sock, f"CREATE SCHEMA {schema}; " + " ".join(
        f"CREATE TABLE {schema}.{t} (LIKE truss.{t} INCLUDING GENERATED INCLUDING CONSTRAINTS INCLUDING DEFAULTS);"
        for t in EXPECTED
    ))
    try:
        streams = [e2.Psql(sock) for _ in range(sessions)]
        try:
            for stream in streams:
                stream.run("BEGIN;")

            def copy(shard):
                sql = "\n".join(rf"\copy {schema}.{table} {files[table][i]}"
                                for table in EXPECTED for i in range(shard, SHARDS, sessions))
                streams[shard].run(f"{sql}\nCOMMIT;")

            start = monotonic()
            with ThreadPoolExecutor(sessions) as pool:
                list(pool.map(copy, range(sessions)))
            copied = monotonic()
        finally:
            for stream in streams:
                stream.close()
        e2.par(sock, [(INDEX_SETTINGS + statement, {}) for statement in indexes])
        indexed = monotonic()
        if table_counts(sock, schema) != EXPECTED:
            raise RuntimeError("replay table counts differ")
        return copied - start, indexed - copied
    finally:
        e2.oneshot(sock, f"DROP SCHEMA {schema} CASCADE;")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("socket", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if not args.socket.is_dir() or args.runs < 1:
        parser.error("expected a Unix socket directory and a positive run count")
    sock = str(args.socket.resolve())
    if table_counts(sock, "truss") != EXPECTED:
        parser.error("expected the 400,498-record link corpus in the scratch store")
    schema = f"bulk_floor_{uuid4().hex}"
    post = bulk_sql.to_shadow(e2.capture_layout(sock)["post-data"], schema)
    index_map, _, _ = bulk_sql.classify(bulk_sql.statements(post))
    indexes = [sql for table in EXPECTED for sql in index_map[table]]
    print(f"indexes={len(indexes)}", flush=True)
    for fmt in ("binary", "text"):
        with TemporaryDirectory(prefix="truss-link-floor-") as temp:
            files = export(sock, fmt, Path(temp))
            for run in range(args.runs):
                for sessions in ((1, 8) if run % 2 == 0 else (8, 1)):
                    copy, build = replay(sock, schema, files, sessions, indexes)
                    print(f"{fmt} run={run+1} sessions={sessions} copy_commit={copy:.2f} "
                          f"indexes={build:.2f} sum={copy+build:.2f}", flush=True)


if __name__ == "__main__":
    main()
