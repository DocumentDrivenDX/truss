# SPDX-License-Identifier: MIT OR Apache-2.0
"""SQL text for the bulk-load prototype (see bulk-e2e2.py). Nothing here ships."""
import re

TABLES = ['object', 'edge', 'object_key_bucket', 'key_bucket_guard', 'graph_copy_item']
_T = re.compile(r'\btruss\.(object_key_bucket|object|edge|key_bucket_guard|graph_copy_item)\b')


def to_shadow(text, schema):
    return _T.sub(lambda m: f'{schema}.{m.group(1)}', text)


def statements(text):
    """Split a pg_dump section into statements, dropping comments and psql meta lines."""
    lines = [l for l in text.split('\n') if not l.startswith('--') and not l.startswith('\\') and not l.startswith('SET ')
             and not l.startswith('SELECT pg_catalog')]
    out, cur = [], []
    for l in lines:
        cur.append(l)
        if l.rstrip().endswith(';'):
            s = '\n'.join(cur).strip()
            if s:
                out.append(s)
            cur = []
    return out


def classify(stmts):
    """Group post-data statements: indexes and key constraints by table, foreign keys, triggers."""
    idx = {t: [] for t in TABLES}
    fks, trig = [], []
    for s in stmts:
        m = re.search(r'\bON (?:ONLY )?\w+\.(\w+)', s) or re.search(r'ALTER TABLE (?:ONLY )?\w+\.(\w+)', s)
        tbl = m.group(1)
        if 'FOREIGN KEY' in s:
            fks.append(s)
        elif 'TRIGGER' in s:
            trig.append(s)
        else:
            idx[tbl].append(s)
    return idx, fks, trig


# Items for nodes, validate cells, derive key, render text, write the four node tables.
NODE_WORK = r"""
WITH t AS MATERIALIZED (
  SELECT x.kind, t.type_id, t.document_id, t.module, t.element, k.key_num, k.prop_ids
  FROM (VALUES ('doc','Document'),('folder','Folder')) x(kind, el)
  JOIN truss.type_def t ON t.element = x.el AND t.retired_rev IS NULL
  JOIN truss.key_def k ON k.type_id = t.type_id AND k.is_primary AND k.retired_rev IS NULL),
 ns AS MATERIALIZED (SELECT t.kind, truss.runtime_graph_copy_key_namespace(t.type_id, t.key_num) AS namespace FROM t),
 p AS MATERIALIZED (
  SELECT s.seq, t.kind, t.type_id, t.key_num, kb.key_bytes,
   CASE t.kind WHEN 'doc' THEN :idbase + 1000 + s.seq ELSE :idbase + s.seq END AS oid,
   convert_to('umf-key-tuple-v1:hex:' || encode(kb.key_bytes, 'hex'), 'UTF8') AS key_transport,
   v.props || (SELECT jsonb_object_agg(q.prop_id::text, s.key_cells->(q.ord::int - 1)) FROM unnest(t.prop_ids) WITH ORDINALITY q(prop_id, ord)) AS props,
   truss.runtime_graph_copy_item_text('node', jsonb_build_object('type', jsonb_build_array(t.document_id, t.module, t.element),
      'key', s.key_cells, 'values', v.named), 1) AS item,
   v.invalid
  FROM bulk_scratch.stage_node s JOIN t ON t.kind = s.kind
  CROSS JOIN LATERAL truss.runtime_graph_batch_values(t.type_id, t.prop_ids, s.vals) v
  CROSS JOIN LATERAL (SELECT truss.runtime_graph_replace_key(t.type_id, t.key_num, s.key_cells) AS key_bytes) kb
  WHERE (s.kind = 'doc' AND s.seq BETWEEN :lo AND :hi) OR (s.kind = 'folder' AND :first = 1)),
 o AS (INSERT INTO :shadow.object(id,type_id,props,retained,root_id,root_type,rev,ver,created_at,updated_at)
   SELECT p.oid, p.type_id, p.props, NULL, NULL, NULL, :rev, 1, now(), now() FROM p RETURNING 1),
 g AS (INSERT INTO :shadow.key_bucket_guard(namespace_sha256,key_sha256,generation)
   SELECT sha256(ns.namespace), sha256(p.key_transport), 0 FROM p JOIN ns USING (kind) RETURNING 1),
 b AS (INSERT INTO :shadow.object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)
   SELECT p.oid, p.type_id, p.key_num, p.oid, ns.namespace, p.key_transport,
          convert_to('{"profile":"truss-graph-copy-key/0.1"}', 'UTF8') FROM p JOIN ns USING (kind) RETURNING 1),
 i AS (INSERT INTO :shadow.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)
   SELECT 'node', p.type_id, p.key_bytes, true, p.oid, NULL, 1, :'xid'::xid8, p.item FROM p RETURNING 1)
SELECT 'W ' || (SELECT count(*) FROM o) || ' ' || (SELECT count(*) FROM g) || ' ' || (SELECT count(*) FROM b) || ' ' || (SELECT count(*) FROM i)
  || ' invalid=' || (SELECT count(*) FILTER (WHERE cardinality(invalid) > 0) FROM p);
"""

# Links: validate, derive keys, check the endpoint pair and both ends, render, write records plus edge rows.
LINK_WORK = r"""
WITH r AS MATERIALIZED (
  SELECT x.kind, rd.rel_type_id, rd.document_id, rd.module, rd.rel_id, rd.assoc_type_id, k.key_num, k.prop_ids,
         x.src_el, x.tgt_el
  FROM (VALUES ('links','Document','Document'),('in','Document','Folder')) x(kind, src_el, tgt_el)
  JOIN truss.rel_def rd ON rd.rel_id = x.kind AND rd.retired_rev IS NULL
  JOIN truss.key_def k ON k.type_id = rd.assoc_type_id AND k.is_primary AND k.retired_rev IS NULL),
 nt AS MATERIALIZED (
  SELECT t.element, t.type_id, t.document_id, t.module, k.key_num
  FROM truss.type_def t JOIN truss.key_def k ON k.type_id = t.type_id AND k.is_primary AND k.retired_rev IS NULL),
 ns AS MATERIALIZED (SELECT r.kind, truss.runtime_graph_copy_key_namespace(r.assoc_type_id, r.key_num) AS namespace FROM r),
 -- Authored values of every link in this load are empty, so the validated result is one value per relationship.
 rv AS MATERIALIZED (SELECT r.kind, v.props, v.named, v.invalid FROM r CROSS JOIN LATERAL truss.runtime_graph_batch_values(r.assoc_type_id, r.prop_ids, '{}'::jsonb) v),
 sl AS MATERIALIZED (SELECT s.* FROM bulk_scratch.stage_link s WHERE s.seq BETWEEN :lo AND :hi),
 -- Each distinct end (type and key cells) is derived and resolved once, however many links name it.
 ends AS MATERIALIZED (
  SELECT e.el, e.cells, nt.type_id, nt.document_id, nt.module, kb.kb, i.object_id
  FROM (SELECT r.src_el AS el, s.src_key AS cells FROM sl s JOIN r ON r.kind = s.kind
        UNION SELECT r.tgt_el, s.tgt_key FROM sl s JOIN r ON r.kind = s.kind) e
  JOIN nt ON nt.element = e.el
  CROSS JOIN LATERAL (SELECT truss.runtime_graph_replace_key(nt.type_id, nt.key_num, e.cells) AS kb) kb
  LEFT JOIN :shadow.graph_copy_item i ON i.kind = 'node' AND i.type_id = nt.type_id AND i.key_sha256 = sha256(kb.kb) AND i.key_bytes = kb.kb),
 p AS MATERIALIZED (
  SELECT s.seq, r.kind, r.rel_type_id, r.assoc_type_id, r.key_num, s.key_cell,
   se.type_id AS src_type, te.type_id AS tgt_type, se.object_id AS src_id, te.object_id AS tgt_id,
   kb.key_bytes, :idbase + 101000 + s.seq AS oid, :idbase + 600000 + s.seq AS eid,
   convert_to('umf-key-tuple-v1:hex:' || encode(kb.key_bytes, 'hex'), 'UTF8') AS key_transport,
   rv.props || jsonb_build_object(r.prop_ids[1]::text, s.key_cell) AS props,
   truss.runtime_graph_copy_item_text('link', jsonb_build_object(
      'type', jsonb_build_array(r.document_id, r.module, r.rel_id), 'key', jsonb_build_array(s.key_cell), 'values', rv.named,
      'source', jsonb_build_object('type', jsonb_build_array(se.document_id, se.module, r.src_el), 'key', s.src_key),
      'target', jsonb_build_object('type', jsonb_build_array(te.document_id, te.module, r.tgt_el), 'key', s.tgt_key)), 1) AS item,
   (rv.invalid <> '{}' OR se.object_id IS NULL OR te.object_id IS NULL OR e.rel_type_id IS NULL OR kb.key_bytes IS NULL) AS bad
  FROM sl s JOIN r ON r.kind = s.kind JOIN rv ON rv.kind = s.kind
  JOIN ends se ON se.el = r.src_el AND se.cells = s.src_key
  JOIN ends te ON te.el = r.tgt_el AND te.cells = s.tgt_key
  LEFT JOIN truss.rel_endpoint e ON (e.rel_type_id, e.source_type, e.target_type) = (r.rel_type_id, se.type_id, te.type_id)
  CROSS JOIN LATERAL (SELECT truss.runtime_graph_replace_key(r.assoc_type_id, r.key_num, jsonb_build_array(s.key_cell)) AS key_bytes) kb),
 o AS (INSERT INTO :shadow.object(id,type_id,props,retained,root_id,root_type,rev,ver,created_at,updated_at)
   SELECT p.oid, p.assoc_type_id, p.props, NULL, NULL, NULL, :rev, 1, now(), now() FROM p WHERE NOT bad RETURNING 1),
 g AS (INSERT INTO :shadow.key_bucket_guard(namespace_sha256,key_sha256,generation)
   SELECT sha256(ns.namespace), sha256(p.key_transport), 0 FROM p JOIN ns USING (kind) WHERE NOT bad RETURNING 1),
 b AS (INSERT INTO :shadow.object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)
   SELECT p.oid, p.assoc_type_id, p.key_num, p.oid, ns.namespace, p.key_transport,
          convert_to('{"profile":"truss-graph-copy-key/0.1"}', 'UTF8') FROM p JOIN ns USING (kind) WHERE NOT bad RETURNING 1),
 e AS (INSERT INTO :shadow.edge(id,rel_type_id,source_id,source_type,target_id,target_type,order_key,rev)
   SELECT p.eid, p.rel_type_id, p.src_id, p.src_type, p.tgt_id, p.tgt_type, p.key_cell->>'text', :rev FROM p WHERE NOT bad RETURNING 1),
 i AS (INSERT INTO :shadow.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)
   SELECT 'link', p.rel_type_id, p.key_bytes, true, p.oid, p.eid, 1, :'xid'::xid8, p.item FROM p WHERE NOT bad RETURNING 1)
SELECT 'W ' || (SELECT count(*) FROM o) || ' ' || (SELECT count(*) FROM g) || ' ' || (SELECT count(*) FROM b) || ' ' || (SELECT count(*) FROM e)
  || ' ' || (SELECT count(*) FROM i) || ' invalid=' || (SELECT count(*) FILTER (WHERE bad) FROM p);
"""

# The verify_rows comparison, rebuilt from stored rows, for nodes and links. Range over object ids.
VERIFY = r"""
WITH d AS MATERIALIZED (
  SELECT i.kind, i.type_id, CASE WHEN i.kind = 'link' THEN rd.assoc_type_id ELSE i.type_id END AS record_type,
         i.key_bytes, i.object_id, i.edge_id, i.version, i.item
  FROM :shadow.graph_copy_item i LEFT JOIN truss.rel_def rd ON i.kind = 'link' AND rd.rel_type_id = i.type_id
  WHERE i.object_id BETWEEN :lo AND :hi),
 nsmap AS MATERIALIZED (
  SELECT x.record_type, x.key_num, truss.runtime_graph_copy_key_namespace(x.record_type, x.key_num) AS namespace
  FROM (SELECT DISTINCT b.type_id AS record_type, b.key_num FROM :shadow.object_key_bucket b WHERE b.object_id BETWEEN :lo AND :hi) x)
SELECT 'V ' || :lo || '-' || :hi || ' rows=' || count(*) || ' mismatches=' || count(*) FILTER (WHERE
    o.id IS NULL OR b.object_id IS NULL
    OR o.rev IS DISTINCT FROM :rev OR o.ver IS DISTINCT FROM d.version
    OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.root_type IS NOT NULL
    OR b.namespace_bytes IS DISTINCT FROM nm.namespace
    OR b.key_bytes IS DISTINCT FROM convert_to('umf-key-tuple-v1:hex:' || encode(d.key_bytes, 'hex'), 'UTF8')
    OR b.original_context_bytes IS DISTINCT FROM convert_to('{"profile":"truss-graph-copy-key/0.1"}','UTF8')
    OR g.namespace_sha256 IS NULL
    OR (d.kind = 'link' AND (
        (e.rel_type_id, r.assoc_type_id, e.source_type, e.target_type) IS DISTINCT FROM (d.type_id, d.record_type, src.type_id, tgt.type_id)
        OR e.order_key IS DISTINCT FROM d.item::jsonb#>>'{link,key,0,text}'
        OR e.ver IS DISTINCT FROM 1 OR e.rev IS DISTINCT FROM :rev OR e.props IS DISTINCT FROM '{}'::jsonb OR e.retained IS NOT NULL))
    OR jsonb_build_object(d.kind, jsonb_build_object(
        'type', CASE WHEN d.kind = 'link' THEN jsonb_build_array(r.document_id, r.module, r.rel_id)
                     ELSE jsonb_build_array(t.document_id, t.module, t.element) END,
        'key', (SELECT jsonb_agg(o.props->q.prop_id::text ORDER BY q.ord) FROM unnest(k.prop_ids) WITH ORDINALITY q(prop_id, ord)),
        'values', coalesce((SELECT jsonb_object_agg(p.name, o.props->p.prop_id::text) FROM truss.prop_def p
                 WHERE p.type_id = t.type_id AND p.retired_rev IS NULL AND NOT p.prop_id = ANY(k.prop_ids) AND o.props ? p.prop_id::text), '{}'),
        'version', o.ver::text) || CASE WHEN d.kind = 'link' THEN jsonb_build_object(
          'source', truss.runtime_graph_replace_node_ref(src.type_id, src.props),
          'target', truss.runtime_graph_replace_node_ref(tgt.type_id, tgt.props)) ELSE '{}'::jsonb END)::text
      IS DISTINCT FROM d.item)
FROM d
LEFT JOIN :shadow.object o ON (o.id, o.type_id) = (d.object_id, d.record_type) AND o.id BETWEEN :lo AND :hi
LEFT JOIN :shadow.object_key_bucket b ON (b.object_id, b.type_id) = (d.object_id, d.record_type) AND b.object_id BETWEEN :lo AND :hi
LEFT JOIN nsmap nm ON (nm.record_type, nm.key_num) = (b.type_id, b.key_num)
LEFT JOIN :shadow.key_bucket_guard g ON (g.namespace_sha256, g.key_sha256) = (b.namespace_sha256, b.key_sha256)
LEFT JOIN truss.type_def t ON t.type_id = o.type_id
LEFT JOIN truss.key_def k ON (k.type_id, k.key_num) = (o.type_id, b.key_num)
LEFT JOIN :shadow.edge e ON e.id = d.edge_id
LEFT JOIN truss.rel_def r ON r.rel_type_id = e.rel_type_id
LEFT JOIN :shadow.object src ON (src.id, src.type_id) = (e.source_id, e.source_type)
LEFT JOIN :shadow.object tgt ON (tgt.id, tgt.type_id) = (e.target_id, e.target_type);
"""


# Functions that take a live table's row type, or (a BEGIN ATOMIC body) depend on a live table. DROP TABLE ... CASCADE
# drops them silently, so publish captures their definitions, owner and ACL first and recreates them afterwards.
DEPENDENT_FUNCTIONS = r"""
WITH rt AS (SELECT reltype FROM pg_class WHERE oid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,
                                                       'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass))
SELECT p.oid::regprocedure::text || E'\t' || p.proowner::regrole::text || E'\t' || coalesce(p.proacl::text, '') || E'\t' || replace(pg_get_functiondef(p.oid), E'\n', E'\x01')
FROM pg_proc p
WHERE p.proargtypes::oid[] && (SELECT array_agg(reltype) FROM rt) OR p.prorettype IN (SELECT reltype FROM rt)
   OR EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid AND d.deptype = 'n'
              AND d.refobjid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass))
ORDER BY 1;
"""


def _install_source():
    import os, re
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'packages', 'python', 'src', 'truss', '_catalog_runtime', 'graph-changes.sql')
    text = open(path).read()
    m = re.search(r'^CREATE FUNCTION truss\.graph_changes_answer\(.*?^END;$', text, re.S | re.M)
    return {} if not m else {'truss.graph_changes_answer(text,oid)': m.group(0).rstrip().rstrip(';') + ';'}


INSTALL_SOURCE = _install_source()


def recreate_statements(rows):
    """rows: output lines of DEPENDENT_FUNCTIONS. Returns SQL that recreates each function with its owner and a public-revoked ACL."""
    out = []
    for line in rows.split('\n'):
        if not line.strip():
            continue
        sig, owner, acl, body = line.split('\t', 3)
        src = INSTALL_SOURCE.get(sig)
        # pg_get_functiondef of a BEGIN ATOMIC body is not a fixed point (graph_changes_answer gains `AS int8` on one
        # column), which would change the definition hash the closure check pins. Recreate those from install source.
        out.append(src if src else body.replace('\x01', '\n').rstrip(';') + ';')
        out.append(f'ALTER FUNCTION {sig} OWNER TO {owner};')
        out.append(f'REVOKE ALL ON FUNCTION {sig} FROM PUBLIC;')
    return '\n'.join(out)
