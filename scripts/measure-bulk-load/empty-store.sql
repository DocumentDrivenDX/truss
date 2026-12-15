-- Empty the graph of a SCRATCH COPY of a loaded store (never a real store): disable the guard triggers,
-- TRUNCATE the five written tables and their referencing tables, restore every trigger to its recorded state.
CREATE TEMP TABLE trg AS SELECT tgrelid::regclass AS rel, tgname, tgenabled FROM pg_trigger
 WHERE NOT tgisinternal AND tgrelid IN ('truss.object'::regclass,'truss.edge'::regclass,'truss.object_key_bucket'::regclass,'truss.key_bucket_guard'::regclass,'truss.graph_copy_item'::regclass,'truss.object_key_reservation_bucket'::regclass);
SELECT format('ALTER TABLE %s DISABLE TRIGGER %I', rel, tgname) FROM trg \gexec
TRUNCATE truss.object, truss.edge, truss.object_key_bucket, truss.key_bucket_guard, truss.graph_copy_item, truss.edge_limit, truss.object_key_reservation_bucket;
SELECT format('ALTER TABLE %s %s TRIGGER %I', rel, CASE tgenabled WHEN 'A' THEN 'ENABLE ALWAYS' WHEN 'R' THEN 'ENABLE REPLICA' ELSE 'ENABLE' END, tgname) FROM trg \gexec
VACUUM truss.object, truss.edge, truss.object_key_bucket, truss.key_bucket_guard, truss.graph_copy_item;
