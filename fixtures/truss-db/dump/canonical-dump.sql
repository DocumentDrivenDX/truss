WITH RECURSIVE
object_ident AS (
  SELECT o.id, coalesce(
    'o/' || o.type_id || '/' || k.key_num || '/' || encode(k.key_bytes, 'hex'),
    'o/' || o.type_id || '#' || row_number() OVER (PARTITION BY o.type_id, k.key_bytes IS NULL ORDER BY o.id)) AS ident
  FROM truss.object AS o
  LEFT JOIN LATERAL (
    SELECT b.key_num, b.key_bytes
    FROM truss.object_key_bucket AS b
    JOIN truss.key_def AS d ON d.type_id = b.type_id AND d.key_num = b.key_num
    WHERE b.object_id = o.id AND b.type_id = o.type_id AND d.is_primary AND d.retired_rev IS NULL
    ORDER BY b.key_num LIMIT 1) AS k ON true
),
edge_ident AS (
  SELECT e.id, 'e/' || e.rel_type_id || '/' || s.ident || '/' || t.ident || '#'
               || row_number() OVER (PARTITION BY e.rel_type_id, e.source_id, e.target_id ORDER BY e.id) AS ident
  FROM truss.edge AS e
  JOIN object_ident AS s ON s.id = e.source_id
  JOIN object_ident AS t ON t.id = e.target_id
),
live_ident AS (
  SELECT id, ident FROM object_ident UNION ALL SELECT id, ident FROM edge_ident
),
graph_id AS (
  SELECT id, ident FROM live_ident
  UNION ALL
  SELECT entity_id, 'gone/' || entity_kind || '#' || dense_rank() OVER (PARTITION BY entity_kind ORDER BY entity_id)
  FROM (SELECT DISTINCT entity_kind, entity_id FROM truss.journal
        WHERE entity_id NOT IN (SELECT id FROM live_ident)) AS gone
),
event_path(n, path) AS (
  VALUES (1, '{identity}'::text[]),
         (2, '{before,identity}'), (3, '{before,source}'), (4, '{before,target}'),
         (5, '{before,ownership,root}'),
         (6, '{after,identity}'), (7, '{after,source}'), (8, '{after,target}'),
         (9, '{after,ownership,root}')
),
envelope AS (
  SELECT j.seq, c.component, c.value
  FROM truss.journal AS j
  CROSS JOIN LATERAL (VALUES ('old_value', j.old_value), ('new_value', j.new_value), ('origin', j.origin))
    AS c(component, value)
  WHERE jsonb_typeof(c.value) = 'object' AND c.value ? 'bytesBase64'
),
event_fold(seq, component, n, doc) AS (
  SELECT seq, component, 0, convert_from(decode(value ->> 'bytesBase64', 'base64'), 'UTF8')::jsonb
  FROM envelope
  UNION ALL
  SELECT f.seq, f.component, p.n,
         CASE WHEN jsonb_typeof(f.doc #> p.path) = 'object' AND (f.doc #> p.path) ? 'id'
              THEN jsonb_set(f.doc, p.path || '{id}'::text[],
                             to_jsonb((SELECT g.ident FROM graph_id AS g
                                       WHERE g.id = ((f.doc #> p.path) ->> 'id')::bigint)))
              ELSE f.doc END
  FROM event_fold AS f JOIN event_path AS p ON p.n = f.n + 1
),
event_value AS (
  SELECT e.seq, e.component,
         (e.value - '{bytesBase64,bytesSha256}'::text[])
           || jsonb_build_object(
                'bytesSha256', encode(sha256(convert_to(regexp_replace(regexp_replace(
                  convert_from(decode(e.value ->> 'bytesBase64', 'base64'), 'UTF8'),
                  '"(seq|xid|sourceEpoch|createdAt|updatedAt|orderedEventDigest)": "[^"]*"', '"\1": ""', 'g'),
                  '"id": "[0-9]+"', '"id": ""', 'g'), 'UTF8')), 'hex'),
                'bytesMasked', '["seq","xid","sourceEpoch","createdAt","updatedAt","orderedEventDigest","id"]'::jsonb,
                'decoded',
                f.doc - '{seq,xid,sourceEpoch}'::text[]
                  #- '{mutationGroup,orderedEventDigest}'
                  #- '{before,createdAt}' #- '{before,updatedAt}'
                  #- '{after,createdAt}' #- '{after,updatedAt}') AS value
  FROM envelope AS e
  JOIN event_fold AS f ON f.seq = e.seq AND f.component = e.component AND f.n = 9
)
SELECT jsonb_build_object(
  'profile', 'truss-canonical-dump/0.1',
  'setting', (
    SELECT coalesce(jsonb_agg(jsonb_build_object('key', s.key, 'value', s.value) ORDER BY s.key), '[]')
    FROM truss.setting AS s),
  'schema_head', (
    SELECT coalesce(jsonb_agg(jsonb_build_object('id', h.id::text, 'rev', h.rev::text) ORDER BY h.id), '[]')
    FROM truss.schema_head AS h),
  'schema_rev', (
    SELECT coalesce(jsonb_agg(jsonb_build_object('rev', r.rev::text, 'origin', r.origin) ORDER BY r.rev), '[]')
    FROM truss.schema_rev AS r),
  'schema_doc', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'rev', d.rev::text, 'ord', d.ord::text, 'doc_id', d.doc_id, 'doc_revision', d.doc_revision,
      'umf_version', d.umf_version, 'content_sha256', d.content_sha256, 'document', d.document,
      'validation', d.validation) ORDER BY d.rev, d.ord), '[]')
    FROM truss.schema_doc AS d),
  'schema_change', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'rev', c.rev::text, 'seq', c.seq::text, 'kind', c.kind, 'def_id', c.def_id::text,
      'before', c.before, 'after', c.after) ORDER BY c.rev, c.seq), '[]')
    FROM truss.schema_change AS c),
  'type_def', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'type_id', t.type_id::text, 'document_id', t.document_id, 'module', t.module, 'element', t.element,
      'kind', t.kind, 'provisional', t.provisional, 'since_rev', t.since_rev::text, 'doc_ord', t.doc_ord::text,
      'retired_rev', t.retired_rev::text, 'lineage_profile', t.lineage_profile,
      'lineage_bytes', encode(t.lineage_bytes, 'hex'), 'lineage_sha256', encode(t.lineage_sha256, 'hex'),
      'definition_source_kind', t.definition_source_kind, 'definition_rev', t.definition_rev::text,
      'definition_doc_ord', t.definition_doc_ord::text, 'definition_document_id', t.definition_document_id,
      'binding_source_rev', t.binding_source_rev::text, 'binding_source_pointer', t.binding_source_pointer,
      'binding_source_bytes', encode(t.binding_source_bytes, 'hex')) ORDER BY t.type_id), '[]')
    FROM truss.type_def AS t),
  'prop_def', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'prop_id', p.prop_id::text, 'type_id', p.type_id::text, 'element', p.element, 'name', p.name,
      'scalar_type', p.scalar_type, 'nullability', p.nullability, 'cardinality', p.cardinality,
      'facets', p.facets, 'item', p.item, 'home', p.home, 'since_rev', p.since_rev::text,
      'doc_ord', p.doc_ord::text, 'retired_rev', p.retired_rev::text,
      'definition_source_kind', p.definition_source_kind, 'definition_rev', p.definition_rev::text,
      'definition_doc_ord', p.definition_doc_ord::text, 'definition_document_id', p.definition_document_id,
      'binding_source_rev', p.binding_source_rev::text, 'binding_source_pointer', p.binding_source_pointer,
      'binding_source_bytes', encode(p.binding_source_bytes, 'hex'),
      'declaration_module', p.declaration_module, 'native_temporal', p.native_temporal) ORDER BY p.prop_id), '[]')
    FROM truss.prop_def AS p),
  'rel_def', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'rel_type_id', r.rel_type_id::text, 'document_id', r.document_id, 'module', r.module, 'rel_id', r.rel_id,
      'name', r.name, 'source_min', r.source_min::text, 'source_max', r.source_max::text,
      'target_min', r.target_min::text, 'target_max', r.target_max::text, 'lifecycle', r.lifecycle,
      'directed', r.directed, 'target_key', r.target_key, 'composition', r.composition,
      'assoc_type_id', r.assoc_type_id::text, 'inverse', r.inverse, 'since_rev', r.since_rev::text,
      'doc_ord', r.doc_ord::text, 'retired_rev', r.retired_rev::text,
      'definition_source_kind', r.definition_source_kind, 'definition_rev', r.definition_rev::text,
      'definition_doc_ord', r.definition_doc_ord::text, 'definition_document_id', r.definition_document_id,
      'binding_source_rev', r.binding_source_rev::text, 'binding_source_pointer', r.binding_source_pointer,
      'binding_source_bytes', encode(r.binding_source_bytes, 'hex')) ORDER BY r.rel_type_id), '[]')
    FROM truss.rel_def AS r),
  'rel_endpoint', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'rel_type_id', e.rel_type_id::text, 'source_type', e.source_type::text, 'target_type', e.target_type::text)
      ORDER BY e.rel_type_id, e.source_type, e.target_type), '[]')
    FROM truss.rel_endpoint AS e),
  'relationship_lineage', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'rel_type_id', l.rel_type_id::text, 'lineage_category', l.lineage_category,
      'identity_profile', l.identity_profile,
      'original_identity_bytes', encode(l.original_identity_bytes, 'hex'),
      'identity_sha256', encode(l.identity_sha256, 'hex')) ORDER BY l.rel_type_id), '[]')
    FROM truss.relationship_lineage AS l),
  'key_def', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'type_id', k.type_id::text, 'key_id', k.key_id, 'key_num', k.key_num::text,
      'prop_ids', to_jsonb(k.prop_ids::text[]), 'is_primary', k.is_primary, 'since_rev', k.since_rev::text,
      'retired_rev', k.retired_rev::text, 'definition_source_kind', k.definition_source_kind,
      'definition_rev', k.definition_rev::text, 'definition_doc_ord', k.definition_doc_ord::text,
      'definition_document_id', k.definition_document_id, 'binding_source_rev', k.binding_source_rev::text,
      'binding_source_pointer', k.binding_source_pointer,
      'binding_source_bytes', encode(k.binding_source_bytes, 'hex')) ORDER BY k.type_id, k.key_id), '[]')
    FROM truss.key_def AS k),
  'module_access', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'document_id', m.document_id, 'module', m.module, 'reader_role', m.reader_role,
      'writer_role', m.writer_role) ORDER BY m.document_id, m.module), '[]')
    FROM truss.module_access AS m),
  'object', (
    SELECT coalesce(jsonb_object_agg(g.ident, jsonb_build_object(
      'type_id', o.type_id::text, 'props', o.props, 'retained', o.retained,
      'root_id', rg.ident, 'root_type', o.root_type::text, 'rev', o.rev::text, 'ver', o.ver::text)), '{}')
    FROM truss.object AS o
    JOIN graph_id AS g ON g.id = o.id
    LEFT JOIN graph_id AS rg ON rg.id = o.root_id),
  'edge', (
    SELECT coalesce(jsonb_object_agg(g.ident, jsonb_build_object(
      'rel_type_id', e.rel_type_id::text, 'source_id', sg.ident, 'source_type', e.source_type::text,
      'target_id', tg.ident, 'target_type', e.target_type::text, 'props', e.props, 'order_key', e.order_key,
      'rev', e.rev::text, 'ver', e.ver::text, 'retained', e.retained)), '{}')
    FROM truss.edge AS e
    JOIN graph_id AS g ON g.id = e.id
    LEFT JOIN graph_id AS sg ON sg.id = e.source_id
    LEFT JOIN graph_id AS tg ON tg.id = e.target_id),
  'object_key', (
    SELECT coalesce(jsonb_object_agg(
      b.type_id || '/' || b.key_num || '/' || encode(b.key_bytes, 'hex'), g.ident), '{}')
    FROM truss.object_key_bucket AS b
    LEFT JOIN graph_id AS g ON g.id = b.object_id),
  'object_key_reservation', (
    SELECT coalesce(jsonb_object_agg((ns ->> 'typeId') || '/' || (ns ->> 'keyNumber') || '/' || key, true), '{}')
    FROM (SELECT convert_from(namespace_bytes, 'UTF8')::jsonb AS ns, encode(key_bytes, 'hex') AS key
          FROM truss.object_key_reservation_bucket) AS r),
  'key_tombstone', (
    SELECT coalesce(jsonb_object_agg(
      t.entity_kind || '/' || t.type_id || '/' || t.key_num || '/' || t.k,
      jsonb_build_object('entity_id', g.ident, 'ver', t.ver::text)), '{}')
    FROM truss.key_tombstone AS t
    LEFT JOIN graph_id AS g ON g.id = t.entity_id),
  'record_source', (
    SELECT coalesce(jsonb_object_agg(g.ident, jsonb_build_object(
      'entity_kind', s.entity_kind, 'load_id', s.load_id, 'source', s.source)), '{}')
    FROM truss.record_source AS s
    LEFT JOIN graph_id AS g ON g.id = s.entity_id),
  'journal', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'seq', j.ord, 'entity_kind', j.entity_kind, 'entity_id', g.ident, 'entity_type', j.entity_type::text,
      'ver', j.ver::text, 'op', j.op, 'prop_id', j.prop_id::text, 'rev', j.rev::text,
      'old_value', coalesce(ov.value, j.old_value), 'new_value', coalesce(nv.value, j.new_value),
      'origin', coalesce(og.value, j.origin)) ORDER BY j.seq), '[]')
    FROM (SELECT *, (row_number() OVER (ORDER BY seq))::text AS ord FROM truss.journal) AS j
    LEFT JOIN graph_id AS g ON g.id = j.entity_id
    LEFT JOIN event_value AS ov ON ov.seq = j.seq AND ov.component = 'old_value'
    LEFT JOIN event_value AS nv ON nv.seq = j.seq AND nv.component = 'new_value'
    LEFT JOIN event_value AS og ON og.seq = j.seq AND og.component = 'origin')
) AS dump
