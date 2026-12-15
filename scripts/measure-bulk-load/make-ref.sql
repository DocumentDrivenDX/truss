-- Snapshot the five written tables of a store that ApplyBatch loaded (bulk-client load), as schema ref, so that
-- compare-ref.sql can compare a bulk load of the same corpus with it. Run on the SCRATCH store BEFORE empty-store.sql.
-- usage: psql ... -f make-ref.sql      (then empty-store.sql, then the bulk load, then compare-ref.sql)
DROP SCHEMA IF EXISTS ref CASCADE;
CREATE SCHEMA ref;
CREATE TABLE ref.object AS SELECT * FROM truss.object;
CREATE TABLE ref.edge AS SELECT * FROM truss.edge;
CREATE TABLE ref.graph_copy_item AS SELECT * FROM truss.graph_copy_item;
CREATE TABLE ref.object_key_bucket AS SELECT * FROM truss.object_key_bucket;
CREATE TABLE ref.key_bucket_guard AS SELECT * FROM truss.key_bucket_guard;
