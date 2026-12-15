-- usage: psql -v lo=1 -v hi=100000 -f prep-range.sql
-- Validate every authored cell, derive the key, and render the item text with the
-- installed UMF functions, set-based, for documents lo..hi. Same functions the
-- per-entry loops of graph_apply_batch call; no semantics are reimplemented.
\timing off
SELECT clock_timestamp() AS t0 \gset
INSERT INTO bulk_scratch.prep
SELECT s.seq, kb.key_bytes,
       convert_to('umf-key-tuple-v1:hex:' || encode(kb.key_bytes, 'hex'), 'UTF8'),
       v.props || (SELECT jsonb_object_agg(p.prop_id::text, s.key_cells->(p.ord::int - 1))
                   FROM unnest(t.prop_ids) WITH ORDINALITY p(prop_id, ord)),
       truss.runtime_graph_copy_item_text('node',
         jsonb_build_object('type', jsonb_build_array(t.document_id, t.module, t.element),
                            'key', s.key_cells, 'values', v.named), 1),
       v.invalid
FROM bulk_scratch.stage s
CROSS JOIN (SELECT t.type_id, t.document_id, t.module, t.element, k.key_num, k.prop_ids
            FROM truss.type_def t JOIN truss.key_def k USING (type_id)
            WHERE t.element = 'Document' AND k.is_primary AND k.retired_rev IS NULL) t
CROSS JOIN LATERAL truss.runtime_graph_batch_values(t.type_id, t.prop_ids, s.vals) v
CROSS JOIN LATERAL (SELECT truss.runtime_graph_replace_key(t.type_id, t.key_num, s.key_cells) AS key_bytes) kb
WHERE s.seq BETWEEN :lo AND :hi;
SELECT 'RANGE ' || :lo || '-' || :hi || ' ' || round(extract(epoch FROM clock_timestamp() - :'t0')::numeric, 2);
