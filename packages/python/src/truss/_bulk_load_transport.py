# SPDX-License-Identifier: MIT OR Apache-2.0
from dataclasses import dataclass
from typing import Iterable

from psycopg import sql

from truss._bulk_load_catalog import BulkLoadRefused

LOAD_COLUMNS = {
    'object': ('id', 'type_id', 'props', 'retained', 'root_id', 'root_type', 'rev', 'ver',
               'created_at', 'updated_at'),
    'key_bucket_guard': ('namespace_sha256', 'key_sha256', 'generation'),
    'object_key_bucket': ('storage_row_id', 'type_id', 'key_num', 'object_id', 'namespace_bytes',
                          'key_bytes', 'original_context_bytes'),
    'graph_copy_item': ('kind', 'type_id', 'key_bytes', 'live', 'object_id', 'edge_id', 'version',
                        'xid', 'item'),
    'edge': ('id', 'rel_type_id', 'source_id', 'source_type', 'target_id', 'target_type',
             'order_key', 'rev'),
}


@dataclass(frozen=True, slots=True)
class CopyReceipt:

    table: str
    rows: int
    nbytes: int


def copy_statement(table: str) -> sql.Composed:
    columns = LOAD_COLUMNS.get(table)
    if columns is None:
        raise BulkLoadRefused('BULK_TABLE_UNKNOWN', table)
    return sql.SQL('COPY {} ({}) FROM STDIN').format(
        sql.Identifier('truss', table),
        sql.SQL(', ').join(sql.Identifier(column) for column in columns))


def _payload(table: str, data: str | bytes) -> bytes:
    payload = data.encode('utf-8') if isinstance(data, str) else bytes(data)
    if b'\x00' in payload:
        raise BulkLoadRefused('LOADER_NUL_REFUSED', table)
    return payload


def stream_segment(connection, table: str, chunks: Iterable[str | bytes]) -> CopyReceipt:
    statement = copy_statement(table)
    rows = nbytes = 0
    open_row = False
    with connection.cursor() as cursor, cursor.copy(statement) as copy:
        for data in chunks:
            payload = _payload(table, data)
            if not payload:
                continue
            copy.write(payload)
            nbytes += len(payload)
            rows += payload.count(b'\n')
            open_row = not payload.endswith(b'\n')
    if open_row:
        rows += 1
    return CopyReceipt(table, rows, nbytes)


def stream_load(connection, segments: Iterable[tuple[str, Iterable[str | bytes]]]) -> dict[str, CopyReceipt]:
    receipts: dict[str, CopyReceipt] = {}
    copy_error = None
    for table, chunks in segments:
        if copy_error is not None:
            continue
        try:
            receipt = stream_segment(connection, table, chunks)
        except Exception as error:
            copy_error = error
            continue
        prior = receipts.get(table)
        receipts[table] = CopyReceipt(
            table,
            receipt.rows + (prior.rows if prior else 0),
            receipt.nbytes + (prior.nbytes if prior else 0))
    if copy_error is not None:
        raise copy_error
    return receipts

