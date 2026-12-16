# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice H1: the single-transaction load driver against an installed copy store,
with invented rows only. Locks, refuses non-empty graphs and mid-stream refusals,
commits a small graph with its indexes and constraints restored."""
from hashlib import sha256

import psycopg
import pytest

from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_driver import (WRITER_LOCK_KEY, LoadReport, load_single_transaction)
from test_graph_copy_store_native import database, install_copy_store, postgres  # noqa: F401  (pytest fixtures)

NS_BYTES = bytes.fromhex('aa' * 32)
KEY_BYTES = bytes.fromhex('bb' * 32)
CREATED = '2026-02-01T00:00:00Z'


def _bytea(raw: bytes) -> str:
    return '\\\\x' + raw.hex()  # COPY text unescapes \\x to the bytea hex marker


def object_line(object_id: int, type_id: int, rev: int, title: str) -> str:
    return (f'{object_id}\t{type_id}\t{{"title": "{title}"}}\t\\N\t\\N\t\\N\t{rev}\t1\t'
            f'{CREATED}\t{CREATED}\n')


def segments_for(database, xid):
    """One invented graph: two documents, one link between them, one keyed bucket."""
    type_id = database.execute("SELECT type_id FROM truss.type_def WHERE element='Document'").fetchone()[0]
    rev = database.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    key_num = database.execute('SELECT min(key_num) FROM truss.key_def WHERE type_id=%s', (type_id,)).fetchone()[0]
    rel_type_id = database.execute("SELECT rel_type_id FROM truss.rel_def WHERE rel_id='links'").fetchone()[0]
    guard_ns, guard_key = sha256(NS_BYTES).hexdigest(), sha256(KEY_BYTES).hexdigest()
    return [
        ('object', [object_line(900001, type_id, rev, 'first'), object_line(900002, type_id, rev, 'second')]),
        ('key_bucket_guard', [f'{_bytea(bytes.fromhex(guard_ns))}\t{_bytea(bytes.fromhex(guard_key))}\t0\n']),
        ('object_key_bucket', [f'920001\t{type_id}\t{key_num}\t900001\t{_bytea(NS_BYTES)}\t'
                               f'{_bytea(KEY_BYTES)}\t{_bytea(b"{\"project\": \"scope\"}")}\n']),
        ('graph_copy_item', [f'node\t{type_id}\t{_bytea(KEY_BYTES)}\tt\t900001\t\\N\t1\t{xid}\t'
                             '{"node": {"type": ["docs", "docs", "Document"], "key": ["d-1"]}}\n']),
        ('edge', [f'910001\t{rel_type_id}\t900001\t{type_id}\t900002\t{type_id}\to-1\t{rev}\n']),
    ]


def surface_shape(connection):
    written = "('truss.object','truss.edge','truss.key_bucket_guard','truss.object_key_bucket','truss.graph_copy_item')"
    indexes = {row[0] for row in connection.execute(
        'SELECT c.relname FROM pg_class c JOIN pg_index i ON i.indexrelid=c.oid '
        'JOIN pg_namespace n ON n.oid=c.relnamespace '
        f'WHERE n.nspname=$$truss$$ AND i.indrelid::regclass::text IN {written}').fetchall()}
    constraints = {tuple(row) for row in connection.execute(
        'SELECT c.conrelid::regclass::text, c.conname, c.contype FROM pg_constraint c '
        f'WHERE c.contype IN ($$p$$,$$u$$,$$f$$) AND (c.conrelid::regclass::text IN {written} '
        f'OR c.confrelid::regclass::text IN {written})').fetchall()}
    return indexes, constraints


def test_single_transaction_load_commits_the_graph_with_its_surface_restored(database):
    install_copy_store(database)
    before = surface_shape(database)
    report = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert isinstance(report, LoadReport) and report.receipts['object'].rows == 2
    assert database.execute('SELECT props->\'title\' FROM truss.object ORDER BY id').fetchall() \
        == [('first',), ('second',)]
    counts = {table: database.execute(f'SELECT count(*) FROM truss.{table}').fetchone()[0]
              for table in ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')}
    assert counts == {'object': 2, 'edge': 1, 'key_bucket_guard': 1, 'object_key_bucket': 1, 'graph_copy_item': 1}
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item WHERE xid=%s::xid8', (report.xid,)).fetchone() == (1,)
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before  # every dropped index and constraint came back


def test_a_non_empty_graph_refuses_before_any_streaming(database):
    install_copy_store(database)
    first = load_single_transaction(database, lambda xid: segments_for(database, xid))
    assert first.receipts['edge'].rows == 1
    called = []

    def refused_loader(xid):
        called.append(xid)
        raise AssertionError('the loader must not run on a non-empty graph')

    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, refused_loader)
    assert caught.value.reason == 'BULK_GRAPH_NOT_EMPTY' and not called
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)


def test_another_writer_holding_the_lock_refuses_the_load(database):
    install_copy_store(database)
    rival = psycopg.connect(database.info.dsn)
    try:
        rival.execute('SELECT pg_advisory_xact_lock(%s, %s)', WRITER_LOCK_KEY)
        with pytest.raises(BulkLoadRefused) as caught:
            load_single_transaction(database, lambda xid: [])
        assert caught.value.reason == 'BULK_WRITER_BUSY'
    finally:
        rival.close()  # rolls the rival's transaction back, releasing the lock
    assert load_single_transaction(database, lambda xid: []).receipts == {}


def test_a_mid_stream_refusal_rolls_the_whole_load_back(database):
    install_copy_store(database)
    before = surface_shape(database)
    clean = object_line(900001, database.execute("SELECT type_id FROM truss.type_def "
                                                "WHERE element='Document'").fetchone()[0], 0, 'doomed')

    def doomed_loader(xid):
        yield 'object', [clean, 'nul\u0000line\n']

    with pytest.raises(BulkLoadRefused) as caught:
        load_single_transaction(database, doomed_loader)
    assert caught.value.reason == 'LOADER_NUL_REFUSED'
    assert all(database.execute(f'SELECT count(*) FROM truss.{t}').fetchone() == (0,)
               for t in ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item'))
    assert database.execute('SELECT writing FROM truss.graph_copy_state').fetchone() == (False,)
    assert surface_shape(database) == before