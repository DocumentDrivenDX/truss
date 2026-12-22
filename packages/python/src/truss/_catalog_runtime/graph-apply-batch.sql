-- SPDX-License-Identifier: MIT OR Apache-2.0
-- Bounded changes to the copy-store graph (CONTRACT-016).

-- No old text, full keys, submitted values or rendered items are held in the plan.
-- Negative node IDs stand for the input indices of planned node inserts.
CREATE FUNCTION truss.runtime_graph_batch_entries(items jsonb[]) RETURNS TABLE (
 seq bigint,operation int, idx int, kind text, type_id int, record_type int, key_num smallint, key_hash bytea,
 source_type int, source_hash bytea, target_type int, target_hash bytea,
 object_id bigint, edge_id bigint, old_source bigint, old_target bigint,
 source_id bigint, target_id bigint, change text)
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT a.ordinality,d.* FROM unnest(items) WITH ORDINALITY a(entry,ordinality)
 CROSS JOIN LATERAL jsonb_to_record(a.entry) AS d(
 operation int, idx int, kind text, type_id int, record_type int, key_num smallint, key_hash bytea,
 source_type int, source_hash bytea, target_type int, target_hash bytea,
 object_id bigint, edge_id bigint, old_source bigint, old_target bigint,
 source_id bigint, target_id bigint, change text);
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_entries(jsonb[]) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_array(operation int) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path=pg_catalog,pg_temp AS $$
 SELECT (ARRAY['putNodes','putLinks','deleteNodes','deleteLinks'])[operation];
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_array(int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_diagnostic(operation int, idx int, fields text[] DEFAULT NULL) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_build_object('array',truss.runtime_graph_batch_array(operation),'index',idx)
  || CASE WHEN fields IS NOT NULL THEN jsonb_build_object('fields',fields[1:5]) ELSE '{}'::jsonb END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_diagnostic(int,int,text[]) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_refusal(reason text, diagnostics jsonb[] DEFAULT NULL,
 truncated boolean DEFAULT false) RETURNS bytea
LANGUAGE plpgsql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE entry jsonb; listed jsonb[]:='{}'; remaining int:=65536-128; bytes int;
BEGIN
 FOREACH entry IN ARRAY coalesce(diagnostics,'{}') LOOP
  bytes:=octet_length(convert_to(entry::text,'UTF8'))+2;
  IF cardinality(listed)=100 THEN truncated:=true; EXIT; END IF;
  IF bytes>remaining THEN
   truncated:=true;
   entry:=entry-ARRAY['fields','relationship'];
   bytes:=octet_length(convert_to(entry::text,'UTF8'))+2;
   IF bytes>remaining THEN EXIT; END IF;
  END IF;
  listed:=array_append(listed,entry);
  remaining:=remaining-bytes;
 END LOOP;
 RETURN convert_to(jsonb_build_object('outcome','refused','reason',reason,
  'diagnostics',listed,'truncated',truncated)::text,'UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_refusal(text,jsonb[],boolean) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_values(record_type int, key_props int[], authored jsonb)
RETURNS TABLE(named jsonb, props jsonb, invalid text[])
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 WITH cells AS MATERIALIZED (
  SELECT p.name,p.prop_id,p AS definition,
   CASE WHEN NOT p.prop_id=ANY(key_props)
    AND truss.valid_authored_object_cell(record_type,p.name,authored->p.name) IS TRUE
   THEN truss.canonical_authored_object_cell(record_type,p.name,authored->p.name) END AS cell
  FROM truss.prop_def p WHERE p.type_id=record_type AND p.retired_rev IS NULL
   AND (authored ? p.name OR (p.nullability='required' AND NOT p.prop_id=ANY(key_props)))
 )
 SELECT coalesce(jsonb_object_agg(name,cell) FILTER(WHERE cell IS NOT NULL),'{}'),
  coalesce(jsonb_object_agg(prop_id::text,cell) FILTER(WHERE cell IS NOT NULL),'{}'),
  ARRAY(SELECT bad.name COLLATE "C" FROM (
   SELECT c.name FROM cells c WHERE c.cell IS NULL OR truss.valid_property_value(c.cell,c.definition) IS NOT TRUE
   UNION ALL
   SELECT f.name FROM jsonb_object_keys(authored) f(name) WHERE NOT EXISTS(SELECT FROM cells WHERE cells.name=f.name)
  ) bad ORDER BY 1 LIMIT 6)
 FROM cells;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_values(int,int[],jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_key(record_type int,key_number smallint,cells jsonb) RETURNS bytea
LANGUAGE plpgsql VOLATILE STRICT SET search_path=pg_catalog,pg_temp AS $$
DECLARE batch text:=nullif(current_setting('truss_batch.id',true),''); slot text; metadata jsonb;
BEGIN
 IF batch IS NULL THEN RETURN truss.runtime_graph_replace_key(record_type,key_number,cells); END IF;
 slot:='truss_batch.c'||batch||'_'||record_type||'_'||key_number;
 metadata:=nullif(current_setting(slot,true),'')::jsonb;
 IF metadata IS NULL THEN
  metadata:=truss.runtime_owned_key_codec_metadata(record_type,key_number,NULL,cells,true);
  PERFORM set_config(slot,metadata::text,true);
 END IF;
 RETURN truss.runtime_owned_key_tuple_in_metadata(record_type,key_number,cells,metadata);
EXCEPTION WHEN invalid_parameter_value OR program_limit_exceeded THEN
 IF SQLSTATE NOT IN ('22023','54000') THEN RAISE; END IF;
 RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_key(int,smallint,jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_node_key(scopes jsonb,ref jsonb)
RETURNS TABLE(type_id int,key_bytes bytea)
LANGUAGE sql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
 SELECT t.type_id,truss.runtime_graph_batch_key(t.type_id,k.key_num,ref->'key')
 FROM truss.type_def t JOIN truss.key_def k USING(type_id)
 WHERE (t.document_id,t.module,t.element)=(ref#>>'{type,0}',ref#>>'{type,1}',ref#>>'{type,2}')
  AND scopes ? t.type_id::text AND k.is_primary AND k.retired_rev IS NULL;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_node_key(jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_lookup(item_kind text,item_type int,hash bytea,bytes bytea)
RETURNS TABLE(live boolean,object_id bigint,edge_id bigint)
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE collision boolean;
BEGIN
 SELECT c.live,c.object_id,c.edge_id,c.key_bytes IS DISTINCT FROM bytes INTO live,object_id,edge_id,collision
 FROM truss.graph_copy_item c WHERE (c.kind,c.type_id,c.key_sha256)=(item_kind,item_type,hash);
 IF collision THEN RAISE EXCEPTION 'copy-store key hash collision' USING ERRCODE='55000'; END IF;
 RETURN NEXT;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_lookup(text,int,bytea,bytea) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_node_ref(node_type int, hash bytea, node_id bigint, ref jsonb, submitted jsonb) RETURNS jsonb
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_build_object('type',ref->'type','key',coalesce(
  (SELECT c.item::jsonb->CASE WHEN c.live THEN 'node' ELSE 'deletedNode' END->'key'
   FROM truss.graph_copy_item c WHERE (c.kind,c.type_id,c.key_sha256)=('node',node_type,hash)),
  CASE WHEN node_id<0 THEN submitted->'putNodes'->((-node_id-1)::int)->'key' END))
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_node_ref(int,bytea,bigint,jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_render(submitted jsonb,entry jsonb,
 object_ids bigint[],edge_ids bigint[]) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE e record; item jsonb; old_item jsonb; old_version bigint; was_live boolean;
 key_cells jsonb; key_bytes bytea; key_props int[]; named jsonb; props jsonb; content jsonb; rendered text;
 disposition text; version bigint; object_id bigint; edge_id bigint; source_id bigint; target_id bigint;
BEGIN
 SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[entry]);
 item:=submitted->truss.runtime_graph_batch_array(e.operation)->e.idx;
 SELECT c.live,c.version,c.item::jsonb->CASE WHEN c.live THEN e.kind
  WHEN e.kind='node' THEN 'deletedNode' ELSE 'deletedLink' END
 INTO was_live,old_version,old_item
 FROM truss.graph_copy_item c WHERE (c.kind,c.type_id,c.key_sha256)=(e.kind,e.type_id,e.key_hash);
 key_cells:=coalesce(old_item->'key',item->'key');
 IF e.operation>=3 THEN
  IF was_live IS NOT TRUE THEN RETURN jsonb_build_object('change','unchanged'); END IF;
  disposition:='deleted';
  version:=old_version+1;
  rendered:=truss.runtime_graph_copy_item_text(e.kind,jsonb_build_object('type',item->'type','key',key_cells),NULL);
 ELSE
  SELECT k.prop_ids INTO STRICT key_props FROM truss.key_def k WHERE (k.type_id,k.key_num)=(e.record_type,e.key_num);
  SELECT v.named,v.props INTO named,props FROM truss.runtime_graph_batch_values(e.record_type,key_props,item->'values') v;
  content:=jsonb_build_object('type',item->'type','key',key_cells,'values',named);
  IF e.kind='link' THEN
   content:=content || jsonb_build_object(
    'source',truss.runtime_graph_batch_node_ref(e.source_type,e.source_hash,e.source_id,item->'source',submitted),
    'target',truss.runtime_graph_batch_node_ref(e.target_type,e.target_hash,e.target_id,item->'target',submitted));
  END IF;
  IF was_live AND old_item-'version'=content THEN RETURN jsonb_build_object('change','unchanged'); END IF;
  disposition:=CASE WHEN was_live THEN 'changed' ELSE 'created' END;
  version:=CASE WHEN was_live THEN old_version+1 ELSE 1 END;
  rendered:=truss.runtime_graph_copy_item_text(e.kind,content,version);
  props:=props||(
   SELECT jsonb_object_agg(prop_id::text,key_cells->(ord::int-1))
   FROM unnest(key_props) WITH ORDINALITY p(prop_id,ord));
 END IF;
 key_bytes:=truss.runtime_graph_batch_key(e.record_type,e.key_num,item->'key');
 object_id:=CASE WHEN disposition='created' THEN object_ids[-e.object_id::int] ELSE e.object_id END;
 edge_id:=CASE WHEN disposition='created' THEN edge_ids[-e.object_id::int] ELSE e.edge_id END;
 source_id:=CASE WHEN e.source_id<0 THEN object_ids[-e.source_id::int] ELSE e.source_id END;
 target_id:=CASE WHEN e.target_id<0 THEN object_ids[-e.target_id::int] ELSE e.target_id END;
 RETURN jsonb_build_object('kind',e.kind,'type_id',e.type_id,'record_type',e.record_type,'key_num',e.key_num,
  'key_bytes',key_bytes,'object_id',object_id,'edge_id',edge_id,'source_id',source_id,'source_type',e.source_type,
  'target_id',target_id,'target_type',e.target_type,'version',version,'item',rendered,'props',props,
  'key_transport',convert_to('umf-key-tuple-v1:hex:'||encode(key_bytes,'hex'),'UTF8'),
  'change',disposition);
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_render(jsonb,jsonb,bigint[],bigint[]) FROM PUBLIC;

-- The limit is on candidate rows, including those the plan already removes.
-- Count and check the very same capped prefix from the directional index.
-- A 2,049th incident row must survive because the entire batch names at most 2,048 keys.
CREATE FUNCTION truss.runtime_graph_batch_incident(node_id bigint,outgoing boolean,named_edges jsonb,budget int)
RETURNS TABLE(scanned int,survives boolean)
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp SET enable_bitmapscan=off AS $$
DECLARE cap int:=least(budget,2049);
BEGIN
 IF outgoing THEN
  SELECT count(*),coalesce(bool_or(NOT named_edges ? e.id::text),false) INTO scanned,survives
  FROM (SELECT id FROM truss.edge WHERE source_id=node_id LIMIT cap) e;
 ELSE
  SELECT count(*),coalesce(bool_or(NOT named_edges ? e.id::text),false) INTO scanned,survives
  FROM (SELECT id FROM truss.edge WHERE target_id=node_id LIMIT cap) e;
 END IF;
 RETURN NEXT;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_incident(bigint,boolean,jsonb,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_degree(node_id bigint,rel_id int,outgoing boolean,threshold int)
RETURNS int
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp SET enable_bitmapscan=off AS $$
DECLARE scanned int;
BEGIN
 IF outgoing THEN
  SELECT count(*) INTO scanned FROM (
   SELECT 1 FROM truss.edge WHERE source_id=node_id AND rel_type_id=rel_id LIMIT threshold) e;
 ELSE
  SELECT count(*) INTO scanned FROM (
   SELECT 1 FROM truss.edge WHERE target_id=node_id AND rel_type_id=rel_id LIMIT threshold) e;
 END IF;
 RETURN scanned;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_degree(bigint,int,boolean,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_multiplicity(items jsonb[],deleted_nodes jsonb,budget int)
RETURNS bytea
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE side record; threshold bigint; scanned int; final_degree int; diagnostics jsonb[];
BEGIN
 FOR side IN
  WITH endpoint_changes AS (
   SELECT a.seq AS seq,a.type_id AS rel_id,e.node_id,e.outgoing,e.delta
   FROM truss.runtime_graph_batch_entries(items) a
   CROSS JOIN LATERAL (VALUES
    (a.old_source,true,-1,a.source_id),(a.source_id,true,1,a.old_source),
    (a.old_target,false,-1,a.target_id),(a.target_id,false,1,a.old_target)
   ) e(node_id,outgoing,delta,other_id)
   WHERE a.kind='link' AND e.node_id IS NOT NULL AND e.node_id IS DISTINCT FROM e.other_id
    AND NOT deleted_nodes ? e.node_id::text
  ), new_node_sides AS MATERIALIZED (
   SELECT a.seq,e.rel_type_id AS rel_id,a.object_id AS node_id,e.outgoing,0 AS delta
   FROM truss.runtime_graph_batch_entries(items) a
   CROSS JOIN LATERAL (
    SELECT r.rel_type_id,s.outgoing FROM truss.rel_def r CROSS JOIN (VALUES (true),(false)) s(outgoing)
    WHERE r.retired_rev IS NULL AND CASE WHEN s.outgoing
      THEN r.target_min<>0 OR r.target_max IS NOT NULL
      ELSE r.source_min<>0 OR r.source_max IS NOT NULL END AND EXISTS (
     SELECT FROM truss.rel_endpoint p WHERE p.rel_type_id=r.rel_type_id
      AND CASE WHEN s.outgoing THEN p.source_type ELSE p.target_type END=a.type_id)
   ) e
   WHERE a.operation=1 AND a.object_id<0
   LIMIT budget+1
  ), affected AS (
   SELECT node_id,rel_id,outgoing,sum(delta)::int AS delta,array_agg(DISTINCT seq ORDER BY seq) AS causes
   FROM (SELECT * FROM endpoint_changes UNION ALL SELECT * FROM new_node_sides) a
   GROUP BY node_id,rel_id,outgoing
  )
  SELECT a.*,CASE WHEN outgoing THEN r.target_min ELSE r.source_min END AS minimum,
   CASE WHEN outgoing THEN r.target_max ELSE r.source_max END AS maximum,
   jsonb_build_array(r.document_id,r.module,r.rel_id) AS label
  FROM affected a JOIN truss.rel_def r ON r.rel_type_id=a.rel_id
  WHERE r.retired_rev IS NULL AND CASE WHEN a.outgoing
   THEN r.target_min<>0 OR r.target_max IS NOT NULL
   ELSE r.source_min<>0 OR r.source_max IS NOT NULL END
  ORDER BY a.causes[1],a.rel_id,a.outgoing,a.node_id
 LOOP
  IF budget=0 THEN RETURN truss.runtime_graph_batch_refusal('work_limit'); END IF;
  budget:=budget-1;
  IF side.minimum=0 AND side.maximum IS NULL THEN CONTINUE; END IF;
  scanned:=0;
  IF side.node_id>0 AND side.delta<=coalesce(side.maximum,side.delta) THEN
   -- Need at most a minimum witness when there is no upper bound, or the
   -- first overflow witness otherwise. Account for the final degree delta.
   threshold:=greatest(0,side.minimum::bigint-side.delta,side.maximum::bigint+1-side.delta);
   scanned:=truss.runtime_graph_batch_degree(side.node_id,side.rel_id,side.outgoing,least(budget,threshold)::int);
   IF scanned=budget AND scanned<threshold THEN RETURN truss.runtime_graph_batch_refusal('work_limit'); END IF;
   budget:=budget-scanned;
  END IF;
  final_degree:=scanned+side.delta;
  IF final_degree<side.minimum OR final_degree>side.maximum THEN
   SELECT array_agg(truss.runtime_graph_batch_diagnostic((items[i]->>'operation')::int,(items[i]->>'idx')::int)||jsonb_build_object(
    'side',CASE WHEN side.outgoing THEN 'source' ELSE 'target' END,'relationship',side.label) ORDER BY i)
   INTO diagnostics FROM unnest(side.causes[1:101]) i;
   RETURN truss.runtime_graph_batch_refusal('multiplicity',diagnostics,cardinality(side.causes)>100);
  END IF;
 END LOOP;
 RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_multiplicity(jsonb[],jsonb,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_batch_write(submitted jsonb, items jsonb[], revision int, delta_count int)
RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE e record; n int:=cardinality(items); i int; phase int; delta jsonb; writer_xid xid8;
 object_ids bigint[]; edge_ids bigint[]; expected_inserts bigint; expected_updates bigint;
 namespaces jsonb; mismatched bigint; written bigint;
BEGIN
 writer_xid:=truss.runtime_graph_copy_begin();
 object_ids:=array_fill(NULL::bigint,ARRAY[n]);
 edge_ids:=array_fill(NULL::bigint,ARRAY[n]);
 FOR i IN 1..n LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[items[i]]);
  IF e.change='created' THEN
   object_ids[i]:=nextval('truss.id_seq');
   IF e.kind='link' THEN edge_ids[i]:=nextval('truss.id_seq'); END IF;
  END IF;
 END LOOP;
 FOREACH phase IN ARRAY ARRAY[1,4,2,3] LOOP
  SELECT coalesce(jsonb_object_agg(k.record_type||':'||k.key_num,truss.runtime_graph_copy_key_namespace(k.record_type,k.key_num)),'{}')
  INTO namespaces
  FROM (SELECT DISTINCT a.record_type,a.key_num FROM truss.runtime_graph_batch_entries(items) a
   WHERE phase IN (1,2) AND a.operation=phase AND a.change<>'unchanged') k;
  SELECT coalesce(jsonb_agg(r.delta ORDER BY a.seq),'[]'),
   count(*) FILTER (WHERE r.delta->>'change' IS DISTINCT FROM a.change),
   count(*) FILTER (WHERE a.change='created'),count(*) FILTER (WHERE a.change='changed')
  INTO delta,mismatched,expected_inserts,expected_updates
  FROM truss.runtime_graph_batch_entries(items) a
  CROSS JOIN LATERAL (SELECT truss.runtime_graph_batch_render(submitted,items[a.seq],object_ids,edge_ids)
   || CASE WHEN phase IN (1,2) THEN jsonb_build_object('namespace_bytes',namespaces->(a.record_type||':'||a.key_num))
      ELSE '{}'::jsonb END AS delta) r
  WHERE a.operation=phase AND a.change<>'unchanged';
  IF mismatched>0 THEN
   RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
  END IF;
  written:=jsonb_array_length(delta);
  IF written=0 THEN CONTINUE; END IF;
  IF phase IN (1,2) THEN
   IF truss.runtime_graph_copy_put_records(delta,revision)
    IS DISTINCT FROM ARRAY[expected_inserts,expected_inserts,expected_updates] THEN
    RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
   END IF;
   IF phase=2 THEN
    IF truss.runtime_graph_copy_put_edges(delta,revision) IS DISTINCT FROM ARRAY[expected_inserts,expected_updates] THEN
     RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
    END IF;
   END IF;
  ELSE
   IF phase=4 THEN
    IF truss.runtime_graph_copy_delete_edges(delta)<>written THEN
     RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
    END IF;
   END IF;
   IF truss.runtime_graph_copy_delete_records(delta,CASE WHEN phase=4 THEN 'link' ELSE 'node' END)
    IS DISTINCT FROM ARRAY[written,written] THEN
    RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
   END IF;
  END IF;
  IF truss.runtime_graph_copy_write_items(delta,writer_xid)<>written THEN
   RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
  END IF;
  PERFORM truss.runtime_graph_copy_verify_rows(delta,revision);
  IF (
   WITH d AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(delta))
   SELECT count(*) FROM d JOIN truss.graph_copy_item c ON (c.kind,c.type_id,c.key_sha256)=(d.kind,d.type_id,sha256(d.key_bytes))
   WHERE c.key_bytes=d.key_bytes AND c.xid=writer_xid AND c.live=(d.change<>'deleted')
    AND c.version=d.version AND c.item=d.item
    AND c.object_id IS NOT DISTINCT FROM CASE WHEN c.live THEN d.object_id END
    AND c.edge_id IS NOT DISTINCT FROM CASE WHEN c.live THEN d.edge_id END
  )<>written THEN RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000'; END IF;
 END LOOP;
 PERFORM truss.runtime_graph_copy_end();

 IF (SELECT count(*) FROM truss.graph_copy_item WHERE xid=writer_xid)<>delta_count THEN
  RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
 END IF;
EXCEPTION WHEN integrity_constraint_violation THEN
 RAISE EXCEPTION 'copy-store writes violate storage constraints' USING ERRCODE='55000',DETAIL=SQLERRM;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_batch_write(jsonb,jsonb[],int,int) FROM PUBLIC;

CREATE FUNCTION truss.graph_apply_batch(original_batch bytea,expected_release text,expected_digest text)
RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off
 SET TimeZone='UTC' SET bytea_output=hex SET enable_seqscan=off
 SET enable_hashjoin=off SET enable_mergejoin=off AS $$
DECLARE actor oid; revision int; state truss.graph_copy_state%ROWTYPE;
 input_text text; submitted jsonb; item jsonb; array_name text;
 e record; other record; entry jsonb; items jsonb[]:='{}';
 idx int; op int; n int:=0; i int; j int; side int;
 ref jsonb; previous_ref jsonb; route text; endpoint_type int; endpoint_hash bytea;
 bytes bytea; source_bytes bytea; target_bytes bytea;
 source_key_num smallint; prop_ids int[]; value_fields text[]; fields text[];
 diagnostics jsonb[]:='{}'; clipped boolean:=false;
 old_item record; previous record; incident record; group_of_keys record;
 nodes jsonb; named_edges jsonb; deleted_nodes jsonb; ref_owners jsonb:='{}';
 final_id bigint; budget int:=65536; refusal bytea; delta jsonb;
 created int:=0; changed int:=0; deleted int:=0; unchanged int:=0;
BEGIN
 actor:=truss.runtime_person(false);
 PERFORM truss.runtime_graph_copy_require(expected_release,expected_digest);
 IF octet_length(original_batch)>2097152 THEN RETURN truss.runtime_graph_batch_refusal('too_large'); END IF;
 IF NOT pg_try_advisory_xact_lock(1953658227,1735549296) THEN RETURN truss.runtime_graph_batch_refusal('busy'); END IF;
 SELECT rev INTO STRICT revision FROM truss.schema_head WHERE id=1 FOR SHARE NOWAIT;
 SELECT * INTO STRICT state FROM truss.graph_copy_state WHERE singleton FOR NO KEY UPDATE NOWAIT;
 IF state.write_xid=pg_current_xact_id_if_assigned() THEN RETURN truss.runtime_graph_batch_refusal('second_write'); END IF;
 PERFORM truss.runtime_graph_copy_grants(state.modules,actor);
 PERFORM set_config('truss_batch.id',replace(gen_random_uuid()::text,'-',''),true);

 BEGIN
  input_text:=convert_from(original_batch,'UTF8');
  IF (input_text IS JSON OBJECT WITH UNIQUE KEYS) IS NOT TRUE THEN
   RAISE EXCEPTION 'unique batch object required' USING ERRCODE='22023';
  END IF;
  submitted:=input_text::jsonb;
 EXCEPTION WHEN data_exception THEN
  RAISE EXCEPTION 'unique UTF-8 batch object required' USING ERRCODE='22023';
 END;
 IF submitted-ARRAY['interfaceVersion','putNodes','putLinks','deleteNodes','deleteLinks']<>'{}'::jsonb
  OR submitted->>'interfaceVersion' IS DISTINCT FROM 'truss-graph-apply-batch/0.1.0'
  OR jsonb_typeof(submitted->'putNodes') IS DISTINCT FROM 'array'
  OR jsonb_typeof(submitted->'putLinks') IS DISTINCT FROM 'array'
  OR jsonb_typeof(submitted->'deleteNodes') IS DISTINCT FROM 'array'
  OR jsonb_typeof(submitted->'deleteLinks') IS DISTINCT FROM 'array'
  OR jsonb_path_exists(submitted,'strict $.** ? (@.type() == "number")') THEN
  RAISE EXCEPTION 'closed graph batch required' USING ERRCODE='22023';
 END IF;
 FOR op IN 1..4 LOOP n:=n+jsonb_array_length(submitted->truss.runtime_graph_batch_array(op)); END LOOP;
 IF n>2048 THEN RETURN truss.runtime_graph_batch_refusal('too_large'); END IF;
 IF n=0 THEN RAISE EXCEPTION 'graph batch entries required' USING ERRCODE='22023'; END IF;

 -- Check every wire envelope before reporting catalog failures.
 FOR op IN 1..4 LOOP
  IF EXISTS(
   SELECT FROM jsonb_array_elements(submitted->truss.runtime_graph_batch_array(op)) a(body)
   WHERE jsonb_typeof(a.body)<>'object' OR NOT truss.runtime_graph_replace_ref_shape(a.body)
    OR (op<=2 AND jsonb_typeof(a.body->'values') IS DISTINCT FROM 'object')
    OR CASE op WHEN 1 THEN a.body-ARRAY['type','key','values']<>'{}'::jsonb
     WHEN 2 THEN a.body-ARRAY['type','key','values','source','target']<>'{}'::jsonb OR EXISTS(
      SELECT FROM (VALUES (a.body->'source'),(a.body->'target')) ends(ref)
      WHERE NOT truss.runtime_graph_replace_ref_shape(ends.ref) OR ends.ref-ARRAY['type','key']<>'{}'::jsonb)
     ELSE a.body-ARRAY['type','key']<>'{}'::jsonb END
  ) THEN RAISE EXCEPTION 'closed graph batch entry or endpoint required' USING ERRCODE='22023'; END IF;
 END LOOP;

 FOR op IN 1..4 LOOP
  array_name:=truss.runtime_graph_batch_array(op);
  FOR item,idx IN SELECT body,(ordinality-1)::int FROM jsonb_array_elements(submitted->array_name) WITH ORDINALITY a(body) LOOP
   SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY['{}'::jsonb]);
   e.operation:=op; e.idx:=idx;
   fields:='{}'; bytes:=NULL;
   IF op IN (1,3) THEN
    e.kind:='node';
    SELECT t.type_id,t.type_id,k.key_num,k.prop_ids INTO e.type_id,e.record_type,e.key_num,prop_ids
    FROM truss.type_def t JOIN truss.key_def k USING(type_id)
    WHERE (t.document_id,t.module,t.element)=(item#>>'{type,0}',item#>>'{type,1}',item#>>'{type,2}')
     AND state.scopes ? t.type_id::text AND k.is_primary AND k.retired_rev IS NULL;
   ELSE
    e.kind:='link';
    SELECT r.rel_type_id,r.assoc_type_id,k.key_num,k.prop_ids INTO e.type_id,e.record_type,e.key_num,prop_ids
    FROM truss.rel_def r JOIN truss.key_def k ON k.type_id=r.assoc_type_id
    WHERE (r.document_id,r.module,r.rel_id)=(item#>>'{type,0}',item#>>'{type,1}',item#>>'{type,2}')
     AND r.retired_rev IS NULL AND k.is_primary AND k.retired_rev IS NULL;
   END IF;
   IF e.type_id IS NULL THEN
    fields:=array_append(fields,'type');
   ELSE
    IF e.kind='node' OR octet_length(convert_to(item#>>'{key,0,text}','UTF8')) BETWEEN 1 AND 2688 THEN
     bytes:=truss.runtime_graph_batch_key(e.record_type,e.key_num,item->'key');
    END IF;
    IF bytes IS NULL THEN fields:=array_append(fields,'key'); END IF;
    IF op<=2 THEN
     SELECT v.invalid INTO value_fields FROM truss.runtime_graph_batch_values(e.record_type,prop_ids,item->'values') v;
     fields:=fields||value_fields;
    END IF;
    IF op=2 THEN
     SELECT * INTO e.source_type,source_bytes FROM truss.runtime_graph_batch_node_key(state.scopes,item->'source');
     SELECT * INTO e.target_type,target_bytes FROM truss.runtime_graph_batch_node_key(state.scopes,item->'target');
     e.source_hash:=sha256(source_bytes); e.target_hash:=sha256(target_bytes);
     IF source_bytes IS NULL OR NOT EXISTS(SELECT FROM truss.rel_endpoint p
       WHERE p.rel_type_id=e.type_id AND p.source_type=e.source_type) THEN
      fields:=array_append(fields,'source');
     END IF;
     IF target_bytes IS NULL OR NOT EXISTS(SELECT FROM truss.rel_endpoint p
       WHERE p.rel_type_id=e.type_id AND p.target_type=e.target_type)
      OR (source_bytes IS NOT NULL AND NOT 'source'=ANY(fields) AND NOT EXISTS(SELECT FROM truss.rel_endpoint p
       WHERE (p.rel_type_id,p.source_type,p.target_type)=(e.type_id,e.source_type,e.target_type))) THEN
      fields:=array_append(fields,'target');
     END IF;
    END IF;
   END IF;
   IF cardinality(fields)>0 THEN
    SELECT ARRAY(SELECT DISTINCT f COLLATE "C" FROM unnest(fields) f ORDER BY 1 LIMIT 6) INTO fields;
    clipped:=clipped OR cardinality(fields)>5;
    IF cardinality(diagnostics)<=100 THEN diagnostics:=array_append(diagnostics,truss.runtime_graph_batch_diagnostic(e.operation,e.idx,fields)); END IF;
   END IF;
   e.key_hash:=sha256(bytes);
   items:=array_append(items,to_jsonb(e));
  END LOOP;
 END LOOP;
 IF cardinality(diagnostics)>0 THEN RETURN truss.runtime_graph_batch_refusal('invalid',diagnostics,clipped); END IF;

 -- A digest identifies a candidate only. Re-derive and compare the full key
 -- on a match, including repeated authored entries and endpoint references.
 FOR group_of_keys IN
  SELECT array_agg(a.seq::int ORDER BY a.seq) AS ords
  FROM truss.runtime_graph_batch_entries(items) a GROUP BY a.kind,a.type_id,a.key_hash HAVING count(*)>1
 LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[items[group_of_keys.ords[1]]]);
  item:=submitted->truss.runtime_graph_batch_array(e.operation)->e.idx;
  bytes:=truss.runtime_graph_batch_key(e.record_type,e.key_num,item->'key');
  FOREACH i IN ARRAY group_of_keys.ords[2:] LOOP
   SELECT * INTO STRICT other FROM truss.runtime_graph_batch_entries(ARRAY[items[i]]);
   item:=submitted->truss.runtime_graph_batch_array(other.operation)->other.idx;
   IF bytes IS DISTINCT FROM truss.runtime_graph_batch_key(other.record_type,other.key_num,item->'key') THEN
    RAISE EXCEPTION 'copy-store key hash collision' USING ERRCODE='55000';
   END IF;
  END LOOP;
 END LOOP;
 SELECT coalesce(array_agg(truss.runtime_graph_batch_diagnostic((items[a.seq]->>'operation')::int,(items[a.seq]->>'idx')::int) ORDER BY a.seq),'{}')
 INTO diagnostics FROM (
  SELECT seq FROM (
   SELECT i.seq,count(*) OVER(PARTITION BY i.kind,i.type_id,i.key_hash) AS copies FROM truss.runtime_graph_batch_entries(items) i
  ) grouped WHERE copies>1 ORDER BY seq LIMIT 101
 ) a;
 IF cardinality(diagnostics)>0 THEN RETURN truss.runtime_graph_batch_refusal('duplicate',diagnostics); END IF;

 FOR i IN 1..n LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[items[i]]);
  item:=submitted->truss.runtime_graph_batch_array(e.operation)->e.idx;
  bytes:=truss.runtime_graph_batch_key(e.record_type,e.key_num,item->'key');
  SELECT * INTO old_item FROM truss.runtime_graph_batch_lookup(e.kind,e.type_id,e.key_hash,bytes);
  e.object_id:=old_item.object_id; e.edge_id:=old_item.edge_id;
  IF e.operation<=2 AND old_item.live IS NOT TRUE THEN e.object_id:=-i; END IF;
  IF e.edge_id IS NOT NULL THEN
   SELECT ed.source_id,ed.target_id INTO STRICT e.old_source,e.old_target FROM truss.edge ed WHERE ed.id=e.edge_id;
  END IF;
  items[i]:=to_jsonb(e);
 END LOOP;
 SELECT coalesce(jsonb_object_agg(a.type_id::text||':'||encode(a.key_hash,'hex'),a.seq),'{}')
 INTO nodes FROM truss.runtime_graph_batch_entries(items) a WHERE a.kind='node';

 FOR i IN 1..n LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[items[i]]);
  IF e.operation<>2 THEN CONTINUE; END IF;
  item:=submitted->'putLinks'->e.idx;
  fields:='{}';
  FOR side IN 1..2 LOOP
   IF side=1 THEN ref:=item->'source'; endpoint_type:=e.source_type; endpoint_hash:=e.source_hash;
   ELSE ref:=item->'target'; endpoint_type:=e.target_type; endpoint_hash:=e.target_hash;
   END IF;
   SELECT k.key_num INTO STRICT source_key_num FROM truss.key_def k
   WHERE k.type_id=endpoint_type AND k.is_primary AND k.retired_rev IS NULL;
   bytes:=truss.runtime_graph_batch_key(endpoint_type,source_key_num,ref->'key');
   route:=endpoint_type::text||':'||encode(endpoint_hash,'hex');
   SELECT * INTO previous FROM truss.runtime_graph_batch_lookup('node',endpoint_type,endpoint_hash,bytes);
   final_id:=previous.object_id;
   j:=(nodes->>route)::int;
   IF j IS NOT NULL THEN
    SELECT * INTO STRICT other FROM truss.runtime_graph_batch_entries(ARRAY[items[j]]);
    previous_ref:=submitted->truss.runtime_graph_batch_array(other.operation)->other.idx;
    final_id:=CASE WHEN other.operation=1 THEN other.object_id END;
   ELSE
    j:=(ref_owners->>route)::int;
    IF j IS NULL THEN
     ref_owners:=ref_owners||jsonb_build_object(route,CASE WHEN side=1 THEN i ELSE -i END);
     previous_ref:=NULL;
    ELSE
     previous_ref:=submitted->'putLinks'->((items[abs(j)]->>'idx')::int)->CASE WHEN j>0 THEN 'source' ELSE 'target' END;
    END IF;
   END IF;
   IF previous_ref IS NOT NULL AND bytes IS DISTINCT FROM
    truss.runtime_graph_batch_key(endpoint_type,source_key_num,previous_ref->'key') THEN
    RAISE EXCEPTION 'copy-store key hash collision' USING ERRCODE='55000';
   END IF;
   IF side=1 THEN e.source_id:=final_id; ELSE e.target_id:=final_id; END IF;
   IF final_id IS NULL THEN fields:=array_append(fields,CASE WHEN side=1 THEN 'source' ELSE 'target' END); END IF;
  END LOOP;
  IF cardinality(fields)>0 AND cardinality(diagnostics)<=100 THEN
   diagnostics:=array_append(diagnostics,truss.runtime_graph_batch_diagnostic(e.operation,e.idx,fields));
  END IF;
  items[i]:=to_jsonb(e);
 END LOOP;
 IF cardinality(diagnostics)>0 THEN RETURN truss.runtime_graph_batch_refusal('missing_end',diagnostics); END IF;

 SELECT coalesce(jsonb_object_agg(a.edge_id::text,true),'{}') INTO named_edges
 FROM truss.runtime_graph_batch_entries(items) a WHERE a.kind='link' AND a.edge_id IS NOT NULL;
 SELECT coalesce(jsonb_object_agg(a.object_id::text,true),'{}') INTO deleted_nodes
 FROM truss.runtime_graph_batch_entries(items) a WHERE a.operation=3 AND a.object_id IS NOT NULL;
 FOREACH entry IN ARRAY items LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[entry]);
  IF e.operation<>3 OR e.object_id IS NULL THEN CONTINUE; END IF;
  FOR side IN 1..2 LOOP
   SELECT * INTO incident FROM truss.runtime_graph_batch_incident(e.object_id,side=1,named_edges,budget);
   IF incident.survives THEN RETURN truss.runtime_graph_batch_refusal('has_edges',ARRAY[truss.runtime_graph_batch_diagnostic(e.operation,e.idx)]); END IF;
   IF incident.scanned=budget THEN RETURN truss.runtime_graph_batch_refusal('work_limit'); END IF;
   budget:=budget-incident.scanned;
  END LOOP;
 END LOOP;
 refusal:=truss.runtime_graph_batch_multiplicity(items,deleted_nodes,budget);
 IF refusal IS NOT NULL THEN RETURN refusal; END IF;

 FOR i IN 1..n LOOP
  SELECT * INTO STRICT e FROM truss.runtime_graph_batch_entries(ARRAY[items[i]]);
  delta:=truss.runtime_graph_batch_render(submitted,to_jsonb(e),NULL,NULL);
  IF octet_length(convert_to(delta->>'item','UTF8'))>1048576 AND cardinality(diagnostics)<=100 THEN
   diagnostics:=array_append(diagnostics,truss.runtime_graph_batch_diagnostic(e.operation,e.idx));
  END IF;
  e.change:=delta->>'change';
  items[i]:=to_jsonb(e);
  CASE e.change
   WHEN 'created' THEN created:=created+1;
   WHEN 'changed' THEN changed:=changed+1;
   WHEN 'deleted' THEN deleted:=deleted+1;
   WHEN 'unchanged' THEN unchanged:=unchanged+1;
  END CASE;
 END LOOP;
 IF cardinality(diagnostics)>0 THEN RETURN truss.runtime_graph_batch_refusal('too_large',diagnostics); END IF;

 PERFORM truss.runtime_graph_batch_write(submitted,items,revision,created+changed+deleted);
 PERFORM set_config('truss_batch.id','',true);
 RETURN convert_to(jsonb_build_object('outcome','applied','created',created::text,'changed',changed::text,
  'deleted',deleted::text,'unchanged',unchanged::text)::text,'UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_apply_batch(bytea,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_apply_batch(original_batch bytea,expected_release text,expected_digest text)
RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_apply_batch(bytea,text,text)'::regprocedure,'write');
 RETURN truss.graph_apply_batch(original_batch,expected_release,expected_digest);
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_apply_batch(bytea,text,text) FROM PUBLIC;
