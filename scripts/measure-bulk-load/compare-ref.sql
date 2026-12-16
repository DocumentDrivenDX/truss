-- Compare the rows a bulk load published (truss.*) with the rows ApplyBatch wrote for the same corpus (ref.*, a
-- snapshot taken before the store was emptied). Ids differ by design; rows are matched by item kind, type and key bytes.
SELECT 'items_new=' || (SELECT count(*) FROM truss.graph_copy_item) || ' items_ref=' || (SELECT count(*) FROM ref.graph_copy_item);
SELECT 'item_text_equal=' || count(*) FILTER (WHERE n.item = r.item AND n.live = r.live AND n.version = r.version) || ' of ' || count(*)
 FROM truss.graph_copy_item n JOIN ref.graph_copy_item r USING (kind, type_id, key_bytes);
SELECT 'object_props_equal=' || count(*) FILTER (WHERE no.props = ro.props AND no.type_id = ro.type_id AND no.rev = ro.rev AND no.ver = ro.ver AND no.retained IS NOT DISTINCT FROM ro.retained) || ' of ' || count(*)
 FROM truss.graph_copy_item n JOIN ref.graph_copy_item r USING (kind, type_id, key_bytes)
 JOIN truss.object no ON no.id = n.object_id JOIN ref.object ro ON ro.id = r.object_id;
SELECT 'bucket_equal=' || count(*) FILTER (WHERE nb.namespace_bytes = rb.namespace_bytes AND nb.key_bytes = rb.key_bytes AND nb.original_context_bytes = rb.original_context_bytes AND nb.key_num = rb.key_num AND nb.type_id = rb.type_id) || ' of ' || count(*)
 FROM truss.graph_copy_item n JOIN ref.graph_copy_item r USING (kind, type_id, key_bytes)
 JOIN truss.object_key_bucket nb ON nb.object_id = n.object_id JOIN ref.object_key_bucket rb ON rb.object_id = r.object_id;
SELECT 'guard_rows_equal=' || (SELECT count(*) FROM truss.key_bucket_guard n JOIN ref.key_bucket_guard r USING (namespace_sha256, key_sha256)) || ' of ' || (SELECT count(*) FROM ref.key_bucket_guard);
SELECT 'edge_equal=' || count(*) FILTER (WHERE (ne.rel_type_id, ne.source_type, ne.target_type, ne.order_key, ne.ver, ne.props, ne.retained) IS NOT DISTINCT FROM (re.rel_type_id, re.source_type, re.target_type, re.order_key, re.ver, re.props, re.retained)
   AND nsb.key_bytes = rsb.key_bytes AND ntb.key_bytes = rtb.key_bytes) || ' of ' || count(*)
 FROM truss.graph_copy_item n JOIN ref.graph_copy_item r USING (kind, type_id, key_bytes)
 JOIN truss.edge ne ON ne.id = n.edge_id JOIN ref.edge re ON re.id = r.edge_id
 JOIN truss.object_key_bucket nsb ON nsb.object_id = ne.source_id JOIN ref.object_key_bucket rsb ON rsb.object_id = re.source_id
 JOIN truss.object_key_bucket ntb ON ntb.object_id = ne.target_id JOIN ref.object_key_bucket rtb ON rtb.object_id = re.target_id
 WHERE n.kind = 'link';
