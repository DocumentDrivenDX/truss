# SPDX-License-Identifier: MIT OR Apache-2.0
"""Truss bulk-load slice H1: the single-transaction load driver, guards on.

Runs the procedure of graph-bulk-load.md on one owner connection inside one
transaction: require an idle connection, take the writer lock, preflight the
installed store (stored catalog, source digests, canary keys, installation
marker, the loader binary's compiled UMF pin), verify the graph is empty,
call copy_begin,
drop the write surface (indexes plus the key constraints of the five written
tables and every foreign key touching them), stream the loader's COPY-text
segments over STDIN (slice T1), rebuild indexes and constraints, ANALYZE, call
copy_end, commit. DDL is transactional, so any failure rolls the whole load back
to the empty graph with no recovery code; readers block on the dropped-object
locks until commit and the change feed sees nothing before it.
"""
from dataclasses import dataclass
from typing import Callable, Iterable

from psycopg import pq, sql

from truss._bulk_load_catalog import (BulkLoadRefused, LoaderBinding, read_bulk_catalog,
                                      read_stored_document, verify_canary_keys)
from truss._bulk_load_process import (default_loader_binding, probe_loader_pin,
                                      reserve_loader_sequences, run_loader_canary)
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


def require_idle_connection(connection) -> None:
    """A load needs its own transaction; psycopg nests an open one into a savepoint.

    Under a savepoint the procedure's COMMIT becomes a RELEASE savepoint, so the
    LoadReport would claim a commit that has not happened yet -- it lands whenever
    the outer transaction ends, if at all. Refuse any connection with an open
    transaction instead.
    """
    status = connection.info.transaction_status
    if status is not pq.TransactionStatus.IDLE:
        raise BulkLoadRefused('BULK_CONNECTION_IN_TRANSACTION',
                              f'connection is in transaction state {status.name}; '
                              'commit or roll back the open transaction first')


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


def verify_installation_marker(connection) -> None:
    """The load writes through an installed store; the catalog runtime installation
    record every install leaves behind (runtime.sql) must attest it."""
    row = connection.execute('SELECT installation_id::text FROM truss.catalog_runtime_installation '
                             'WHERE singleton', prepare=False).fetchone()
    if row is None:
        raise BulkLoadRefused('BULK_INSTALLATION_MARKER_INVALID',
                              'no installed catalog runtime attests this store')


def _canary_producer(binding: LoaderBinding):
    """The loader leg of the canary check: ask the spawned binary itself."""
    return lambda sources, module, element, key_values: run_loader_canary(binding, sources, module, element, key_values)


def verify_loader_pin(binding: LoaderBinding, documents: dict[str, bytes]) -> None:
    """The load records the dependency the binary actually runs, not one copied from a
    manifest: the spawned binary answers a batch-less probe with the UMF revision and
    resource digests embedded at build time (``loader/README.md``'s report frame), and
    the installation marker the context carries -- what this release was qualified
    against -- has to equal the revision it reports. A binary built from another pin
    refuses here, inside the locked transaction and before copy_begin, instead of
    rendering segments against a dependency nobody recorded.
    """
    report = probe_loader_pin(binding, {doc_id: raw.decode('utf-8') for doc_id, raw in documents.items()})
    marker = (binding.context.get('umf_marker') or {}).get('commit')
    if marker != report.umf_rev:
        raise BulkLoadRefused(
            'BULK_UMF_PIN_SKEW',
            f'installation marker pins {marker!r}, the loader binary compiles UMF {report.umf_rev!r}')


def preflight_installed_store(connection, loader: LoaderBinding | None = None) -> None:
    """Everything the COPY stream trusts, verified inside the locked transaction.

    Reads the stored catalog, verifies each source document against its stored
    digest, derives one canary key per type through the loader binary's Rust encoder
    and both installed SQL derivations, confirms the installation marker, and compares
    that marker with the pin the spawned binary reports compiling (:func:`verify_loader_pin`).
    Runs before copy_begin, so nothing streams into a store that failed any of these gates.
    ``loader`` is the host's :class:`LoaderBinding` for the canary and pin legs; without
    one the default binding is built from the installed catalog and the loader crate's pin.
    """
    # The canary context reads through the installation, so its attestation comes first.
    verify_installation_marker(connection)
    with connection.cursor() as cursor:
        catalog = read_bulk_catalog(cursor)
        documents = {selected.document_id: read_stored_document(cursor, selected.document_id)
                     for selected in catalog.types}
        binding = loader if loader is not None else default_loader_binding(cursor, catalog)
        verify_canary_keys(cursor, catalog, documents, umf_key=_canary_producer(binding))
        verify_loader_pin(binding, documents)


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


def verify_multiplicity(connection) -> None:
    """The loaded rows must satisfy every installed relationship's multiplicity.

    Counts edge rows per endpoint node -- not distinct neighbours, matching
    CONTRACT-016's known gap -- against the same limits graph-replace.sql applies
    (``limits``/``multiplicity`` CTEs): each non-retired relationship's source and
    target bounds over every live endpoint pair. The check runs after the write
    surface is rebuilt and before copy_end/bulk_end, so a violating load rolls the
    whole transaction back to the empty graph instead of publishing.
    """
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


def load_single_transaction(connection, segments_of: Callable[[str], Iterable[tuple[str, Iterable]]],
                            loader: LoaderBinding | None = None) -> LoadReport:
    """Run the whole load procedure in one transaction on ``connection``.

    ``segments_of(xid)`` returns the loader's ``(table, chunks)`` segments rendered
    for the load's publishing xid, the value copy_begin assigns. A segment source
    carrying a parsed loader report (slice D2's ``LoaderRun``) gets both allocation
    sequences reserved past its high-water marks before copy_end. ``loader`` is the
    host's :class:`LoaderBinding` for the preflight's canary leg (the same Rust
    encoder renders the segments); without one the default binding is built from the
    installed catalog and the loader crate's pin. Commits when the
    procedure completes; raises :class:`BulkLoadRefused` on a named refusal -- an
    open transaction, a busy writer, an unverified installed store, a loader pin
    skew, a non-empty graph, a multiplicity violation -- and any exception rolls the
    transaction back to the empty graph.
    """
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
        if report is not None:
            reserve_loader_sequences(connection, report)
        build_write_surface(connection, plan)
        verify_multiplicity(connection)
        connection.execute('SELECT truss.runtime_graph_copy_end()', prepare=False)
    return LoadReport(xid=xid, receipts=receipts)