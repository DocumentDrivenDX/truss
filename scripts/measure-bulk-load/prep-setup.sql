-- Run as the store superuser inside a COPY of a loaded measurement store (never a real store).
-- Stages the authored documents of the loaded store as a plain table, the way a bulk
-- loader would COPY them in, and creates the empty output table.
CREATE SCHEMA IF NOT EXISTS bulk_scratch;
DROP TABLE IF EXISTS bulk_scratch.stage, bulk_scratch.prep;
CREATE UNLOGGED TABLE bulk_scratch.stage AS
 SELECT (row_number() OVER (ORDER BY key_sha256))::int AS seq,
        item::jsonb->'node'->'key' AS key_cells, item::jsonb->'node'->'values' AS vals
 FROM truss.graph_copy_item WHERE kind = 'node' AND live;
CREATE UNIQUE INDEX ON bulk_scratch.stage (seq);
CREATE UNLOGGED TABLE bulk_scratch.prep (seq int, key_bytes bytea, key_transport bytea, props jsonb, item text, bad text[]);
SELECT count(*) AS staged FROM bulk_scratch.stage;
