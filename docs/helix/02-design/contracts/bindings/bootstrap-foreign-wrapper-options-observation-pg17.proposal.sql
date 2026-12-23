SELECT c.tableoid::pg_catalog.oid::pg_catalog.text AS catalog_class_oid,
       c.oid::pg_catalog.text AS original_object_oid,
       c.fdwoptions::pg_catalog.text AS options_native_text,
       pg_catalog.array_dims(c.fdwoptions) AS options_native_dimensions
FROM pg_catalog.pg_foreign_data_wrapper AS c
WHERE c.oid = ANY($1::pg_catalog.oid[])
ORDER BY c.oid;
