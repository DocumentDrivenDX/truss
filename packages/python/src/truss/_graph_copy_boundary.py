# SPDX-License-Identifier: MIT OR Apache-2.0
"""Read-only inspection of the physical copy-store boundary: its write structures and the shared bulk reader gate body."""

_COPY_WRITE_TABLES = frozenset({
    'graph_copy_state', 'graph_copy_item', 'object', 'edge', 'object_key_bucket', 'key_bucket_guard',
})
_COPY_WRITE_INDEXES = frozenset({'graph_copy_item_pkey', 'graph_copy_item_xid', 'edge_in', 'edge_out'})

_STRUCTURE = {
    'columns': """SELECT c.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),
 a.attnotnull,a.attidentity,a.attgenerated,a.attisdropped,a.attstorage,a.attcompression,a.attndims,
 (SELECT array_agg(o ORDER BY ord) FROM unnest(a.attoptions) WITH ORDINALITY AS u(o,ord)
  WHERE o !~ '^pg_attver=[0-9]+$'),
 cn.nspname,co.collname,pg_get_expr(d.adbin,d.adrelid)
 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 LEFT JOIN pg_collation co ON co.oid=a.attcollation LEFT JOIN pg_namespace cn ON cn.oid=co.collnamespace
 LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
 WHERE n.nspname='truss' AND a.attnum>0 ORDER BY c.relname,a.attnum""",
    'indexes': """SELECT c.relname,pg_get_indexdef(c.oid),i.indisvalid,i.indisready,i.indislive
 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='truss' ORDER BY c.relname""",
    'triggers': """SELECT c.relname,t.tgname,t.tgenabled,t.tgisinternal,pg_get_triggerdef(t.oid,false)
 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='truss' ORDER BY c.relname,t.tgname""",
    'policies': """SELECT c.relname,p.polname,p.polcmd,p.polpermissive,pg_get_expr(p.polqual,p.polrelid),
 pg_get_expr(p.polwithcheck,p.polrelid) FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
 JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='truss' ORDER BY c.relname,p.polname""",
    'rules': """SELECT c.relname,r.rulename,pg_get_ruledef(r.oid,false) FROM pg_rewrite r JOIN pg_class c ON c.oid=r.ev_class
 JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='truss' ORDER BY c.relname,r.rulename""",
}


def copy_write_boundary(inventory):
    return {
        'columns': [row for row in inventory['columns'] if row[0] in ('graph_copy_state', 'graph_copy_item')],
        'indexes': [row for row in inventory['indexes'] if row[0] in _COPY_WRITE_INDEXES],
        'triggers': [row for row in inventory['triggers'] if not row[3] and (
            row[0] in _COPY_WRITE_TABLES or row[1].startswith('runtime_copy_')
            or row[1] == 'runtime_type_schema_copy')],
        'rules': [row for row in inventory['rules'] if row[0] in _COPY_WRITE_TABLES],
        'policies': [row for row in inventory['policies'] if row[0] in _COPY_WRITE_TABLES],
    }


_READER_GATE_DEFINITION = (
    "SELECT pg_get_functiondef('truss.runtime_bulk_reader_admit()'::regprocedure)"
)


def reader_gate_definition(connection):
    """The installed shared bulk reader gate body under the canonical search path.

    Runs inside a savepoint so the canonical search path never leaks into the
    caller's transaction.
    """
    with connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL search_path=pg_catalog,pg_temp", prepare=False)
        cursor.execute(_READER_GATE_DEFINITION, prepare=False)
        row = cursor.fetchone()
    return row[0] if row else None


def copy_write_boundary_problems(connection, inventory):
    observed = {}
    with connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL search_path=pg_catalog,pg_temp", prepare=False)
        for section, query in _STRUCTURE.items():
            cursor.execute(query, prepare=False)
            observed[section] = [list(row) for row in cursor.fetchall()]
    expected = copy_write_boundary(inventory)
    actual = copy_write_boundary(observed)
    return [f'copy-store write {section} differ' for section in expected if expected[section] != actual[section]]
