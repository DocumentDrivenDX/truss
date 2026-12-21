# SPDX-License-Identifier: MIT OR Apache-2.0
"""Bulk-load slice T1: COPY-over-STDIN transport from loader chunks to the owner connection.

The loader renders the five written tables as COPY text (its L1-L3b wire contract) and
hands the host chunks of it. This module pipes each chunk run into ``COPY ... FROM STDIN``
on the connection the driver already holds for the load transaction, after its writer lock
and ``copy_begin``. It never commits, locks or rolls back: a named refusal leaves the open
COPY failed for the caller's rollback, and every delivered chunk is counted in a receipt.
"""
from dataclasses import dataclass
from typing import Iterable

from psycopg import sql

from truss._bulk_load_catalog import BulkLoadRefused

# The loader's wire contract: table name -> the COPY column order of its rows.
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
    """Rows and payload bytes one streamed run delivered to one table."""

    table: str
    rows: int
    nbytes: int


def copy_statement(table: str) -> sql.Composed:
    """The fixed-column ``COPY ... FROM STDIN`` statement for one loader table."""
    columns = LOAD_COLUMNS.get(table)
    if columns is None:
        raise BulkLoadRefused('BULK_TABLE_UNKNOWN', table)
    return sql.SQL('COPY {} ({}) FROM STDIN').format(
        sql.Identifier('truss', table),
        sql.SQL(', ').join(sql.Identifier(column) for column in columns))


def _payload(table: str, data: str | bytes) -> bytes:
    payload = data.encode('utf-8') if isinstance(data, str) else bytes(data)
    if b'\x00' in payload:
        # The loader refuses NUL before rendering (L3b); the transport checks again because
        # COPY text cannot carry it either way and a silent truncation would lose meaning.
        raise BulkLoadRefused('LOADER_NUL_REFUSED', table)
    return payload


def stream_segment(connection, table: str, chunks: Iterable[str | bytes]) -> CopyReceipt:
    """Stream one table's COPY-text chunks over STDIN on ``connection``.

    Chunks may split lines anywhere; an empty chunk delivers nothing. The final row needs
    no trailing newline. Raises :class:`BulkLoadRefused` before any write when the table is
    unknown, and mid-stream on a NUL byte, leaving the COPY failed for the caller's rollback.
    """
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
        rows += 1  # COPY accepts the last row without its newline
    return CopyReceipt(table, rows, nbytes)


def stream_load(connection, segments: Iterable[tuple[str, Iterable[str | bytes]]]) -> dict[str, CopyReceipt]:
    """Stream ``(table, chunks)`` segments in order; receipts accumulate per table.

    Segments are table-grouped loader batches. Receipts accumulate across batches and
    report what reached STDIN, not what committed; the commit is the driver's.
    """
    receipts: dict[str, CopyReceipt] = {}
    copy_error = None
    for table, chunks in segments:
        if copy_error is not None:
            # Finish the loader stream so a later loader refusal keeps its original
            # precedence over an earlier database COPY error. The transaction rolls back.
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

