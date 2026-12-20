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
 -- Shared ordinary-writer gate (F2r): every writer entry that flips writing
 -- routes through here after holding the writer lock, so a durable loading
 -- generation fences ApplyBatch, Replace and the Part A driver even when the
 -- controlling session died. Only the owning backend publishing its own load
 -- passes (end calls this inside the publication transaction).
 PERFORM truss.runtime_bulk_writer_fence();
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
 -- Reset is an ordinary writer entry: refuse a durable loading generation
 -- even after the controlling session died (F2r shared gate).
 PERFORM truss.runtime_bulk_writer_fence();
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

-- ADR-014 Part A2 / graph-bulk-load.md fast mode, F2: the fast-load controls.
-- runtime_graph_bulk_begin/_end/_abort plus four helpers (the names stay
-- outside the runtime_graph_bulk family so exactly those three controls exist
-- under it). One rule binds every control to an authorized loader writer: the
-- singleton state row records the owning backend pid and
-- a monotonic generation fence, and stale or foreign sessions refuse by name.
-- The session-wide writer lock -- the same key ApplyBatch and Replace take --
-- is acquired by begin and survives its commit until end/abort completes, so
-- ordinary writers refuse while a load is open and a dead controlling session
-- releases it automatically for the next writer's takeover abort.
-- All routines are SECURITY DEFINER owned by the installing role, pin
-- search_path, revoke PUBLIC and carry no other grants: existing module roles
-- gain no raw write or DDL privilege here. Loader-role grants and the
-- trusted-COPY connection requirements for the worker sessions are decided in
-- F4 before any grant changes; nothing in this slice opens one.
-- Error tokens: BULK_WRITER_BUSY, BULK_STALE_GENERATION, BULK_LOAD_ACTIVE,
-- BULK_LOAD_ORPHAN, BULK_GRAPH_NOT_EMPTY, BULK_EXTERNAL_CONSTRAINT,
-- BULK_NOT_LOADING, BULK_OWNER_MISMATCH, BULK_OWNER_ALIVE,
-- BULK_PUBLISHING_RESERVED, BULK_PUBLISHING_REQUIRED,
-- BULK_PUBLISHING_XID_MISMATCH, BULK_ITEM_XID_MISMATCH, BULK_LOAD_FENCED.

-- Ownership-liveness helper, mirroring truss.runtime_feed_custody_lock_active:
-- the loading or recovering session holds a dedicated session-scoped advisory
-- lock (1953658227, 1735549297); PostgreSQL releases it
-- automatically when the backend dies, and pg_locks visibility never depends
-- on pid reuse or pg_stat_activity column masking (backend_start reads back
-- NULL under the non-superuser installing role). Separate from the shared
-- writer lock (1953658227, 1735549296) so an ordinary writer's hold says
-- nothing about load ownership.
CREATE FUNCTION truss.runtime_bulk_lock_active(selected_pid integer)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
 SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks l
  WHERE l.locktype='advisory' AND l.database=(SELECT oid FROM pg_catalog.pg_database
    WHERE datname=pg_catalog.current_database())
   AND l.classid=1953658227::oid AND l.objid=1735549297::oid AND l.objsubid=2
   AND l.pid=selected_pid AND l.mode='ExclusiveLock' AND l.granted)
$$;
COMMENT ON FUNCTION truss.runtime_bulk_lock_active(integer) IS 'True when the given backend currently holds the fast-load ownership advisory lock (1953658227, 1735549297); session locks release automatically on connection loss';
REVOKE ALL ON FUNCTION truss.runtime_bulk_lock_active(integer) FROM PUBLIC;

-- Common guard helper for later slices (the F3 reader gate and the F4 feed
-- publication): the singleton state through owner privileges, without granting
-- anyone table access. Empty when the store is inert (no row until begin).
CREATE FUNCTION truss.runtime_bulk_guard()
RETURNS TABLE(state text, generation bigint, publishing_xid xid8, owner_alive boolean)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
 SELECT b.state, b.generation, b.publishing_xid,
  truss.runtime_bulk_lock_active(b.owner_pid)
 FROM truss.graph_bulk_load b WHERE b.singleton_id=1;
$$;
COMMENT ON FUNCTION truss.runtime_bulk_guard() IS 'Fast-mode guard helper: current bulk-load state, generation fence, reserved publishing xid and owner liveness through owner privileges; empty when inert';
REVOKE ALL ON FUNCTION truss.runtime_bulk_guard() FROM PUBLIC;

 -- Restore the exact recorded prior state: fire pending trigger events, rebuild
-- the standalone indexes (pg_get_indexdef records a bare index name over the
-- qualified table; PostgreSQL always creates an index in its table's schema),
-- re-add the constraints in reverse capture order so primary keys and uniques
-- return before the foreign keys that reference them, ANALYZE the written
-- tables and return every recorded trigger to its recorded enablement.
CREATE FUNCTION truss.runtime_bulk_restore_surface(trigger_surface jsonb, constraint_surface jsonb, index_surface jsonb)
RETURNS void LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE r record; table_name text;
BEGIN
 EXECUTE 'SET CONSTRAINTS ALL IMMEDIATE';
 FOR r IN SELECT value->>1 AS def FROM jsonb_array_elements(index_surface) LOOP
  EXECUTE r.def;
 END LOOP;
 FOR r IN SELECT t.elem->>0 AS rel, t.elem->>1 AS con, t.elem->>2 AS def
   FROM jsonb_array_elements(constraint_surface) WITH ORDINALITY t(elem, ord) ORDER BY t.ord DESC LOOP
  EXECUTE format('ALTER TABLE truss.%I ADD CONSTRAINT %I %s', r.rel, r.con, r.def);
 END LOOP;
 FOREACH table_name IN ARRAY ARRAY['object','edge','key_bucket_guard','object_key_bucket','graph_copy_item'] LOOP
  EXECUTE format('ANALYZE truss.%I', table_name);
 END LOOP;
 FOR r IN SELECT value->>0 AS rel, value->>1 AS trg, value->>2 AS en
   FROM jsonb_array_elements(trigger_surface) LOOP
  EXECUTE format('ALTER TABLE truss.%I %s TRIGGER %I', r.rel,
   CASE r.en WHEN 'O' THEN 'ENABLE' WHEN 'A' THEN 'ENABLE ALWAYS'
             WHEN 'D' THEN 'DISABLE' WHEN 'R' THEN 'ENABLE REPLICA' END, r.trg);
 END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_bulk_restore_surface(jsonb,jsonb,jsonb) FROM PUBLIC;

-- F2r crash recovery: the shared ordinary-writer fence and the transaction
-- worker barrier, both dedicated owner-only helpers (the names stay outside
-- the runtime_graph_bulk family). A durable loading generation fences every
-- ordinary writer entry even after the controlling session died: liveness only
-- selects who may recover the load, never whether the surface stays fenced.
-- Recovery runs at the next authorized fast writer start -- the takeover abort
-- -- which proves worker drain through the barrier before rebuilding.
-- Lock order everywhere: writer lock (1953658227, 1735549296), ownership lock
-- (1953658227, 1735549297), then the worker barrier (1953658227, 1735549298).
-- Controls take the first two session-scoped and the barrier transaction-
-- scoped exclusive; admitted workers take only the barrier transaction-scoped
-- shared until their transaction ends and read the state row without locking,
-- so cleanup waiting on drain can never deadlock against an admitted worker.
-- Settlement barrier wait failures keep the acquired session locks exactly
-- like a failed restore: the same backend retries and a later authorized start
-- can too. A refused begin releases both session locks.
CREATE FUNCTION truss.runtime_bulk_writer_fence()
RETURNS void LANGUAGE plpgsql STABLE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record;
BEGIN
 SELECT state, generation, owner_pid INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1;
 -- The exempted caller is the backend that currently owns the loading row and
 -- holds the ownership lock: it is completing its own publication, not sneaking
 -- past the fence. A reused pid or connection fails the liveness half.
 IF rec.state='loading'
    AND NOT (rec.owner_pid=pg_catalog.pg_backend_pid()
             AND truss.runtime_bulk_lock_active(rec.owner_pid)) THEN
  RAISE EXCEPTION 'BULK_LOAD_FENCED: fast load generation % is durable; ordinary writers refuse and recovery runs at the next authorized fast writer start', rec.generation
   USING ERRCODE='55000';
 END IF;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_bulk_writer_fence() FROM PUBLIC;

-- Admit one COPY worker into the current loading generation. The expected
-- generation quotes the lease the loader issued; admission holds the barrier
-- shared until the worker's transaction ends, so end and abort prove drain
-- by acquiring it exclusive. With READ COMMITTED the state row is read from
-- a fresh snapshot after the barrier
-- acquire: a worker queued behind cleanup sees the settled state and refuses
-- instead of writing into the rebuilt store, and a stale lease or reused pool
-- connection cannot reach the new generation without quoting it.
CREATE FUNCTION truss.runtime_bulk_worker_admit(expected_generation bigint)
RETURNS bigint LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record;
BEGIN
 IF current_setting('transaction_isolation') <> 'read committed' THEN
  RAISE EXCEPTION 'BULK_READ_COMMITTED_REQUIRED: fast load worker admission requires READ COMMITTED'
   USING ERRCODE='0A000';
 END IF;
 SELECT state, generation INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1;
 IF rec IS NULL OR rec.state <> 'loading' THEN
  RAISE EXCEPTION 'BULK_NOT_LOADING: no durable fast load admits workers' USING ERRCODE='55000';
 END IF;
 IF expected_generation IS DISTINCT FROM rec.generation THEN
  RAISE EXCEPTION 'BULK_STALE_GENERATION: worker quoted %, current %', expected_generation, rec.generation
   USING ERRCODE='55000';
 END IF;
 PERFORM pg_catalog.pg_advisory_xact_lock_shared(1953658227, 1735549298);
 SELECT state, generation INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1;
 IF rec.state <> 'loading' OR rec.generation IS DISTINCT FROM expected_generation THEN
  RAISE EXCEPTION 'BULK_STALE_GENERATION: generation % settled to % while the worker waited', rec.generation, rec.state
   USING ERRCODE='55000';
 END IF;
 RETURN rec.generation;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_bulk_worker_admit(bigint) FROM PUBLIC;

-- Reader gate for every supported read-mode entrypoint of the COPY write surface:
-- keyed lookups, object and edge pages (the object page validates its full cursor
-- seal before taking this gate, so a malformed or stale-context cursor refuses by
-- its own contract error), edge-by-key reads, incident-edge scans, traversal, the
-- query family (query_scope/query_temporal_scope choke points), feed reads and
-- acknowledgements, retained history, the group-condition preview after its
-- per-condition inventory authorization, and the mutation-group audit page after
-- its store-kind admission and auditor enrollment.
-- Callers take this gate after route/module authorization and before accessing any
-- COPY write-surface table to avoid deadlocking with begin's DDL.
-- An admitted read holds the shared worker barrier through transaction end.
-- Begin drains those readers with the exclusive barrier before entering
-- loading. A READ COMMITTED reader checks the state in a fresh snapshot after
-- acquiring the barrier, so a reader queued behind begin refuses once loading
-- commits, and one queued behind end or abort sees the settled state.
-- The journal records.read audit adapter stays the one deliberately ungated
-- non-routine path and fast mode stays disabled until a bounded follow-on closes
-- it (CONTRACT-016).
-- Returns the observed generation, or NULL when no fast load has run (an inert
-- store).
CREATE FUNCTION truss.runtime_bulk_reader_admit()
RETURNS bigint LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record;
BEGIN
 PERFORM pg_catalog.pg_advisory_xact_lock_shared(1953658227, 1735549298);
 SELECT state, generation INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1;
 IF rec.state='loading' THEN
  RAISE EXCEPTION 'BULK_READ_BUSY: fast load generation % is loading; graph reads refuse until the generation settles', rec.generation
   USING ERRCODE='55P03';
 END IF;
 RETURN rec.generation;
END;
$$;
COMMENT ON FUNCTION truss.runtime_bulk_reader_admit() IS
 'Reader gate for every supported read-mode entrypoint of the COPY write surface: keyed lookups, object pages (which validate their full cursor seal before taking this gate, so a malformed or stale-context cursor refuses by its own contract error), edge pages (which admit at this gate first and validate their cursor seal only after admission), traversal, the query family via its scope choke points, feed reads and acknowledgements, retained history, the condition preview after its inventory authorization, and the mutation-group audit page after its auditor enrollment. Each caller authorizes first; admitted reads hold the shared worker barrier through transaction end so begin waits for them. A loading generation raises 55P03 BULK_READ_BUSY and statement abort releases the barrier acquired by that call. The journal records.read audit adapter remains the one ungated non-routine path; fast mode stays disabled.';
REVOKE ALL ON FUNCTION truss.runtime_bulk_reader_admit() FROM PUBLIC;

-- Begin atomically (one transaction; a crash before the caller's commit changes
-- nothing): refuse a live or stale load, require the graph empty including the
-- reservation bucket, capture the exact prior write surface server-side under
-- owner privileges, disable only the selected guard triggers, drop the captured
-- constraints and standalone indexes and record the loading row bound to this
-- session and generation. Returns the new generation. On refusal the session
-- locks are released and nothing changed.
CREATE FUNCTION truss.runtime_graph_bulk_begin(expected_generation bigint)
RETURNS bigint LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE
 rec record; owning boolean := false; new_generation bigint; load_started_at timestamptz;
 cons jsonb; idxs jsonb; trigs jsonb; r record;
 written regclass[] := ARRAY['truss.object','truss.edge','truss.key_bucket_guard','truss.object_key_bucket','truss.graph_copy_item'];
 guarded regclass[] := ARRAY['truss.object','truss.edge','truss.key_bucket_guard','truss.object_key_bucket','truss.graph_copy_item','truss.object_key_reservation_bucket'];
BEGIN
 IF NOT pg_catalog.pg_try_advisory_lock(1953658227, 1735549296) THEN
  RAISE EXCEPTION 'BULK_WRITER_BUSY: another writer holds the graph lock' USING ERRCODE='55000';
 END IF;
 BEGIN
  SELECT state, generation, owner_pid INTO rec
  FROM truss.graph_bulk_load WHERE singleton_id=1 FOR UPDATE;
  IF rec IS NULL THEN
   IF expected_generation IS DISTINCT FROM 0 THEN
    RAISE EXCEPTION 'BULK_STALE_GENERATION: no fast load has begun; pass 0, not %', expected_generation
     USING ERRCODE='55000';
   END IF;
   new_generation := 1;
  ELSIF expected_generation IS DISTINCT FROM rec.generation THEN
   RAISE EXCEPTION 'BULK_STALE_GENERATION: expected %, recorded %', expected_generation, rec.generation
    USING ERRCODE='55000';
  ELSIF rec.state='loading' THEN
   IF truss.runtime_bulk_lock_active(rec.owner_pid) THEN
    RAISE EXCEPTION 'BULK_LOAD_ACTIVE: fast load generation % is owned by a live backend', rec.generation
     USING ERRCODE='55000';
   END IF;
   RAISE EXCEPTION 'BULK_LOAD_ORPHAN: fast load generation % has no live owner; abort it before beginning', rec.generation
    USING ERRCODE='55000';
  ELSE
   new_generation := rec.generation + 1;
  END IF;
  -- A rolled-back begin leaves its session hold in place. Refuse a second
  -- acquisition and let the quiet abort path clear the first one.
  IF truss.runtime_bulk_lock_active(pg_catalog.pg_backend_pid())
   OR NOT pg_catalog.pg_try_advisory_lock(1953658227, 1735549297) THEN
   RAISE EXCEPTION 'BULK_LOAD_ACTIVE: the load ownership lock is already held; abort a rolled-back begin before retrying'
    USING ERRCODE='55000';
  END IF;
  owning := true;
  -- Drain admitted readers before touching the COPY tables. Hold the barrier
  -- until commit so queued readers check the newly committed loading state.
  PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549298);
  IF EXISTS(SELECT FROM truss.object) OR EXISTS(SELECT FROM truss.edge)
   OR EXISTS(SELECT FROM truss.key_bucket_guard) OR EXISTS(SELECT FROM truss.object_key_bucket)
   OR EXISTS(SELECT FROM truss.graph_copy_item) OR EXISTS(SELECT FROM truss.object_key_reservation_bucket) THEN
   RAISE EXCEPTION 'BULK_GRAPH_NOT_EMPTY: the graph and its reservation bucket must hold no rows'
    USING ERRCODE='55000';
  END IF;
  -- owner_backend_start is informational and records the same load start as started_at;
  -- liveness is proven by the ownership advisory lock, never by this value or
  -- pg_stat_activity visibility (backend_start masks to NULL for the
  -- non-superuser installing role).
  load_started_at := clock_timestamp();
  -- Capture order is drop-safe: foreign keys first (contype <> 'f' sorts false
  -- before true), then primaries and uniques; restore replays this exactly in
  -- reverse so referenced keys exist before referencing foreign keys.
  IF EXISTS(SELECT FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class tc ON tc.oid=c.conrelid
    WHERE c.contype='f' AND c.confrelid = ANY(written) AND tc.relnamespace<>'truss'::regnamespace) THEN
   RAISE EXCEPTION 'BULK_EXTERNAL_CONSTRAINT: a foreign key outside truss references the write surface'
    USING ERRCODE='55000';
  END IF;
  cons := (SELECT coalesce(jsonb_agg(jsonb_build_array(tc.relname, c.conname,
      pg_catalog.pg_get_constraintdef(c.oid)) ORDER BY (c.contype <> 'f'), c.conname), '[]'::jsonb)
   FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class tc ON tc.oid=c.conrelid
   WHERE c.contype IN ('p','u','f') AND (c.conrelid = ANY(written) OR c.confrelid = ANY(written))
    AND tc.relnamespace='truss'::regnamespace);
  idxs := (SELECT coalesce(jsonb_agg(jsonb_build_array(ic.relname,
      pg_catalog.pg_get_indexdef(i.indexrelid)) ORDER BY ic.relname), '[]'::jsonb)
   FROM pg_catalog.pg_index i
   JOIN pg_catalog.pg_class tc ON tc.oid=i.indrelid AND tc.relnamespace='truss'::regnamespace
   JOIN pg_catalog.pg_class ic ON ic.oid=i.indexrelid
   WHERE tc.oid = ANY(written)
     AND NOT EXISTS(SELECT FROM pg_catalog.pg_constraint pc WHERE pc.conindid=i.indexrelid));
  trigs := (SELECT coalesce(jsonb_agg(jsonb_build_array(tc.relname, t.tgname, t.tgenabled)
      ORDER BY 1, 2), '[]'::jsonb)
   FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class tc ON tc.oid=t.tgrelid
   WHERE NOT t.tgisinternal AND t.tgrelid = ANY(guarded));
  FOR r IN SELECT t.tgrelid::regclass::text AS rel, t.tgname
   FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid
   WHERE NOT t.tgisinternal AND t.tgrelid = ANY(guarded) AND p.proname LIKE 'runtime\_%' LOOP
   EXECUTE format('ALTER TABLE %s DISABLE TRIGGER %I', r.rel, r.tgname);
  END LOOP;
  FOR r IN SELECT value->>0 AS rel, value->>1 AS con FROM jsonb_array_elements(cons) LOOP
   EXECUTE format('ALTER TABLE truss.%I DROP CONSTRAINT %I', r.rel, r.con);
  END LOOP;
  FOR r IN SELECT value->>0 AS name FROM jsonb_array_elements(idxs) LOOP
   EXECUTE format('DROP INDEX truss.%I', r.name);
  END LOOP;
  INSERT INTO truss.graph_bulk_load(singleton_id,state,generation,owner_pid,owner_backend_start,
    publishing_xid,started_at,finished_at,trigger_surface,constraint_surface,index_surface)
  VALUES(1,'loading',new_generation,pg_catalog.pg_backend_pid(),load_started_at,NULL,load_started_at,NULL,trigs,cons,idxs)
  ON CONFLICT (singleton_id) DO UPDATE SET state='loading',generation=new_generation,
   owner_pid=EXCLUDED.owner_pid,owner_backend_start=EXCLUDED.owner_backend_start,publishing_xid=NULL,
   started_at=EXCLUDED.started_at,finished_at=NULL,trigger_surface=EXCLUDED.trigger_surface,
   constraint_surface=EXCLUDED.constraint_surface,index_surface=EXCLUDED.index_surface;
  RETURN new_generation;
 EXCEPTION WHEN OTHERS OR query_canceled THEN
  IF owning THEN PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549297); END IF;
  PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549296);
  RAISE;
 END;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_bulk_begin(bigint) FROM PUBLIC;

-- Reserve the single coordinator xid for feed publication. Call it once, from
-- the controlling session, in a transaction that stays OPEN after this call and
-- until end publishes: the write assigns the transaction xid, stores it as
-- trusted server-side metadata under owner privileges and keeps it live during
-- the workers' COPY, while the graph_copy_state update stays invisible until
-- the publication commit. Requires the owning session of a loading generation.
CREATE FUNCTION truss.runtime_bulk_reserve_publishing() RETURNS xid8
LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record; reserved xid8;
BEGIN
 SELECT state, generation, owner_pid, publishing_xid INTO rec
 FROM truss.graph_bulk_load WHERE singleton_id=1 FOR UPDATE;
 IF rec IS NULL OR rec.state <> 'loading' THEN
  RAISE EXCEPTION 'BULK_NOT_LOADING: no fast load is loading' USING ERRCODE='55000';
 END IF;
 IF rec.owner_pid <> pg_catalog.pg_backend_pid()
   OR NOT truss.runtime_bulk_lock_active(pg_catalog.pg_backend_pid()) THEN
  RAISE EXCEPTION 'BULK_OWNER_MISMATCH: the caller session does not own fast load generation %', rec.generation
   USING ERRCODE='55000';
 END IF;
 IF rec.publishing_xid IS NOT NULL THEN
  RAISE EXCEPTION 'BULK_PUBLISHING_RESERVED: generation % already reserved a publishing xid', rec.generation
   USING ERRCODE='55000';
 END IF;
 reserved := pg_catalog.pg_current_xact_id();
 UPDATE truss.graph_bulk_load SET publishing_xid=reserved WHERE singleton_id=1;
 RETURN reserved;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_bulk_reserve_publishing() FROM PUBLIC;

-- End a loaded generation (call it inside the still-open publication
-- transaction; the caller's COMMIT is the single publication commit): validate
-- the owner session, the generation fence and the reserved xid, drain workers
-- and prove every committed item agrees with it, restore the exact prior surface, publish the
-- feed boundary (copy store: one guarded writing-transition pair raising
-- last_replace_xid to the reserved xid, visible only at commit), mark the row
-- loaded and hand off the session locks to the transaction until settlement. Ordinary stores keep no items
-- and publish nothing here; their journal-based boundary is untouched. A failed
-- end keeps the session lock held so no writer reaches a half-restored schema;
-- retry end or run abort from the owning session.
CREATE FUNCTION truss.runtime_graph_bulk_end(expected_generation bigint) RETURNS xid8
LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record; reserved xid8;
BEGIN
 IF current_setting('transaction_isolation') <> 'read committed' THEN
  RAISE EXCEPTION 'BULK_READ_COMMITTED_REQUIRED: fast load publication requires READ COMMITTED'
   USING ERRCODE='0A000';
 END IF;
 SELECT * INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1 FOR UPDATE;
 IF rec IS NULL OR rec.state <> 'loading' THEN
  RAISE EXCEPTION 'BULK_NOT_LOADING: end requires a loading generation (recorded: %)',
   CASE WHEN rec IS NULL THEN 'absent' ELSE rec.state END USING ERRCODE='55000';
 END IF;
 IF rec.generation IS DISTINCT FROM expected_generation THEN
  RAISE EXCEPTION 'BULK_STALE_GENERATION: expected %, recorded %', expected_generation, rec.generation
   USING ERRCODE='55000';
 END IF;
 IF rec.owner_pid <> pg_catalog.pg_backend_pid()
   OR NOT truss.runtime_bulk_lock_active(pg_catalog.pg_backend_pid()) THEN
  RAISE EXCEPTION 'BULK_OWNER_MISMATCH: only the owning session ends fast load generation %', rec.generation
   USING ERRCODE='55000';
 END IF;
 IF rec.publishing_xid IS NULL THEN
  RAISE EXCEPTION 'BULK_PUBLISHING_REQUIRED: reserve the publishing xid in an open transaction before workers start'
   USING ERRCODE='55000';
 END IF;
 reserved := rec.publishing_xid;
 IF reserved IS DISTINCT FROM pg_catalog.pg_current_xact_id_if_assigned() THEN
  RAISE EXCEPTION 'BULK_PUBLISHING_XID_MISMATCH: end must run in the transaction that reserved the publishing xid'
   USING ERRCODE='55000';
 END IF;
 -- The owner already holds the writer and ownership locks. Drain admitted
 -- workers before taking the fresh snapshot that checks all committed items.
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549298);
 IF EXISTS(SELECT FROM truss.graph_copy_item WHERE xid <> reserved) THEN
  RAISE EXCEPTION 'BULK_ITEM_XID_MISMATCH: committed items disagree with the reserved publishing xid'
   USING ERRCODE='55000';
 END IF;
 PERFORM truss.runtime_bulk_restore_surface(rec.trigger_surface, rec.constraint_surface, rec.index_surface);
 IF truss.runtime_is_copy_store() THEN
  PERFORM truss.runtime_graph_copy_begin();
  PERFORM truss.runtime_graph_copy_end();
 END IF;
 UPDATE truss.graph_bulk_load SET state='loaded', finished_at=clock_timestamp() WHERE singleton_id=1;
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549296);
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549297);
 PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549297);
 PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549296);
 RETURN reserved;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_bulk_end(bigint) FROM PUBLIC;

-- Abort a loading generation: truncate only the five initial-load tables (the
-- journal, feed state and reservation bucket stay untouched), restore the exact
-- prior surface and record the failure. A failed restore keeps both session
-- locks so the same backend can retry while ordinary writers remain fenced.
-- A takeover acquires both locks before touching the surface. The recovery
-- backend's ownership lock identifies a retry even if the state row still
-- names the original owner. Before rebuilding, the exclusive barrier acquire
-- drains every admitted worker: each holds the barrier shared until its
-- transaction ends, new admissions queue behind the exclusive request and then
-- re-read the settled state, so no old worker commits into the rebuild. A
-- successful restore hands both locks off to the
-- transaction through settlement.
CREATE FUNCTION truss.runtime_graph_bulk_abort(expected_generation bigint) RETURNS void
LANGUAGE plpgsql VOLATILE
SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
DECLARE rec record; caller_pid integer := pg_catalog.pg_backend_pid();
BEGIN
 SELECT * INTO rec FROM truss.graph_bulk_load WHERE singleton_id=1 FOR UPDATE;
 IF rec IS NULL OR rec.state <> 'loading' THEN
  -- A rolled-back begin can leave both session locks with no recorded load.
  IF truss.runtime_bulk_lock_active(caller_pid) THEN
   PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549297);
   PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549296);
  END IF;
  RETURN;
 END IF;
 IF rec.generation IS DISTINCT FROM expected_generation THEN
  RAISE EXCEPTION 'BULK_STALE_GENERATION: expected %, recorded %', expected_generation, rec.generation
   USING ERRCODE='55000';
 END IF;
 IF rec.owner_pid <> caller_pid AND truss.runtime_bulk_lock_active(rec.owner_pid) THEN
  RAISE EXCEPTION 'BULK_OWNER_ALIVE: fast load generation % belongs to a live backend', rec.generation
   USING ERRCODE='55000';
 END IF;
 IF NOT truss.runtime_bulk_lock_active(caller_pid) THEN
  IF NOT pg_catalog.pg_try_advisory_lock(1953658227, 1735549296) THEN
   RAISE EXCEPTION 'BULK_WRITER_BUSY: another writer holds the graph lock' USING ERRCODE='55000';
  END IF;
  BEGIN
   IF NOT pg_catalog.pg_try_advisory_lock(1953658227, 1735549297) THEN
    RAISE EXCEPTION 'BULK_LOAD_ACTIVE: the load ownership lock is already held' USING ERRCODE='55000';
   END IF;
  EXCEPTION WHEN OTHERS OR query_canceled THEN
   IF NOT truss.runtime_bulk_lock_active(caller_pid) THEN
    PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549296);
   END IF;
   RAISE;
  END;
 END IF;
 -- Drain proof (F2r): wait out every admitted worker before rebuilding. The
 -- state row is already locked, so nothing can settle under this acquisition;
 -- a timeout or cancel leaves the session locks held for a retry, fail-closed.
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549298);
 TRUNCATE truss.object, truss.edge, truss.key_bucket_guard, truss.object_key_bucket, truss.graph_copy_item;
 PERFORM truss.runtime_bulk_restore_surface(rec.trigger_surface, rec.constraint_surface, rec.index_surface);
 UPDATE truss.graph_bulk_load SET state='failed', finished_at=clock_timestamp() WHERE singleton_id=1;
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549296);
 PERFORM pg_catalog.pg_advisory_xact_lock(1953658227, 1735549297);
 PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549297);
 PERFORM pg_catalog.pg_advisory_unlock(1953658227, 1735549296);
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_bulk_abort(bigint) FROM PUBLIC;
