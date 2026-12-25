DROP SCHEMA IF EXISTS ref CASCADE;
CREATE SCHEMA ref;
CREATE TABLE ref.object AS SELECT * FROM truss.object;
CREATE TABLE ref.edge AS SELECT * FROM truss.edge;
CREATE TABLE ref.graph_copy_item AS SELECT * FROM truss.graph_copy_item;
CREATE TABLE ref.object_key_bucket AS SELECT * FROM truss.object_key_bucket;
CREATE TABLE ref.key_bucket_guard AS SELECT * FROM truss.key_bucket_guard;
