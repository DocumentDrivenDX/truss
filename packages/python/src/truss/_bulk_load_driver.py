# SPDX-License-Identifier: MIT OR Apache-2.0
from dataclasses import dataclass
from typing import Callable, Iterable

from psycopg import pq, sql

from truss._bulk_load_catalog import (BulkLoadRefused, LoaderBinding, read_bulk_catalog,
                                      read_stored_document, verify_canary_keys)
from truss._bulk_load_process import (default_loader_binding, probe_loader_pin,
                                      reserve_loader_sequences, run_loader_canary)
from truss._bulk_load_transport import CopyReceipt, stream_load

WRITER_LOCK_KEY = (1953658227, 1735549296)

WRITTEN_TABLES = ('object', 'edge', 'key_bucket_guard', 'object_key_bucket', 'graph_copy_item')
RESERVATION_TABLE = 'object_key_reservation_bucket'


@dataclass(frozen=True, slots=True)
class LoadReport:

    xid: str
    receipts: dict[str, CopyReceipt]


def _table_list() -> sql.Composed:
    return sql.SQL(', ').join(sql.SQL('{}::regclass').format(sql.Literal('truss.' + table))
                              for table in WRITTEN_TABLES)


def require_idle_connection(connection) -> None:
    status = connection.info.transaction_status
    if status is not pq.TransactionStatus.IDLE:
        raise BulkLoadRefused('BULK_CONNECTION_IN_TRANSACTION',
                              f'connection is in transaction state {status.name}; '
                              'commit or roll back the open transaction first')


def take_writer_lock(connection) -> None:
    got = connection.execute('SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)',
                             WRITER_LOCK_KEY, prepare=False).fetchone()[0]
    if not got:
        raise BulkLoadRefused('BULK_WRITER_BUSY', 'another writer holds the graph lock')


def verify_empty_graph(connection) -> None:
    occupied = [table for table in (*WRITTEN_TABLES, RESERVATION_TABLE)
                if connection.execute(sql.SQL('SELECT EXISTS (SELECT 1 FROM truss.{})')
                                      .format(sql.Identifier(table))).fetchone()[0]]
    if occupied:
        raise BulkLoadRefused('BULK_GRAPH_NOT_EMPTY', ', '.join('truss.' + table for table in occupied))


def verify_installation_marker(connection) -> None:
    row = connection.execute('SELECT installation_id::text FROM truss.catalog_runtime_installation '
                             'WHERE singleton', prepare=False).fetchone()
    if row is None:
        raise BulkLoadRefused('BULK_INSTALLATION_MARKER_INVALID',
                              'no installed catalog runtime attests this store')


def _canary_producer(binding: LoaderBinding):
    return lambda sources, module, element, key_values: run_loader_canary(binding, sources, module, element, key_values)


def verify_loader_pin(binding: LoaderBinding, documents: dict[str, bytes]) -> None:
    report = probe_loader_pin(binding, {doc_id: raw.decode('utf-8') for doc_id, raw in documents.items()})
    marker = (binding.context.get('umf_marker') or {}).get('commit')
    if marker != report.umf_rev:
        raise BulkLoadRefused(
            'BULK_UMF_PIN_SKEW',
            f'installation marker pins {marker!r}, the loader binary compiles UMF {report.umf_rev!r}')


def preflight_installed_store(connection, loader: LoaderBinding | None = None) -> None:
    verify_installation_marker(connection)
    with connection.cursor() as cursor:
        catalog = read_bulk_catalog(cursor)
        documents = {selected.document_id: read_stored_document(cursor, selected.document_id)
                     for selected in catalog.types}
        binding = loader if loader is not None else default_loader_binding(cursor, catalog)
        verify_canary_keys(cursor, catalog, documents, umf_key=_canary_producer(binding))
        verify_loader_pin(binding, documents)


def capture_write_surface(connection) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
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
    constraints, indexes = plan
    for relname, conname, _ in constraints:
        schema, table = relname.split('.')
        connection.execute(sql.SQL('ALTER TABLE {} DROP CONSTRAINT {}')
                           .format(sql.Identifier(schema, table), sql.Identifier(conname)))
    for index_name, _ in indexes:
        schema, index = index_name.split('.')
        connection.execute(sql.SQL('DROP INDEX {}').format(sql.Identifier(schema, index)))


def build_write_surface(connection, plan) -> None:
    constraints, indexes = plan
    connection.execute('SET CONSTRAINTS ALL IMMEDIATE')
    for _, index_def in indexes:
        connection.execute(index_def)
    for relname, conname, condef in reversed(constraints):
        schema, table = relname.split('.')
        connection.execute(sql.SQL('ALTER TABLE {} ADD CONSTRAINT {} {}')
                           .format(sql.Identifier(schema, table), sql.Identifier(conname), sql.SQL(condef)))
    for table in WRITTEN_TABLES:
        connection.execute(sql.SQL('ANALYZE truss.{}').format(sql.Identifier(table)))


def verify_multiplicity(connection) -> None:
    violated = connection.execute("""
        WITH side_counts AS (
            SELECT e.rel_type_id, e.source_type AS node_type, e.source_id AS node_key,
                   true AS outgoing, count(*) AS size
            FROM truss.edge e GROUP BY 1, 2, 3, 4
            UNION ALL
            SELECT e.rel_type_id, e.target_type, e.target_id, false, count(*)
            FROM truss.edge e GROUP BY 1, 2, 3, 4
        ), limits AS (
            -- Graph Replace and ApplyBatch agree: outgoing edges are bounded by
            -- the target multiplicity, incoming edges by the source one.
            SELECT DISTINCT ep.rel_type_id, ep.source_type AS node_type, true AS outgoing,
                   r.target_min AS lower, r.target_max AS upper
            FROM truss.rel_endpoint ep JOIN truss.rel_def r USING (rel_type_id)
            WHERE r.retired_rev IS NULL
            UNION ALL
            SELECT DISTINCT ep.rel_type_id, ep.target_type, false,
                   r.source_min, r.source_max
            FROM truss.rel_endpoint ep JOIN truss.rel_def r USING (rel_type_id)
            WHERE r.retired_rev IS NULL
        )
        SELECT EXISTS (
            SELECT 1 FROM truss.object o
            JOIN limits l ON l.node_type = o.type_id
            LEFT JOIN side_counts c
              ON (c.rel_type_id, c.node_type, c.node_key, c.outgoing)
               = (l.rel_type_id, o.type_id, o.id, l.outgoing)
            WHERE coalesce(c.size, 0) < l.lower
               OR (l.upper IS NOT NULL AND coalesce(c.size, 0) > l.upper))
    """, prepare=False).fetchone()[0]
    if violated:
        raise BulkLoadRefused(
            'BULK_MULTIPLICITY',
            'the loaded rows leave an endpoint outside its relationship\'s catalog multiplicity')


def verify_item_xid(connection, xid: str) -> None:
    if connection.execute('SELECT EXISTS (SELECT 1 FROM truss.graph_copy_item WHERE xid <> %s::xid8)',
                          (xid,), prepare=False).fetchone()[0]:
        raise BulkLoadRefused('BULK_ITEM_XID_MISMATCH', f'an item carries an xid other than {xid}')


def verify_receipts(report, receipts: dict[str, CopyReceipt]) -> None:
    if report is None:
        return
    total_rows = sum(receipt.rows for receipt in receipts.values())
    if total_rows != report.rows:
        raise BulkLoadRefused(
            'BULK_RECEIPT_MISMATCH',
            f'the loader report summarizes {report.rows} rows; the transport delivered {total_rows}')


def load_single_transaction(connection, segments_of: Callable[[str], Iterable[tuple[str, Iterable]]],
                            loader: LoaderBinding | None = None) -> LoadReport:
    require_idle_connection(connection)
    with connection.transaction():
        connection.execute("SET LOCAL search_path TO truss, pg_catalog, pg_temp")
        take_writer_lock(connection)
        preflight_installed_store(connection, loader)
        verify_empty_graph(connection)
        xid = connection.execute('SELECT truss.runtime_graph_copy_begin()', prepare=False).fetchone()[0]
        plan = capture_write_surface(connection)
        drop_write_surface(connection, plan)
        segments = segments_of(xid)
        receipts = stream_load(connection, segments)
        report = getattr(segments, 'report', None)
        verify_receipts(report, receipts)
        if report is not None:
            reserve_loader_sequences(connection, report)
        build_write_surface(connection, plan)
        verify_item_xid(connection, xid)
        verify_multiplicity(connection)
        connection.execute('SELECT truss.runtime_graph_copy_end()', prepare=False)
    return LoadReport(xid=xid, receipts=receipts)