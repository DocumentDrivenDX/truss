-- SQL half of the audit: counts, orphans, duplicates, guard hashes and the columns the loader writes. Each line is
-- 'check_name count'; a clean store prints 0 for every check except the 'rows_*' lines, which print counts.
-- :receipt_items is the item count the load recorded at its end (0 = no receipt: the check is skipped).
SELECT 'rows_object ' || count(*) FROM truss.object;
SELECT 'rows_item ' || count(*) FROM truss.graph_copy_item;
SELECT 'rows_bucket ' || count(*) FROM truss.object_key_bucket;
SELECT 'rows_guard ' || count(*) FROM truss.key_bucket_guard;
SELECT 'rows_edge ' || count(*) FROM truss.edge;
SELECT 'receipt_item_count_differs ' || CASE WHEN :receipt_items = 0 THEN 0 ELSE abs((SELECT count(*) FROM truss.graph_copy_item) - :receipt_items) END;
SELECT 'count_item_ne_object ' || abs((SELECT count(*) FROM truss.graph_copy_item) - (SELECT count(*) FROM truss.object));
SELECT 'count_bucket_ne_object ' || abs((SELECT count(*) FROM truss.object_key_bucket) - (SELECT count(*) FROM truss.object));
SELECT 'count_guard_ne_bucket ' || abs((SELECT count(*) FROM truss.key_bucket_guard) - (SELECT count(*) FROM truss.object_key_bucket));
SELECT 'count_edge_ne_link_items ' || abs((SELECT count(*) FROM truss.edge) - (SELECT count(*) FROM truss.graph_copy_item WHERE kind = 'link'));
SELECT 'orphan_item_without_object ' || count(*) FROM truss.graph_copy_item i WHERE NOT EXISTS (SELECT 1 FROM truss.object o WHERE o.id = i.object_id);
SELECT 'orphan_object_without_item ' || count(*) FROM truss.object o WHERE NOT EXISTS (SELECT 1 FROM truss.graph_copy_item i WHERE i.object_id = o.id);
SELECT 'orphan_object_without_bucket ' || count(*) FROM truss.object o WHERE NOT EXISTS (SELECT 1 FROM truss.object_key_bucket b WHERE b.object_id = o.id);
SELECT 'orphan_bucket_without_object ' || count(*) FROM truss.object_key_bucket b WHERE NOT EXISTS (SELECT 1 FROM truss.object o WHERE o.id = b.object_id);
SELECT 'orphan_bucket_without_guard ' || count(*) FROM truss.object_key_bucket b WHERE NOT EXISTS (SELECT 1 FROM truss.key_bucket_guard g
  WHERE g.namespace_sha256 = sha256(b.namespace_bytes) AND g.key_sha256 = sha256(b.key_bytes));
SELECT 'orphan_guard_without_bucket ' || count(*) FROM truss.key_bucket_guard g WHERE NOT EXISTS (SELECT 1 FROM truss.object_key_bucket b
  WHERE g.namespace_sha256 = sha256(b.namespace_bytes) AND g.key_sha256 = sha256(b.key_bytes));
SELECT 'orphan_edge_end_missing ' || count(*) FROM truss.edge e WHERE NOT EXISTS (SELECT 1 FROM truss.object o WHERE o.id = e.source_id) OR NOT EXISTS (SELECT 1 FROM truss.object o WHERE o.id = e.target_id);
SELECT 'orphan_link_item_without_edge ' || count(*) FROM truss.graph_copy_item i WHERE i.kind = 'link' AND NOT EXISTS (SELECT 1 FROM truss.edge e WHERE e.id = i.edge_id);
SELECT 'duplicate_bucket_key ' || count(*) FROM (SELECT 1 FROM truss.object_key_bucket GROUP BY namespace_bytes, key_bytes HAVING count(*) > 1) d;
SELECT 'duplicate_item_key ' || count(*) FROM (SELECT 1 FROM truss.graph_copy_item GROUP BY kind, type_id, key_bytes HAVING count(*) > 1) d;
SELECT 'item_key_ne_bucket_key ' || count(*) FROM truss.graph_copy_item i JOIN truss.object_key_bucket b ON b.object_id = i.object_id
  WHERE b.key_bytes <> convert_to('umf-key-tuple-v1:hex:' || encode(i.key_bytes, 'hex'), 'UTF8');
SELECT 'edge_end_type_differs ' || count(*) FROM truss.edge e JOIN truss.object s ON s.id = e.source_id JOIN truss.object t ON t.id = e.target_id
  WHERE s.type_id <> e.source_type OR t.type_id <> e.target_type;
SELECT 'column_values_unexpected ' || count(*) FROM truss.object o WHERE o.ver <> 1 OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.created_at <> o.updated_at
  OR o.rev <> (SELECT rev FROM truss.schema_head);
SELECT 'item_columns_unexpected ' || count(*) FROM truss.graph_copy_item i WHERE NOT i.live OR i.version <> 1
  OR i.xid <> (SELECT xid FROM truss.graph_copy_item ORDER BY object_id LIMIT 1);
