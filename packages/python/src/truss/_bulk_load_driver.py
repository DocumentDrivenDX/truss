# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss bulk-load slice H1: the single-transaction load driver, guards on.

Runs the procedure of graph-bulk-load.md on one owner connection inside one
transaction: take the writer lock, verify the graph is empty, call copy_begin,
drop the write surface (indexes plus the key constraints of the five written
tables and every foreign key touching them), stream the loader's COPY-text
segments over STDIN (slice T1), rebuild indexes and constraints, ANALYZE, call
copy_end, commit. DDL is transactional, so any failure rolls the whole load back
to the empty graph with no recovery code; readers block on the dropped-object
locks until commit and the change feed sees nothing before it.
"""
from dataclasses import dataclass
from typing import Callable, Iterable

from psycopg import sql

from truss._bulk_load_catalog import BulkLoadRefused
from truss._bulk_load_transport import CopyReceipt, stream_load

# The same writer lock ApplyBatch and Replace take (graph-apply-batch.sql).
WRITER_LOCK_KEY = (1953658227, 1735549296)

# The five tables the loader writes, plus the reservation bucket the
# emptiness check guards.
WRITTEN_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')
RESERVATION_TABLE = 'object_key_reservation_bucket'


@dataclass(frozen=True, slots=True)
class LoadReport:
    """What one committed load delivered: the publishing xid and per-table receipts."""

    xid: str
    receipts: dict[str, CopyReceipt]


def _table_list() -> sql.Composed:
    return sql.SQL(', ').join(sql.SQL('{}::regclass').format(sql.Literal('truss.' + table))
                              for table in WRITTEN_TABLES)


def take_writer_lock(connection) -> None:
    """The transaction-scoped writer gate; refuses when another writer holds it."""
    got = connection.execute('SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)',
                             WRITER_LOCK_KEY, prepare=False).fetchone()[0]
    if not got:
        raise BulkLoadRefused('BULK_WRITER_BUSY', 'another writer holds the graph lock')


def verify_empty_graph(connection) -> None:
    """The five written tables and the reservation bucket must hold no rows."""
    occupied = [table for table in (*WRITTEN_TABLES, RESERVATION_TABLE)
                if connection.execute(sql.SQL('SELECT EXISTS (SELECT 1 FROM truss.{})')
                                      .format(sql.Identifier(table))).fetchone()[0]]
    if occupied:
        raise BulkLoadRefused('BULK_GRAPH_NOT_EMPTY', ', '.join('truss.' + table for table in occupied))


def capture_write_surface(connection) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    """The DDL to drop before COPY and rebuild after, as (constraint, index) lists.

    Constraints are enumerated by either endpoint so foreign keys from other tables
    (edge_limit, the reservation bucket) are covered; foreign keys sort first because
    dropping a key constraint cascades to them. Re-adding each constraint under its
    captured name recreates its backing index under that same name.
    """
    tables = _table_list()
    constraints = connection.execute(sql.SQL("""
        SELECT 'truss.' || tc.relname, c.conname, pg_catalog.pg_get_constraintdef(c.oid)
        FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class tc ON tc.oid = c.conrelid
        WHERE c.contype IN ('p', 'u', 'f')
          AND (c.conrelid IN ({tables}) OR c.confrelid IN ({tables}))
        ORDER BY (c.contype <> 'f'), c.conname""").format(tables=tables)).fetchall()
    indexes = connection.execute(sql.SQL("""
        SELECT 'truss.' || ic.relname, pg_catalog.pg_get_indexdef(i.indexrelid)
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class tc ON tc.oid = i.indrelid AND tc.relnamespace = 'truss'::regnamespace
        JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
        WHERE tc.relname IN ({names})
          AND NOT EXISTS(SELECT 1 FROM pg_catalog.pg_constraint pc WHERE pc.conindid = i.indexrelid)
        ORDER BY 1""").format(names=sql.SQL(', ').join(
            sql.Literal(table) for table in WRITTEN_TABLES))).fetchall()
    return [(relname, conname, condef) for relname, conname, condef in constraints], \
        [(index_name, index_def) for index_name, index_def in indexes]


def drop_write_surface(connection, plan) -> None:
    """Drop the captured constraints then standalone indexes; locks hold until commit."""
    constraints, indexes = plan
    for relname, conname, _ in constraints:
        schema, table = relname.split('.')
        connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}')
                           .format(sql.Identifier(schema, table), sql.Identifier(conname)))
    for index_name, _ in indexes:
        schema, index = index_name.split('.')
        connection.execute(sql.SQL('DROP INDEX {}').format(sql.Identifier(schema, index)))


def build_write_surface(connection, plan) -> None:
    """Fire the deferred commit checks, recreate indexes and constraints, ANALYZE."""
    constraints, indexes = plan
    # CREATE INDEX refuses while trigger events are pending, so fire them now.
    connection.execute('SET CONSTRAINTS ALL IMMEDIATE')
    for _, index_def in indexes:
        connection.execute(index_def)
    # Capture lists foreign keys first (for drop); add them back last so their
    # targets' keys already exist. Named constraints recreate their backing index
    # under the captured name.
    for relname, conname, condef in reversed(constraints):
        schema, table = relname.split('.')
        connection.execute(sql.SQL('ALTER TABLE {} ADD CONSTRAINT {} {}')
                           .format(sql.Identifier(schema, table), sql.Identifier(conname), sql.SQL(condef)))
    for table in WRITTEN_TABLES:
        connection.execute(sql.SQL('ANALYZE truss.{}').format(sql.Identifier(table)))


def load_single_transaction(connection, segments_of: Callable[[str], Iterable[tuple[str, Iterable]]]) -> LoadReport:
    """Run the whole load procedure in one transaction on ``connection``.

    ``segments_of(xid)`` returns the loader's ``(table, chunks)`` segments rendered
    for the load's publishing xid, the value copy_begin assigns. Commits when the
    procedure completes; raises :class:`BulkLoadRefused` on a named refusal, and any
    exception rolls the transaction back to the empty graph.
    """
    with connection.transaction():
        connection.execute("SET LOCAL search_path TO truss, pg_catalog, pg_temp")
        take_writer_lock(connection)
        verify_empty_graph(connection)
        xid = connection.execute('SELECT truss.runtime_graph_copy_begin()', prepare=False).fetchone()[0]
        plan = capture_write_surface(connection)
        drop_write_surface(connection, plan)
        receipts = stream_load(connection, segments_of(xid))
        build_write_surface(connection, plan)
        connection.execute('SELECT truss.runtime_graph_copy_end()', prepare=False)
    return LoadReport(xid=xid, receipts=receipts)