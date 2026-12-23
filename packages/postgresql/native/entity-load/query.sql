CREATE FUNCTION truss.query_object_load_id(binding jsonb,selected_type int,selected_id bigint)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' AS $$
DECLARE selected_load text;
BEGIN
 PERFORM truss.query_object_attribution(binding,selected_type,selected_id);
 SELECT load_id INTO selected_load FROM truss.record_source
  WHERE entity_kind='o' AND entity_id=selected_id;
 PERFORM truss.query_scope(binding);
 RETURN jsonb_build_object('_load_id',selected_load);
END;
$$;
REVOKE ALL ON FUNCTION truss.query_object_load_id(jsonb,int,bigint) FROM PUBLIC;
