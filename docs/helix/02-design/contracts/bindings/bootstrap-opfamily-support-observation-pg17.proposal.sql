SELECT o.tableoid::pg_catalog.oid::pg_catalog.text AS catalog_class_oid,
       o.oid::pg_catalog.text AS object_oid,
       o.amprocfamily::pg_catalog.text AS family_oid,
       o.amproc::pg_catalog.oid::pg_catalog.text AS support_routine_oid,
       pg_catalog.to_jsonb(o)::pg_catalog.text AS original_catalog_row_json
FROM pg_catalog.pg_amproc AS o
WHERE o.amprocfamily = ANY($1::pg_catalog.oid[])
ORDER BY o.oid;
