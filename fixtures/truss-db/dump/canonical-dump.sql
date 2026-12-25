WITH RECURSIVE
graph_id AS (
  SELECT id, (row_number() OVER (ORDER BY id))::text AS ord
  FROM (SELECT id FROM truss.object UNION ALL SELECT id FROM truss.edge) AS ids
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
                             to_jsonb((SELECT g.ord FROM graph_id AS g
                                       WHERE g.id = ((f.doc #> p.path) ->> 'id')::bigint)))
              ELSE f.doc END
  FROM event_fold AS f JOIN event_path AS p ON p.n = f.n + 1
),
event_value AS (
  SELECT e.seq, e.component,
         (e.value - '{bytesBase64,bytesSha256}'::text[])
           || jsonb_build_object('decoded',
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
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'id', g.ord, 'type_id', o.type_id::text, 'props', o.props, 'retained', o.retained,
      'root_id', rg.ord, 'root_type', o.root_type::text, 'rev', o.rev::text, 'ver', o.ver::text)
      ORDER BY o.id), '[]')
    FROM truss.object AS o
    JOIN graph_id AS g ON g.id = o.id
    LEFT JOIN graph_id AS rg ON rg.id = o.root_id),
  'edge', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'id', g.ord, 'rel_type_id', e.rel_type_id::text, 'source_id', sg.ord, 'source_type', e.source_type::text,
      'target_id', tg.ord, 'target_type', e.target_type::text, 'props', e.props, 'order_key', e.order_key,
      'rev', e.rev::text, 'ver', e.ver::text, 'retained', e.retained) ORDER BY e.id), '[]')
    FROM truss.edge AS e
    JOIN graph_id AS g ON g.id = e.id
    LEFT JOIN graph_id AS sg ON sg.id = e.source_id
    LEFT JOIN graph_id AS tg ON tg.id = e.target_id),
  'object_key', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'type_id', b.type_id::text, 'key_num', b.key_num::text, 'object_id', g.ord,
      'key', encode(b.key_bytes, 'hex')) ORDER BY b.type_id, b.key_num, b.key_bytes), '[]')
    FROM truss.object_key_bucket AS b
    LEFT JOIN graph_id AS g ON g.id = b.object_id),
  'object_key_reservation', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'type_id', ns ->> 'typeId', 'key_num', ns ->> 'keyNumber', 'key', key)
      ORDER BY (ns ->> 'typeId')::bigint, (ns ->> 'keyNumber')::bigint, key), '[]')
    FROM (SELECT convert_from(namespace_bytes, 'UTF8')::jsonb AS ns, encode(key_bytes, 'hex') AS key
          FROM truss.object_key_reservation_bucket) AS r),
  'key_tombstone', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'entity_kind', t.entity_kind, 'type_id', t.type_id::text, 'key_num', t.key_num::text, 'k', t.k,
      'entity_id', g.ord, 'ver', t.ver::text) ORDER BY t.entity_kind, t.type_id, t.key_num, t.k), '[]')
    FROM truss.key_tombstone AS t
    LEFT JOIN graph_id AS g ON g.id = t.entity_id),
  'record_source', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'entity_kind', s.entity_kind, 'entity_id', g.ord, 'load_id', s.load_id, 'source', s.source)
      ORDER BY s.entity_kind, s.entity_id), '[]')
    FROM truss.record_source AS s
    LEFT JOIN graph_id AS g ON g.id = s.entity_id),
  'journal', (
    SELECT coalesce(jsonb_agg(jsonb_build_object(
      'seq', j.ord, 'entity_kind', j.entity_kind, 'entity_id', g.ord, 'entity_type', j.entity_type::text,
      'ver', j.ver::text, 'op', j.op, 'prop_id', j.prop_id::text, 'rev', j.rev::text,
      'old_value', coalesce(ov.value, j.old_value), 'new_value', coalesce(nv.value, j.new_value),
      'origin', coalesce(og.value, j.origin)) ORDER BY j.seq), '[]')
    FROM (SELECT *, (row_number() OVER (ORDER BY seq))::text AS ord FROM truss.journal) AS j
    LEFT JOIN graph_id AS g ON g.id = j.entity_id
    LEFT JOIN event_value AS ov ON ov.seq = j.seq AND ov.component = 'old_value'
    LEFT JOIN event_value AS nv ON nv.seq = j.seq AND nv.component = 'new_value'
    LEFT JOIN event_value AS og ON og.seq = j.seq AND og.component = 'origin')
) AS dump
