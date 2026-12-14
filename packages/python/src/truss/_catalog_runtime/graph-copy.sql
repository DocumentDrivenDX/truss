-- SPDX-License-Identifier: MIT OR Apache-2.0
-- Copy-store installation, catalog and write boundary (CONTRACT-016).
UPDATE truss.setting
 SET value=to_jsonb(coalesce(nullif(current_setting('truss.install_key_reuse',true),''),'forbid'))
 WHERE key='key_reuse';

DO $$
BEGIN
 IF (SELECT value FROM truss.setting WHERE key='key_reuse') NOT IN ('"forbid"','"allow"') THEN
  RAISE EXCEPTION 'key_reuse must be forbid or allow' USING ERRCODE='22023';
 END IF;
END;
$$;

CREATE TABLE truss.graph_copy_state (
 singleton boolean PRIMARY KEY CHECK(singleton),
 epoch uuid NOT NULL,
 scopes jsonb NOT NULL,
 modules jsonb NOT NULL,
 last_replace_xid xid8,
 write_xid xid8,
 writing boolean NOT NULL);
INSERT INTO truss.graph_copy_state VALUES(true,gen_random_uuid(),'{}','[]',NULL,NULL,false);

CREATE TABLE truss.graph_copy_item (
 kind text NOT NULL CHECK(kind IN ('node','link')),
 type_id int NOT NULL,
 key_sha256 bytea GENERATED ALWAYS AS (sha256(key_bytes)) STORED,
 key_bytes bytea NOT NULL,
 live boolean NOT NULL,
 object_id bigint,
 edge_id bigint,
 version bigint NOT NULL,
 xid xid8 NOT NULL,
 item text NOT NULL,
 PRIMARY KEY(kind,type_id,key_sha256));
CREATE INDEX graph_copy_item_xid ON truss.graph_copy_item(xid);

CREATE FUNCTION truss.runtime_is_copy_store() RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT value='"allow"'::jsonb FROM truss.setting WHERE key='key_reuse';
$$;
REVOKE ALL ON FUNCTION truss.runtime_is_copy_store() FROM PUBLIC;

CREATE FUNCTION truss.runtime_require_history() RETURNS void
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF truss.runtime_is_copy_store() THEN
  RAISE EXCEPTION 'this store keeps no history' USING ERRCODE='0A000';
 END IF;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_require_history() FROM PUBLIC;

CREATE FUNCTION truss.runtime_copy_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE xid xid8;
BEGIN
 IF TG_TABLE_NAME='setting' THEN
  IF TG_OP='TRUNCATE' OR OLD.key='key_reuse' OR (TG_OP='UPDATE' AND NEW.key='key_reuse') THEN
   RAISE EXCEPTION 'key_reuse is fixed at installation' USING ERRCODE='55000';
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
 END IF;
 IF NOT truss.runtime_is_copy_store() THEN
  IF TG_TABLE_NAME IN ('graph_copy_state','graph_copy_item') THEN
   RAISE EXCEPTION 'copy store required' USING ERRCODE='0A000';
  END IF;
  IF TG_LEVEL='STATEMENT' THEN RETURN NULL; END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
 END IF;

 xid:=pg_current_xact_id_if_assigned();
 IF TG_TABLE_NAME='graph_copy_state' AND TG_OP='UPDATE' THEN
  IF NEW.singleton IS NOT DISTINCT FROM OLD.singleton AND (
   (NOT OLD.writing AND NEW.epoch IS NOT NULL AND NEW.epoch IS DISTINCT FROM OLD.epoch
    AND ROW(NEW.scopes,NEW.modules,NEW.last_replace_xid,NEW.write_xid,NEW.writing)
      IS NOT DISTINCT FROM ROW(OLD.scopes,OLD.modules,OLD.last_replace_xid,OLD.write_xid,OLD.writing))
   OR (OLD.last_replace_xid IS NULL AND jsonb_typeof(NEW.scopes)='object' AND jsonb_typeof(NEW.modules)='array'
    AND ROW(NEW.scopes,NEW.modules) IS DISTINCT FROM ROW(OLD.scopes,OLD.modules)
    AND ROW(NEW.epoch,NEW.last_replace_xid,NEW.write_xid,NEW.writing)
      IS NOT DISTINCT FROM ROW(OLD.epoch,OLD.last_replace_xid,OLD.write_xid,OLD.writing))
   OR (ROW(NEW.epoch,NEW.scopes,NEW.modules) IS NOT DISTINCT FROM ROW(OLD.epoch,OLD.scopes,OLD.modules)
    AND ((NEW.writing AND NEW.write_xid=xid AND OLD.write_xid IS DISTINCT FROM xid
      AND NEW.last_replace_xid=greatest(OLD.last_replace_xid,xid))
      OR (OLD.writing AND NOT NEW.writing AND OLD.write_xid=xid AND NEW.write_xid=xid
       AND NEW.last_replace_xid=OLD.last_replace_xid)))
  ) THEN RETURN NEW; END IF;
 ELSIF TG_TABLE_NAME IN ('object','edge','object_key_bucket','key_bucket_guard','graph_copy_item')
   AND TG_OP<>'TRUNCATE' AND EXISTS(
    SELECT FROM truss.graph_copy_state WHERE singleton AND writing AND write_xid=xid) THEN
  RETURN NULL;
 END IF;
 RAISE EXCEPTION 'copy-store writes require a guarded graph writer' USING ERRCODE='0A000';
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_copy_guard() FROM PUBLIC;

CREATE TRIGGER runtime_copy_setting BEFORE UPDATE OR DELETE ON truss.setting
 FOR EACH ROW EXECUTE FUNCTION truss.runtime_copy_guard();
ALTER TABLE truss.setting ENABLE ALWAYS TRIGGER runtime_copy_setting;
CREATE TRIGGER runtime_copy_setting_truncate BEFORE TRUNCATE ON truss.setting
 FOR EACH STATEMENT EXECUTE FUNCTION truss.runtime_copy_guard();
ALTER TABLE truss.setting ENABLE ALWAYS TRIGGER runtime_copy_setting_truncate;

CREATE TRIGGER runtime_copy_guard BEFORE INSERT OR UPDATE OR DELETE ON truss.graph_copy_state
 FOR EACH ROW EXECUTE FUNCTION truss.runtime_copy_guard();
ALTER TABLE truss.graph_copy_state ENABLE ALWAYS TRIGGER runtime_copy_guard;

-- Install a statement guard on the parent and each journal partition.
DO $$
DECLARE table_name text;
BEGIN
 FOR table_name IN
  SELECT unnest(ARRAY['object','edge','object_key_bucket','key_bucket_guard','graph_copy_item',
   'object_key_reservation_bucket','runtime_object_attempt','runtime_create_group','record_source',
   'runtime_import_source','journal'])
  UNION ALL SELECT c.relname FROM pg_partition_tree('truss.journal') p JOIN pg_class c ON c.oid=p.relid WHERE p.level>0
 LOOP
  EXECUTE format('CREATE TRIGGER runtime_copy_guard BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON truss.%I
   FOR EACH STATEMENT EXECUTE FUNCTION truss.runtime_copy_guard()',table_name);
  EXECUTE format('ALTER TABLE truss.%I ENABLE ALWAYS TRIGGER runtime_copy_guard',table_name);
 END LOOP;
END;
$$;
CREATE TRIGGER runtime_copy_guard_truncate BEFORE TRUNCATE ON truss.graph_copy_state
 FOR EACH STATEMENT EXECUTE FUNCTION truss.runtime_copy_guard();
ALTER TABLE truss.graph_copy_state ENABLE ALWAYS TRIGGER runtime_copy_guard_truncate;

-- Physical graph DML is issued by the writer phases. Refuse extra rows
-- written by nested trigger statements. Foreign-key checks may issue DML
-- that touches no rows (keys and edges are explicitly removed by the writer).
CREATE FUNCTION truss.runtime_graph_copy_nested_row() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
BEGIN
 IF truss.runtime_is_copy_store() THEN
  RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_nested_row() FROM PUBLIC;

DO $$
DECLARE table_name text;
BEGIN
 FOREACH table_name IN ARRAY ARRAY['object','edge','object_key_bucket','key_bucket_guard','graph_copy_item'] LOOP
  EXECUTE format('CREATE TRIGGER runtime_graph_copy_nested_row BEFORE INSERT OR UPDATE OR DELETE ON truss.%I
   FOR EACH ROW WHEN (pg_trigger_depth()>0) EXECUTE FUNCTION truss.runtime_graph_copy_nested_row()',table_name);
  EXECUTE format('ALTER TABLE truss.%I ENABLE ALWAYS TRIGGER runtime_graph_copy_nested_row',table_name);
 END LOOP;
END;
$$;

CREATE FUNCTION truss.runtime_copy_catalog() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE state truss.graph_copy_state%ROWTYPE; new_scopes jsonb; new_modules jsonb; problem text;
BEGIN
 IF NOT truss.runtime_is_copy_store() THEN RETURN NULL; END IF;
 SELECT * INTO STRICT state FROM truss.graph_copy_state WHERE singleton FOR NO KEY UPDATE;
 IF state.last_replace_xid IS NOT NULL THEN
  RAISE EXCEPTION 'copy-store catalog is fixed after the first copy write' USING ERRCODE='0A000';
 END IF;

 WITH documents AS (
  SELECT DISTINCT ON(doc_id) doc_id,document::jsonb AS source
  FROM truss.schema_doc WHERE rev<=NEW.rev ORDER BY doc_id,rev DESC
 ), authored_records AS (
  SELECT d.doc_id,m.value->>'id' AS module_id,e.value->>'id' AS element_id,
   d.source->'vocabularies'->'truss.graph' AS vocabulary,e.value->'extensions'->'truss.graph' AS extension
  FROM documents d CROSS JOIN LATERAL jsonb_array_elements(d.source->'modules') m
  CROSS JOIN LATERAL jsonb_array_elements(m.value->'elements') e WHERE e.value->>'kind'='record'
 ), relations AS MATERIALIZED (
  SELECT * FROM truss.rel_def WHERE retired_rev IS NULL
 ), records AS MATERIALIZED (
  SELECT t.type_id,t.document_id,t.module,t.element,a.extension,k.prop_ids,p.prop_id,
   EXISTS(SELECT FROM relations r WHERE r.assoc_type_id=t.type_id) AS association,
   (SELECT count(*) FROM relations r WHERE r.assoc_type_id=t.type_id) AS association_count,
   (SELECT count(*) FROM truss.key_def keys WHERE keys.type_id=t.type_id AND keys.retired_rev IS NULL) AS key_count,
   (a.vocabulary->>'version'='0.1.0'
    AND a.extension=jsonb_build_object('scope',jsonb_build_object('module',p.declaration_module,'element',p.element))) AS declared_scope,
   (p.scalar_type='string' AND p.nullability='required' AND p.cardinality='one') AS required_string
  FROM truss.type_def t
  LEFT JOIN authored_records a ON (a.doc_id,a.module_id,a.element_id)=(t.document_id,t.module,t.element)
  LEFT JOIN truss.key_def k ON k.type_id=t.type_id AND k.is_primary AND k.retired_rev IS NULL
  LEFT JOIN truss.prop_def p ON p.type_id=t.type_id AND p.prop_id=k.prop_ids[1] AND p.retired_rev IS NULL
  WHERE t.kind='record' AND t.retired_rev IS NULL
 ), access AS (
  SELECT document_id,module AS module_id,true AS write FROM records
  UNION ALL SELECT document_id,module,true FROM relations
  UNION ALL SELECT reader->>'documentId',reader->>'moduleId',false FROM truss.runtime_type_schema s
   JOIN records USING(type_id) CROSS JOIN LATERAL jsonb_array_elements(s.value_readers) reader WHERE s.rev=NEW.rev
 ), modules_with_access AS (
  SELECT document_id,module_id,bool_or(write) AS write FROM access GROUP BY document_id,module_id
 ), violations AS (
  SELECT document_id,module,element,CASE
   WHEN key_count<>1 OR prop_ids IS NULL THEN 'exactly one primary key required'
   WHEN association_count>1 THEN 'association record belongs to more than one relationship'
   WHEN association AND extension IS NOT NULL THEN 'association record cannot declare a scope'
   WHEN association AND (cardinality(prop_ids)<>1 OR required_string IS NOT TRUE)
    THEN 'association key must be one required string'
   WHEN NOT association AND declared_scope IS NOT TRUE THEN 'scope declaration must name the first primary-key field'
   WHEN NOT association AND required_string IS NOT TRUE THEN 'scope field must be one required string'
   END AS rule
  FROM records
  UNION ALL
  SELECT r.document_id,r.module,r.rel_id,CASE
   WHEN NOT r.directed OR r.lifecycle<>'independent' OR r.composition THEN 'relationship must be directed and independent'
   WHEN a.type_id IS NULL THEN 'relationship requires an association record'
   WHEN NOT EXISTS(SELECT FROM truss.rel_endpoint ep WHERE ep.rel_type_id=r.rel_type_id)
    OR EXISTS(SELECT FROM truss.rel_endpoint ep LEFT JOIN records s ON s.type_id=ep.source_type
     LEFT JOIN records t ON t.type_id=ep.target_type
     WHERE ep.rel_type_id=r.rel_type_id AND (s.association IS DISTINCT FROM false OR t.association IS DISTINCT FROM false))
    THEN 'relationship requires node endpoints'
   END
  FROM relations r LEFT JOIN records a ON a.type_id=r.assoc_type_id
 )
 SELECT
  (SELECT format('%L/%L/%L: %s',document_id,module,element,rule)
   FROM violations WHERE rule IS NOT NULL ORDER BY document_id,module,element,rule LIMIT 1),
  (SELECT coalesce(jsonb_object_agg(type_id::text,prop_id::text) FILTER(WHERE prop_id IS NOT NULL),'{}')
   FROM records WHERE NOT association),
  (SELECT coalesce(jsonb_agg(jsonb_build_object('documentId',document_id,'moduleId',module_id,'write',write)
   ORDER BY document_id,module_id),'[]') FROM modules_with_access)
 INTO problem,new_scopes,new_modules;
 IF problem IS NOT NULL THEN
  RAISE EXCEPTION 'catalog does not declare a copy-store graph' USING ERRCODE='22023',DETAIL=problem;
 END IF;
 IF ROW(state.scopes,state.modules) IS DISTINCT FROM ROW(new_scopes,new_modules) THEN
  UPDATE truss.graph_copy_state s SET scopes=new_scopes,modules=new_modules WHERE s.singleton;
 END IF;
 RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_copy_catalog() FROM PUBLIC;

-- PostgreSQL orders same-event triggers by name, so schema capture runs first.
CREATE TRIGGER runtime_type_schema_copy AFTER UPDATE ON truss.schema_head
 FOR EACH ROW WHEN (NEW.rev>0 AND OLD.rev IS DISTINCT FROM NEW.rev) EXECUTE FUNCTION truss.runtime_copy_catalog();
ALTER TABLE truss.schema_head ENABLE ALWAYS TRIGGER runtime_type_schema_copy;

-- Both writers pin the same installation, lock catalog then state, and
-- require access to the entire copy catalog before inspecting input.
CREATE FUNCTION truss.runtime_graph_copy_require(expected_release text,expected_digest text) RETURNS void
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;
BEGIN
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest
  OR NOT truss.runtime_is_copy_store() OR current_setting('transaction_isolation')<>'read committed'
  OR current_setting('fsync')<>'on' THEN
  RAISE EXCEPTION 'selected copy-store runtime with READ COMMITTED and fsync required' USING ERRCODE='0A000';
 END IF;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_require(text,text) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_grants(modules jsonb,actor oid) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE module_grant jsonb;
BEGIN
 FOR module_grant IN SELECT value FROM jsonb_array_elements(modules) LOOP
  IF (module_grant->>'write')::boolean THEN
   PERFORM truss.runtime_module_writer_qualified(module_grant->>'documentId',module_grant->>'moduleId',actor);
  ELSIF NOT truss.runtime_can_read_qualified(module_grant->>'documentId',module_grant->>'moduleId',actor) THEN
   RAISE EXCEPTION 'complete copy-store value reader required' USING ERRCODE='P1403';
  END IF;
 END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_grants(jsonb,oid) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_begin() RETURNS xid8
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE writer_xid xid8;
BEGIN
 PERFORM set_config('synchronous_commit','on',true);
 writer_xid:=pg_current_xact_id();
 UPDATE truss.graph_copy_state SET writing=true,write_xid=writer_xid,
  last_replace_xid=greatest(last_replace_xid,writer_xid) WHERE singleton;
 IF NOT FOUND THEN RAISE EXCEPTION 'copy-store state disappeared' USING ERRCODE='55000'; END IF;
 RETURN writer_xid;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_begin() FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_end() RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 UPDATE truss.graph_copy_state SET writing=false WHERE singleton;
 IF NOT FOUND THEN RAISE EXCEPTION 'copy-store state disappeared' USING ERRCODE='55000'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_end() FROM PUBLIC;

CREATE FUNCTION truss.graph_reset_positions(expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;
BEGIN
 PERFORM truss.runtime_person(true);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest
  OR NOT truss.runtime_is_copy_store() OR current_setting('fsync')<>'on' THEN
  RAISE EXCEPTION 'selected copy-store runtime with fsync required' USING ERRCODE='0A000';
 END IF;
 IF NOT pg_try_advisory_xact_lock(1953658227,1735549296) THEN
  RAISE EXCEPTION 'copy-store writer is active' USING ERRCODE='55P03';
 END IF;
 PERFORM 1 FROM truss.graph_copy_state WHERE singleton AND NOT writing FOR NO KEY UPDATE NOWAIT;
 IF NOT FOUND THEN
  RAISE EXCEPTION 'copy-store writer is active' USING ERRCODE='55P03';
 END IF;
 PERFORM set_config('synchronous_commit','on',true);
 UPDATE truss.graph_copy_state SET epoch=gen_random_uuid() WHERE singleton;
 RETURN convert_to('{"outcome":"reset"}','UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_reset_positions(text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_reset_positions(expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_reset_positions(text,text)'::regprocedure,'registrar');
 RETURN truss.graph_reset_positions(expected_release,expected_digest);
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_reset_positions(text,text) FROM PUBLIC;
