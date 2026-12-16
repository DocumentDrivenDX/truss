# SPDX-License-Identifier: MIT OR Apache-2.0
"""Slice T1: COPY-over-STDIN transport from loader chunks to the owner connection,
against an installed copy store under its writer gate."""
import pytest

from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_transport import (LOAD_COLUMNS, CopyReceipt, _payload, copy_statement,
                                        stream_load, stream_segment)
from test_graph_copy_store_native import database, install_copy_store, postgres  # pytest fixtures


def object_line(object_id: int, type_id: int, rev: int, title: str, created: str, newline: bool) -> str:
    tail = '\n' if newline else ''
    return (f'{object_id}\t{type_id}\t{{"title": "{title}"}}\t\\N\t\\N\t\\N\t{rev}\t1\t'
            f'{created}\t{created}{tail}')


def test_streamed_loader_chunks_land_verbatim_in_the_copy_store(database):
    install_copy_store(database)
    type_id = database.execute('SELECT min(type_id) FROM truss.type_def').fetchone()[0]
    rev = database.execute('SELECT min(rev) FROM truss.schema_rev').fetchone()[0]
    first = object_line(7, type_id, rev, 'first', '2026-01-01T00:00:00Z', True)
    second = object_line(8, type_id, rev, 'second', '2026-01-02T00:00:00Z', False)
    with database.transaction():
        xid = database.execute('SELECT truss.runtime_graph_copy_begin()').fetchone()[0]
        item = (f'node\t{type_id}\t\\\\x{"ab" * 32}\tt\t7\t\\N\t1\t{xid}\t'  # bytea hex as COPY sees it: \\x
                '{"node": {"type": ["docs", "docs", "Document"], "key": ["d-1"]}}\n')
        receipts = stream_load(database, [
            ('object', [first[:10], first[10:] + second]),  # split mid-line; last row unterminated
            ('graph_copy_item', [item.encode('utf-8')]),    # bytes chunk, not text
        ])
        assert receipts == {'object': CopyReceipt('object', 2, len(first) + len(second)),
                            'graph_copy_item': CopyReceipt('graph_copy_item', 1, len(item.encode()))}
        stored = database.execute('SELECT props->>\'title\', rev FROM truss.object ORDER BY id').fetchall()
        assert stored == [('first', rev), ('second', rev)]
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (2,)
    assert database.execute('SELECT kind, object_id, live, version FROM truss.graph_copy_item').fetchone() \
        == ('node', 7, True, 1)
    # The receipt counted the unterminated final row; COPY itself accepted it.
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item WHERE xid = %s::xid8', (xid,)).fetchone() == (1,)


def test_transport_refusals_stop_the_stream_and_leave_nothing_written(database):
    install_copy_store(database)
    with pytest.raises(BulkLoadRefused) as caught, database.transaction():
        database.execute('SELECT truss.runtime_graph_copy_begin()')
        stream_segment(database, 'journal', ['1\t2\n'])  # a table the loader never writes
    assert caught.value.reason == 'BULK_TABLE_UNKNOWN'
    with pytest.raises(BulkLoadRefused) as caught, database.transaction():
        database.execute('SELECT truss.runtime_graph_copy_begin()')
        stream_segment(database, 'object', ['7\t1\t{}\t\\N\n', 'nul\u0000line\n'])  # NUL after a clean chunk
    assert caught.value.reason == 'LOADER_NUL_REFUSED'
    assert database.execute('SELECT count(*) FROM truss.object').fetchone() == (0,)
    assert database.execute('SELECT count(*) FROM truss.graph_copy_item').fetchone() == (0,)


def test_chunk_contract_encodes_text_and_pins_the_column_orders():
    assert len(LOAD_COLUMNS) == 5 and LOAD_COLUMNS['object'][0] == 'id'
    assert _payload('object', 'a\tb') == b'a\tb'
    assert _payload('edge', bytearray(b'\x01\x02')) == b'\x01\x02'
    with pytest.raises(BulkLoadRefused) as caught:
        _payload('object', 'nul\u0000here')
    assert caught.value.reason == 'LOADER_NUL_REFUSED'
    with pytest.raises(BulkLoadRefused) as caught:
        copy_statement('journal')
    assert caught.value.reason == 'BULK_TABLE_UNKNOWN'