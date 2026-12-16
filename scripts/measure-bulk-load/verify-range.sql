-- usage: psql -v lo=ID -v hi=ID -f verify-range.sql
-- The comparison of runtime_graph_copy_verify_rows (rebuild each item from stored object,
-- key bucket and definition rows and compare with the checked text), with the expected
-- side read from the stored rows instead of a jsonb delta. Counts mismatches; 0 is clean.
-- Timing it over disjoint id ranges shows how verification divides across sessions.
SELECT max(rev) AS rev FROM truss.object \gset
SELECT clock_timestamp() AS t0 \gset
WITH delta AS MATERIALIZED (
 SELECT 'node'::text AS kind, 'created'::text AS change, i.type_id, i.type_id AS record_type, b.key_num,
        i.key_bytes, i.object_id, NULL::bigint AS edge_id, NULL::bigint AS source_id, NULL::int AS source_type,
        NULL::bigint AS target_id, NULL::int AS target_type, i.version, i.item, o.props,
        b.namespace_bytes, b.key_bytes AS key_transport
 FROM truss.graph_copy_item i
 JOIN truss.object o ON (o.id, o.type_id) = (i.object_id, i.type_id)
 JOIN truss.object_key_bucket b ON (b.object_id, b.type_id) = (i.object_id, i.type_id)
 WHERE i.kind = 'node' AND i.live AND i.object_id BETWEEN :lo AND :hi
), revision AS (SELECT :rev::int AS r)
SELECT 'RANGE ' || :lo || '-' || :hi || ' mismatches=' || count(*) || ' ' || round(extract(epoch FROM clock_timestamp() - :'t0')::numeric, 2)
FROM delta d CROSS JOIN revision
  LEFT JOIN truss.object o ON (o.id,o.type_id)=(d.object_id,d.record_type) AND o.id BETWEEN :lo AND :hi
  LEFT JOIN truss.object_key_bucket b ON (b.object_id,b.type_id)=(d.object_id,d.record_type) AND b.object_id BETWEEN :lo AND :hi
  LEFT JOIN truss.type_def t ON t.type_id=o.type_id
  LEFT JOIN truss.key_def k ON (k.type_id,k.key_num)=(t.type_id,d.key_num)
  WHERE o.props IS DISTINCT FROM d.props OR o.rev IS DISTINCT FROM revision.r OR o.ver IS DISTINCT FROM d.version
    OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.root_type IS NOT NULL
    OR b.key_num IS DISTINCT FROM d.key_num OR b.namespace_bytes IS DISTINCT FROM d.namespace_bytes
    OR b.key_bytes IS DISTINCT FROM d.key_transport
    OR b.original_context_bytes IS DISTINCT FROM convert_to('{"profile":"truss-graph-copy-key/0.1"}','UTF8')
    OR jsonb_build_object(d.kind,jsonb_build_object(
     'type',jsonb_build_array(t.document_id,t.module,t.element),
     'key',(SELECT jsonb_agg(o.props->i.prop_id::text ORDER BY i.ord)
      FROM unnest(k.prop_ids) WITH ORDINALITY i(prop_id,ord)),
     'values',coalesce((SELECT jsonb_object_agg(p.name,o.props->p.prop_id::text)
      FROM truss.prop_def p WHERE p.type_id=t.type_id AND p.retired_rev IS NULL
       AND NOT p.prop_id=ANY(k.prop_ids) AND o.props ? p.prop_id::text),'{}'),
     'version',o.ver::text))::text IS DISTINCT FROM d.item;
