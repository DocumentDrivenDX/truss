-- SPDX-License-Identifier: MIT OR Apache-2.0
-- Copy-store replace preflight and differences (CONTRACT-016).

CREATE FUNCTION truss.runtime_graph_replace_ref_shape(ref jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT CASE WHEN jsonb_typeof(ref->'type')='array' AND jsonb_typeof(ref->'key')='array'
  THEN jsonb_array_length(ref->'type')=3 AND NOT EXISTS (
   SELECT FROM jsonb_array_elements(ref->'type') t WHERE jsonb_typeof(t.value)<>'string')
  ELSE false END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_ref_shape(jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_replace_key(record_type int,key_number smallint,cells jsonb) RETURNS bytea
LANGUAGE plpgsql VOLATILE STRICT SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 RETURN truss.derive_catalog_key_tuple(record_type,key_number,cells);
EXCEPTION WHEN invalid_parameter_value OR program_limit_exceeded THEN
 -- PL/pgSQL also matches class 54 subclasses here. Only the tuple and transport budgets are input refusals.
 IF SQLSTATE NOT IN ('22023','54000') THEN RAISE; END IF;
 RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_key(int,smallint,jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_item_text(kind text,content jsonb,version bigint) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_build_object(
  CASE WHEN version IS NOT NULL THEN kind WHEN kind='node' THEN 'deletedNode' ELSE 'deletedLink' END,
  CASE WHEN version IS NOT NULL THEN content||jsonb_build_object('version',version::text) ELSE content END)::text;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_item_text(text,jsonb,bigint) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_key_namespace(record_type int,key_number smallint) RETURNS bytea
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT convert_to(jsonb_build_object('profile','truss-string-key-namespace/0.2',
  'installationId',i.installation_id::text,'sourceEpoch',i.source_epoch::text,'typeId',record_type::text,
  'keyNumber',key_number::text,'definitionPin',m.definition_pin,'encoding','umf-key-tuple-v1')::text,'UTF8')
 FROM truss.runtime_current_installation() i
 CROSS JOIN LATERAL truss.runtime_owned_definition_metadata('key',record_type,key_number::int) m;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_key_namespace(int,smallint) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_replace_refusal(reason text) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_build_object('outcome','refused','reason',reason,'total','0','scopes','[]'::jsonb,'nodes','[]'::jsonb,'links','[]'::jsonb);
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_refusal(text) FROM PUBLIC;

-- The owner supplies the actor obtained by the public replace routine. This
-- routine takes locks and computes a plan. It never opens the write guard.
CREATE FUNCTION truss.runtime_graph_replace_check(original_set bytea,original_options bytea,actor oid,
 expected_release text,expected_digest text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE state truss.graph_copy_state%ROWTYPE;
 head int; input_text text; options_text text; submitted jsonb; options jsonb;
 answer jsonb; has_collision boolean;
BEGIN
 PERFORM truss.runtime_graph_copy_require(expected_release,expected_digest);
 IF octet_length(original_set)>16777216 THEN RETURN truss.runtime_graph_replace_refusal('too_large'); END IF;
 IF NOT pg_try_advisory_xact_lock(1953658227,1735549296) THEN RETURN truss.runtime_graph_replace_refusal('busy'); END IF;
 SELECT rev INTO STRICT head FROM truss.schema_head WHERE id=1 FOR SHARE NOWAIT;
 SELECT * INTO STRICT state FROM truss.graph_copy_state WHERE singleton FOR NO KEY UPDATE NOWAIT;
 IF state.write_xid=pg_current_xact_id_if_assigned() THEN
  RETURN truss.runtime_graph_replace_refusal('second_replace');
 END IF;
 PERFORM truss.runtime_graph_copy_grants(state.modules,actor);
 IF original_set IS NULL OR original_options IS NULL OR octet_length(original_options)>1048576 THEN
  RAISE EXCEPTION 'bounded replace set and options required' USING ERRCODE='22023';
 END IF;
 BEGIN
  input_text:=convert_from(original_set,'UTF8'); options_text:=convert_from(original_options,'UTF8');
  IF input_text IS NOT JSON OBJECT WITH UNIQUE KEYS OR options_text IS NOT JSON OBJECT WITH UNIQUE KEYS THEN
   RAISE EXCEPTION 'unique replace set and options objects required' USING ERRCODE='22023';
  END IF;
  submitted:=input_text::jsonb; options:=options_text::jsonb;
 EXCEPTION WHEN data_exception THEN
  RAISE EXCEPTION 'unique UTF-8 replace set and options objects required' USING ERRCODE='22023';
 END;
 IF submitted-ARRAY['interfaceVersion','scopes']<>'{}'::jsonb
  OR submitted->>'interfaceVersion' IS DISTINCT FROM 'truss-graph-replace/0.1.0'
  OR jsonb_typeof(submitted->'scopes') IS DISTINCT FROM 'array'
  OR options-ARRAY['remove','allowEmpty']<>'{}'::jsonb
  OR jsonb_typeof(options->'remove') IS DISTINCT FROM 'array'
  OR jsonb_typeof(options->'allowEmpty') IS DISTINCT FROM 'boolean'
  OR jsonb_path_exists(submitted,'strict $.** ? (@.type() == "number")') THEN
  RAISE EXCEPTION 'closed replace set and options required' USING ERRCODE='22023';
 END IF;
 IF EXISTS(SELECT FROM jsonb_array_elements(options->'remove') r WHERE jsonb_typeof(r.value)<>'string')
  OR EXISTS(SELECT FROM jsonb_array_elements(submitted->'scopes') s WHERE jsonb_typeof(s.value)<>'object'
   OR s.value-ARRAY['name','nodes','links']<>'{}'::jsonb OR jsonb_typeof(s.value->'name') IS DISTINCT FROM 'string'
   OR jsonb_typeof(s.value->'nodes') IS DISTINCT FROM 'array' OR jsonb_typeof(s.value->'links') IS DISTINCT FROM 'array') THEN
  RAISE EXCEPTION 'closed replace scopes required' USING ERRCODE='22023';
 END IF;
 IF EXISTS(
  SELECT FROM jsonb_array_elements(submitted->'scopes') s CROSS JOIN LATERAL (
   SELECT value AS item,false AS edge FROM jsonb_array_elements(s.value->'nodes')
   UNION ALL SELECT value,true FROM jsonb_array_elements(s.value->'links')
  ) i WHERE jsonb_typeof(item)<>'object' OR NOT truss.runtime_graph_replace_ref_shape(item)
   OR jsonb_typeof(item->'values') IS DISTINCT FROM 'object'
   OR CASE WHEN edge THEN item-ARRAY['type','key','values','source','target']<>'{}'::jsonb
    OR EXISTS(SELECT FROM (VALUES(item->'source'),(item->'target')) e(ref)
     WHERE NOT truss.runtime_graph_replace_ref_shape(ref) OR ref-ARRAY['type','key']<>'{}'::jsonb)
    ELSE item-ARRAY['type','key','values']<>'{}'::jsonb END
 ) THEN RAISE EXCEPTION 'closed replace item or endpoint required' USING ERRCODE='22023'; END IF;

 WITH scopes AS MATERIALIZED (
  SELECT value->>'name' COLLATE "C" AS name,value,ordinality AS seq,
   count(*) OVER (PARTITION BY value->>'name' COLLATE "C") AS copies
  FROM jsonb_array_elements(submitted->'scopes') WITH ORDINALITY
 ), removed AS (
  SELECT DISTINCT value COLLATE "C" AS name FROM jsonb_array_elements_text(options->'remove')
 ), incoming AS MATERIALIZED (
  SELECT i.kind,s.name AS scope_name,i.item,row_number() OVER (ORDER BY i.kind DESC,s.seq,i.seq) AS seq
  FROM scopes s CROSS JOIN LATERAL (
   SELECT 'node' AS kind,value AS item,ordinality AS seq FROM jsonb_array_elements(s.value->'nodes') WITH ORDINALITY
   UNION ALL SELECT 'link',value,ordinality FROM jsonb_array_elements(s.value->'links') WITH ORDINALITY
  ) i
 ), node_types AS MATERIALIZED (
  SELECT t.type_id,k.key_num,k.prop_ids,jsonb_build_array(t.document_id,t.module,t.element) AS label
  FROM truss.type_def t JOIN truss.key_def k USING(type_id)
  WHERE state.scopes ? t.type_id::text AND k.is_primary AND k.retired_rev IS NULL
 ), item_types AS (
  SELECT 'node' AS kind,type_id,type_id AS record_type,key_num,prop_ids,label FROM node_types
  UNION ALL SELECT 'link',r.rel_type_id,r.assoc_type_id,k.key_num,k.prop_ids,jsonb_build_array(r.document_id,r.module,r.rel_id)
  FROM truss.rel_def r JOIN truss.key_def k ON k.type_id=r.assoc_type_id
  WHERE r.retired_rev IS NULL AND k.is_primary AND k.retired_rev IS NULL
 ), end_keys AS MATERIALIZED (
  SELECT e.ref,t.type_id,truss.runtime_graph_replace_key(t.type_id,t.key_num,e.ref->'key') AS key_bytes
  FROM (
   SELECT DISTINCT e.ref FROM incoming i
   CROSS JOIN LATERAL (VALUES(i.item->'source'),(i.item->'target')) e(ref)
   WHERE i.kind='link'
  ) e LEFT JOIN node_types t ON t.label=e.ref->'type'
 ), keyed AS MATERIALIZED (
  SELECT i.*,t.type_id,t.record_type,t.key_num,t.prop_ids,
   CASE WHEN i.kind='node' OR octet_length(convert_to(i.item#>>'{key,0,text}','UTF8')) BETWEEN 1 AND 2688
    THEN truss.runtime_graph_replace_key(t.record_type,t.key_num,i.item->'key') END AS key_bytes,
   s.type_id AS source_type,tgt.type_id AS target_type,s.key_bytes AS source_bytes,tgt.key_bytes AS target_bytes
  FROM incoming i LEFT JOIN item_types t ON t.kind=i.kind AND t.label=i.item->'type'
  LEFT JOIN end_keys s ON s.ref=i.item->'source'
  LEFT JOIN end_keys tgt ON tgt.ref=i.item->'target'
 ), cells AS MATERIALIZED (
  SELECT k.seq,p.name,p.prop_id,p AS definition,
   CASE WHEN NOT (p.prop_id=ANY(k.prop_ids))
     AND truss.valid_authored_object_cell(k.record_type,p.name,k.item->'values'->p.name) IS TRUE
    THEN truss.canonical_authored_object_cell(k.record_type,p.name,k.item->'values'->p.name) END AS cell
  FROM keyed k JOIN truss.prop_def p ON p.type_id=k.record_type AND p.retired_rev IS NULL
  WHERE k.item->'values' ? p.name OR (p.nullability='required' AND NOT (p.prop_id=ANY(k.prop_ids)))
 ), property_values AS (
  SELECT seq,jsonb_object_agg(name,cell) AS named,jsonb_object_agg(prop_id::text,cell) AS props
  FROM cells WHERE cell IS NOT NULL GROUP BY seq
 ), invalid_fields AS (
  SELECT seq,name FROM cells WHERE cell IS NULL OR truss.valid_property_value(cell,definition) IS NOT TRUE
  UNION ALL SELECT k.seq,f.name FROM keyed k CROSS JOIN LATERAL jsonb_object_keys(k.item->'values') f(name)
   WHERE k.record_type IS NOT NULL AND NOT EXISTS (SELECT FROM cells c WHERE c.seq=k.seq AND c.name=f.name)
  UNION ALL SELECT seq,'type' FROM keyed WHERE type_id IS NULL
  UNION ALL SELECT seq,'key' FROM keyed WHERE type_id IS NOT NULL AND key_bytes IS NULL
  UNION ALL SELECT k.seq,e.side
  FROM keyed k CROSS JOIN LATERAL (VALUES('source',k.source_type,k.source_bytes),('target',k.target_type,k.target_bytes)) e(side,typ,bytes)
  WHERE k.kind='link' AND k.type_id IS NOT NULL AND (
   e.bytes IS NULL OR NOT EXISTS(SELECT FROM truss.rel_endpoint p WHERE p.rel_type_id=k.type_id
    AND CASE WHEN e.side='source' THEN p.source_type=e.typ ELSE p.target_type=e.typ END))
  UNION ALL SELECT k.seq,'target' FROM keyed k
  WHERE k.kind='link' AND k.source_bytes IS NOT NULL AND k.target_bytes IS NOT NULL
   AND NOT EXISTS(SELECT FROM truss.rel_endpoint p WHERE p.rel_type_id=k.type_id
    AND p.source_type=k.source_type AND p.target_type=k.target_type)
   AND EXISTS(SELECT FROM truss.rel_endpoint p WHERE p.rel_type_id=k.type_id AND p.source_type=k.source_type)
 ), invalid AS MATERIALIZED (
  SELECT seq,(array_agg(DISTINCT name COLLATE "C" ORDER BY name COLLATE "C"))[1:5] AS fields
  FROM invalid_fields GROUP BY seq
 ), items AS MATERIALIZED (
  SELECT k.*,jsonb_build_object('type',k.item->'type','key',k.item->'key') AS identity,
   coalesce(p.named,'{}') AS named,coalesce(p.props,'{}') AS props,
   count(*) OVER (PARTITION BY k.kind,k.type_id,k.key_bytes) AS copies
  FROM keyed k LEFT JOIN property_values p USING(seq)
  WHERE NOT EXISTS(SELECT FROM invalid)
 ), basic(step,kind,seq,detail,identity,fields) AS MATERIALIZED (
  SELECT 4,k.kind,k.seq,jsonb_build_object('type',k.item->'type','key',k.item->'key'),
   jsonb_build_array(k.item->'type',coalesce(to_jsonb(k.key_bytes),k.item->'key')),b.fields
  FROM invalid b JOIN keyed k USING(seq)
  UNION ALL SELECT 5,'scope',s.seq,to_jsonb(s.name),to_jsonb(s.name),NULL
   FROM scopes s LEFT JOIN removed r ON r.name=s.name WHERE s.copies>1 OR r.name IS NOT NULL
  UNION ALL SELECT issue,i.kind,i.seq,i.identity,jsonb_build_array(i.type_id,i.key_bytes),NULL
   FROM items i CROSS JOIN LATERAL (VALUES(5,i.copies>1),
    (6,i.scope_name IS DISTINCT FROM CASE WHEN i.kind='node' THEN i.item#>>'{key,0,text}' ELSE i.item#>>'{source,key,0,text}' END))
   b(issue,bad) WHERE b.bad
  UNION ALL SELECT 7,'scope',seq,to_jsonb(name),to_jsonb(name),NULL FROM scopes WHERE value->'nodes'='[]'::jsonb
  UNION ALL SELECT 7,'empty',0,'null'::jsonb,'null'::jsonb,NULL
   WHERE options->'allowEmpty'='false'::jsonb AND NOT EXISTS(SELECT FROM scopes)
 ), old_items AS MATERIALIZED (
  SELECT c.*,c.item::jsonb->c.kind AS content FROM truss.graph_copy_item c
  WHERE c.live AND NOT EXISTS(SELECT FROM basic)
 ), unlisted AS MATERIALIZED (
  SELECT DISTINCT o.content#>>'{key,0,text}' COLLATE "C" AS name FROM old_items o WHERE o.kind='node'
   AND NOT EXISTS(SELECT FROM scopes s WHERE s.name=o.content#>>'{key,0,text}')
   AND NOT EXISTS(SELECT FROM removed r WHERE r.name=o.content#>>'{key,0,text}')
 ), eligible AS MATERIALIZED (
  SELECT * FROM items WHERE NOT EXISTS(SELECT FROM basic) AND NOT EXISTS(SELECT FROM unlisted)
 ), matched AS MATERIALIZED (
  -- One join for the complete incoming set. Tombstones also own a key spelling.
  SELECT i.*,o.live,o.object_id,o.edge_id,o.version AS old_version,
   o.key_bytes IS DISTINCT FROM i.key_bytes AND o.key_sha256 IS NOT NULL AS collision,
   o.item::jsonb->CASE WHEN o.live THEN i.kind WHEN i.kind='node' THEN 'deletedNode' ELSE 'deletedLink' END AS previous
  FROM eligible i
  LEFT JOIN truss.graph_copy_item o ON (o.kind,o.type_id,o.key_sha256)=(i.kind,i.type_id,sha256(i.key_bytes))
 ), spelled AS NOT MATERIALIZED (
  SELECT m.*,coalesce(CASE WHEN NOT m.collision THEN m.previous->'key' END,item->'key') AS spelled_key FROM matched m
 ), nodes AS MATERIALIZED (
  SELECT seq,type_id,key_bytes,jsonb_build_object('type',item->'type','key',spelled_key) AS identity
  FROM spelled WHERE kind='node'
 ), link_ends AS MATERIALIZED (
  SELECT i.seq,src.identity AS source,tgt.identity AS target
  FROM eligible i LEFT JOIN nodes src ON (src.type_id,src.key_bytes)=(i.source_type,i.source_bytes)
  LEFT JOIN nodes tgt ON (tgt.type_id,tgt.key_bytes)=(i.target_type,i.target_bytes)
  WHERE i.kind='link'
 ), missing_ends AS MATERIALIZED (
  SELECT seq FROM link_ends WHERE source IS NULL OR target IS NULL
 ), side_counts AS (
  SELECT type_id,source_type AS node_type,source_bytes AS node_key,true AS outgoing,count(*) AS size
   FROM eligible WHERE kind='link' AND NOT EXISTS(SELECT FROM missing_ends) GROUP BY type_id,source_type,source_bytes
  UNION ALL SELECT type_id,target_type,target_bytes,false,count(*)
   FROM eligible WHERE kind='link' AND NOT EXISTS(SELECT FROM missing_ends) GROUP BY type_id,target_type,target_bytes
 ), limits AS (
  SELECT DISTINCT ep.rel_type_id,ep.source_type AS node_type,true AS outgoing,r.target_min AS lower,r.target_max AS upper
   FROM truss.rel_endpoint ep JOIN truss.rel_def r USING(rel_type_id) WHERE r.retired_rev IS NULL
  UNION ALL SELECT DISTINCT ep.rel_type_id,ep.target_type,false,r.source_min,r.source_max
   FROM truss.rel_endpoint ep JOIN truss.rel_def r USING(rel_type_id) WHERE r.retired_rev IS NULL
 ), multiplicity AS (
  SELECT DISTINCT n.seq FROM nodes n JOIN limits l ON l.node_type=n.type_id
   LEFT JOIN side_counts c ON (c.type_id,c.node_type,c.node_key,c.outgoing)=(l.rel_type_id,n.type_id,n.key_bytes,l.outgoing)
  WHERE NOT EXISTS(SELECT FROM missing_ends) AND (coalesce(c.size,0)<l.lower OR coalesce(c.size,0)>l.upper)
 ), early AS MATERIALIZED (
  SELECT * FROM basic
  UNION ALL SELECT 8,'scope',row_number() OVER (ORDER BY name),to_jsonb(name),to_jsonb(name),NULL FROM unlisted
  UNION ALL SELECT issue,i.kind,i.seq,i.identity,jsonb_build_array(i.type_id,i.key_bytes),NULL
   FROM eligible i JOIN (SELECT 9 AS issue,seq FROM missing_ends UNION ALL SELECT 10,seq FROM multiplicity) e USING(seq)
 ), joined AS (
  SELECT i.*,
   props||coalesce((SELECT jsonb_object_agg(prop_id::text,i.spelled_key->(ord::int-1))
    FROM unnest(i.prop_ids) WITH ORDINALITY a(prop_id,ord)),'{}') AS stored_props,
   jsonb_build_object('type',i.item->'type','key',i.spelled_key,'values',i.named)||CASE WHEN i.kind='link'
    THEN jsonb_build_object('source',e.source,'target',e.target) ELSE '{}'::jsonb END AS content
  FROM spelled i LEFT JOIN link_ends e USING(seq) WHERE NOT EXISTS(SELECT FROM early)
 ), plans AS MATERIALIZED (
  SELECT j.*,CASE WHEN NOT coalesce(j.live,false) THEN 'created'
   WHEN previous-'version'=content THEN 'unchanged' ELSE 'changed' END AS change,
   CASE WHEN NOT coalesce(j.live,false) THEN 1 WHEN previous-'version'=content THEN old_version ELSE old_version+1 END AS version
  FROM joined j
 ), plan_items AS MATERIALIZED (
  SELECT p.*,truss.runtime_graph_copy_item_text(kind,content,version) AS item_text
  FROM plans p
 ), issues AS MATERIALIZED (
  SELECT * FROM early
  UNION ALL SELECT 11,kind,seq,identity,jsonb_build_array(type_id,key_bytes),NULL FROM plan_items
   WHERE octet_length(convert_to(item_text,'UTF8'))>1048576
 ), first_issue AS (
  SELECT * FROM issues WHERE step=(SELECT min(step) FROM issues)
 ), distinct_issues AS MATERIALIZED (
  SELECT DISTINCT ON (kind,identity) * FROM first_issue ORDER BY kind,identity,seq
 ), listed AS (
  SELECT d.kind,d.seq,CASE WHEN d.step<>4 THEN d.detail ELSE d.detail||jsonb_build_object('fields',ARRAY(
   SELECT DISTINCT f COLLATE "C" FROM first_issue i CROSS JOIN LATERAL unnest(i.fields) f
   WHERE (i.kind,i.identity)=(d.kind,d.identity) ORDER BY f COLLATE "C" LIMIT 5)) END AS entry
  FROM (SELECT * FROM distinct_issues ORDER BY kind DESC,seq,detail LIMIT 100) d
 ), deletions AS (
  SELECT jsonb_build_object('kind',o.kind,'change','deleted','typeId',o.type_id,'keyBytes',encode(o.key_bytes,'hex'),
   'recordTypeId',CASE WHEN o.kind='node' THEN o.type_id ELSE r.assoc_type_id END,
   'objectId',o.object_id::text,'edgeId',o.edge_id::text,'version',(o.version+1)::text,
   'item',truss.runtime_graph_copy_item_text(o.kind,jsonb_build_object('type',o.content->'type','key',o.content->'key'),NULL)) AS detail
  FROM old_items o LEFT JOIN truss.rel_def r ON o.kind='link' AND r.rel_type_id=o.type_id
  WHERE NOT EXISTS(SELECT FROM plan_items p WHERE (p.kind,p.type_id,p.key_bytes)=(o.kind,o.type_id,o.key_bytes))
 ), differences AS (
  SELECT seq,jsonb_build_object('kind',kind,'change',change,'typeId',type_id,'recordTypeId',record_type,'keyNumber',key_num,
   'keyBytes',encode(key_bytes,'hex'),'props',stored_props,'sourceTypeId',source_type,'sourceKeyBytes',encode(source_bytes,'hex'),
   'targetTypeId',target_type,'targetKeyBytes',encode(target_bytes,'hex'),'item',item_text,'version',version::text,
   'objectId',CASE WHEN live THEN object_id::text END,'edgeId',CASE WHEN live THEN edge_id::text END) AS detail
  FROM plan_items
  UNION ALL SELECT 9223372036854775807,detail FROM deletions
 )
 SELECT CASE
  WHEN EXISTS(SELECT FROM distinct_issues) THEN
   jsonb_build_object('outcome','refused','reason',(ARRAY['invalid','duplicate','wrong_scope','empty','unlisted_scope',
    'missing_end','multiplicity','too_large'])[(SELECT min(step)-3 FROM distinct_issues)],
    'total',(SELECT count(*)::text FROM distinct_issues WHERE kind<>'empty'),
    'scopes',coalesce(jsonb_agg(entry ORDER BY seq,entry) FILTER (WHERE kind='scope'),'[]'),
    'nodes',coalesce(jsonb_agg(entry ORDER BY seq) FILTER (WHERE kind='node'),'[]'),
    'links',coalesce(jsonb_agg(entry ORDER BY seq) FILTER (WHERE kind='link'),'[]'))
  ELSE jsonb_build_object('outcome','checked','revision',head,'items',
   (SELECT coalesce(jsonb_agg(detail ORDER BY seq,detail),'[]') FROM differences)) END,
  EXISTS(SELECT FROM plan_items WHERE plan_items.collision)
 INTO answer,has_collision FROM listed;
 IF has_collision THEN RAISE EXCEPTION 'copy-store key hash collision' USING ERRCODE='55000'; END IF;
 RETURN answer;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_check(bytea,bytea,oid,text,text) FROM PUBLIC;

-- Read only the differences prepared by graph_replace; no schema objects for the work set.
CREATE FUNCTION truss.runtime_graph_replace_delta(changes jsonb) RETURNS TABLE (
 kind text, change text, type_id int, record_type int, key_num smallint, key_bytes bytea, object_id bigint,
 edge_id bigint, source_id bigint, source_type int, target_id bigint, target_type int,
 version bigint, item text, props jsonb, namespace_bytes bytea, key_transport bytea)
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT * FROM jsonb_to_recordset(changes) AS d(
  kind text,change text,type_id int,record_type int,key_num smallint,key_bytes bytea,object_id bigint,
  edge_id bigint,source_id bigint,source_type int,target_id bigint,target_type int,
  version bigint,item text,props jsonb,namespace_bytes bytea,key_transport bytea);
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_delta(jsonb) FROM PUBLIC;

-- Reconstruct a link end from the object row and the current source definition.
CREATE FUNCTION truss.runtime_graph_replace_node_ref(node_type int, props jsonb) RETURNS jsonb
LANGUAGE sql STABLE STRICT SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_build_object('type',jsonb_build_array(t.document_id,t.module,t.element),
  'key',(SELECT jsonb_agg(props->i.prop_id::text ORDER BY i.ord)
   FROM unnest(k.prop_ids) WITH ORDINALITY i(prop_id,ord)))
 FROM truss.type_def t JOIN truss.key_def k USING(type_id)
 WHERE t.type_id=node_type AND k.is_primary AND k.retired_rev IS NULL;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_node_ref(int,jsonb) FROM PUBLIC;

-- Keep the written join order: with stale statistics a reordered plan scans whole tables per item.
CREATE FUNCTION truss.runtime_graph_copy_verify_rows(changes jsonb,revision int) RETURNS void
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp SET join_collapse_limit=1 AS $$
BEGIN
 IF EXISTS(
 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes))
 SELECT FROM delta d
  LEFT JOIN truss.object o ON (o.id,o.type_id)=(d.object_id,d.record_type)
  LEFT JOIN truss.object_key_bucket b ON (b.object_id,b.type_id)=(d.object_id,d.record_type)
  LEFT JOIN truss.type_def t ON t.type_id=o.type_id
  LEFT JOIN truss.key_def k ON (k.type_id,k.key_num)=(t.type_id,d.key_num)
  LEFT JOIN truss.edge e ON e.id=d.edge_id
  LEFT JOIN truss.rel_def r ON r.rel_type_id=e.rel_type_id
  LEFT JOIN truss.object src ON (src.id,src.type_id)=(e.source_id,e.source_type)
  LEFT JOIN truss.object tgt ON (tgt.id,tgt.type_id)=(e.target_id,e.target_type)
  WHERE CASE WHEN d.change='deleted' THEN o.id IS NOT NULL OR b.object_id IS NOT NULL OR e.id IS NOT NULL
   ELSE o.props IS DISTINCT FROM d.props OR o.rev IS DISTINCT FROM revision OR o.ver IS DISTINCT FROM d.version
    OR o.retained IS NOT NULL OR o.root_id IS NOT NULL OR o.root_type IS NOT NULL
    OR b.key_num IS DISTINCT FROM d.key_num OR b.namespace_bytes IS DISTINCT FROM d.namespace_bytes
    OR b.key_bytes IS DISTINCT FROM d.key_transport
    OR b.original_context_bytes IS DISTINCT FROM convert_to('{"profile":"truss-graph-copy-key/0.1"}','UTF8')
    OR (d.kind='link' AND (
     (e.rel_type_id,r.assoc_type_id,e.source_id,e.source_type,e.target_id,e.target_type)
      IS DISTINCT FROM (d.type_id,d.record_type,d.source_id,d.source_type,d.target_id,d.target_type)
     OR e.order_key IS DISTINCT FROM d.item::jsonb#>>'{link,key,0,text}'
     OR e.ver IS DISTINCT FROM 1 OR e.rev IS DISTINCT FROM revision OR e.props IS DISTINCT FROM '{}'::jsonb
     OR e.retained IS NOT NULL))
    OR jsonb_build_object(d.kind,jsonb_build_object(
     'type',CASE WHEN d.kind='link' THEN jsonb_build_array(r.document_id,r.module,r.rel_id)
            ELSE jsonb_build_array(t.document_id,t.module,t.element) END,
     'key',(SELECT jsonb_agg(o.props->i.prop_id::text ORDER BY i.ord)
      FROM unnest(k.prop_ids) WITH ORDINALITY i(prop_id,ord)),
     'values',coalesce((SELECT jsonb_object_agg(p.name,o.props->p.prop_id::text)
      FROM truss.prop_def p WHERE p.type_id=t.type_id AND p.retired_rev IS NULL
       AND NOT p.prop_id=ANY(k.prop_ids) AND o.props ? p.prop_id::text),'{}'),
     'version',o.ver::text) || CASE WHEN d.kind='link' THEN jsonb_build_object(
      'source',truss.runtime_graph_replace_node_ref(src.type_id,src.props),
      'target',truss.runtime_graph_replace_node_ref(tgt.type_id,tgt.props)) ELSE '{}'::jsonb END)::text
     IS DISTINCT FROM d.item END
 ) THEN RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_verify_rows(jsonb,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_replace_verify(
 changes jsonb, revision int, writer_xid xid8) RETURNS void
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp SET enable_nestloop=off AS $$
BEGIN
 IF (WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes))
 SELECT EXISTS(
  SELECT FROM delta d
  FULL JOIN (SELECT * FROM truss.graph_copy_item WHERE xid=writer_xid) c
   ON (c.kind,c.type_id,c.key_bytes)=(d.kind,d.type_id,d.key_bytes)
  WHERE c.live IS DISTINCT FROM (d.change<>'deleted')
   OR c.version IS DISTINCT FROM d.version OR c.item IS DISTINCT FROM d.item
   OR c.object_id IS DISTINCT FROM CASE WHEN d.change<>'deleted' THEN d.object_id END
   OR c.edge_id IS DISTINCT FROM CASE WHEN d.change<>'deleted' THEN d.edge_id END
 ) OR EXISTS(
  SELECT FROM (SELECT count(*) AS objects,count(*) FILTER (WHERE kind='link') AS links
               FROM truss.graph_copy_item WHERE live) live
  WHERE objects<>(SELECT count(*) FROM truss.object)
   OR objects<>(SELECT count(*) FROM truss.object_key_bucket)
   OR links<>(SELECT count(*) FROM truss.edge)
 )) THEN
  RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000';
 END IF;
 PERFORM truss.runtime_graph_copy_verify_rows(changes,revision);
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_verify(jsonb,int,xid8) FROM PUBLIC;

-- Replace feeds whole sets to these phases. Batch feeds one checked item
-- at a time so old values and retained spellings never accumulate.
CREATE FUNCTION truss.runtime_graph_copy_put_records(changes jsonb,revision int) RETURNS bigint[]
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE objects bigint; keys bigint; updates bigint; wrong_guard boolean;
BEGIN
 INSERT INTO truss.object(id,type_id,props,rev,ver)
  SELECT d.object_id,d.record_type,d.props,revision,d.version FROM truss.runtime_graph_replace_delta(changes) d
  WHERE d.change='created';
 GET DIAGNOSTICS objects=ROW_COUNT;

 WITH expected AS MATERIALIZED (
  SELECT DISTINCT sha256(d.namespace_bytes) AS namespace_sha256,sha256(d.key_transport) AS key_sha256
  FROM truss.runtime_graph_replace_delta(changes) d WHERE d.change='created'
 ), inserted AS (
  INSERT INTO truss.key_bucket_guard(namespace_sha256,key_sha256)
  SELECT namespace_sha256,key_sha256 FROM expected ON CONFLICT DO NOTHING
  RETURNING namespace_sha256,key_sha256,generation
 )
 SELECT EXISTS(
  SELECT FROM inserted i LEFT JOIN expected e USING(namespace_sha256,key_sha256)
  WHERE e.namespace_sha256 IS NULL OR i.generation<>0
 ) INTO wrong_guard;
 IF wrong_guard THEN RAISE EXCEPTION 'copy-store writes differ from checked plan' USING ERRCODE='55000'; END IF;

 INSERT INTO truss.object_key_bucket(type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes)
  SELECT d.record_type,d.key_num,d.object_id,d.namespace_bytes,d.key_transport,
   convert_to('{"profile":"truss-graph-copy-key/0.1"}','UTF8') FROM truss.runtime_graph_replace_delta(changes) d
  WHERE d.change='created';
 GET DIAGNOSTICS keys=ROW_COUNT;

 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes) WHERE change='changed')
 UPDATE truss.object o SET props=d.props,rev=revision,ver=d.version,updated_at=clock_timestamp()
  FROM delta d
  WHERE (o.id,o.type_id)=(d.object_id,d.record_type);
 GET DIAGNOSTICS updates=ROW_COUNT;
 RETURN ARRAY[objects,keys,updates];
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_put_records(jsonb,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_put_edges(changes jsonb,revision int) RETURNS bigint[]
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE inserts bigint; updates bigint;
BEGIN
 INSERT INTO truss.edge(id,rel_type_id,source_id,source_type,target_id,target_type,order_key,rev)
  SELECT d.edge_id,d.type_id,d.source_id,d.source_type,d.target_id,d.target_type,
   d.item::jsonb#>>'{link,key,0,text}',revision FROM truss.runtime_graph_replace_delta(changes) d
  WHERE d.kind='link' AND d.change='created';
 GET DIAGNOSTICS inserts=ROW_COUNT;

 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes) WHERE change='changed' AND kind='link')
 UPDATE truss.edge e SET source_id=d.source_id,source_type=d.source_type,
  target_id=d.target_id,target_type=d.target_type,rev=revision,updated_at=clock_timestamp()
  FROM delta d WHERE e.id=d.edge_id;
 GET DIAGNOSTICS updates=ROW_COUNT;
 RETURN ARRAY[inserts,updates];
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_put_edges(jsonb,int) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_delete_edges(changes jsonb) RETURNS bigint
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE deleted bigint;
BEGIN
 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes) WHERE change='deleted' AND kind='link')
 DELETE FROM truss.edge e USING delta d
  WHERE e.id=d.edge_id;
 GET DIAGNOSTICS deleted=ROW_COUNT;
 RETURN deleted;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_delete_edges(jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_delete_records(changes jsonb,item_kind text) RETURNS bigint[]
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE keys bigint; objects bigint;
BEGIN
 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes) WHERE change='deleted' AND kind=item_kind)
 DELETE FROM truss.object_key_bucket b USING delta d
  WHERE (b.object_id,b.type_id)=(d.object_id,d.record_type);
 GET DIAGNOSTICS keys=ROW_COUNT;
 WITH delta AS MATERIALIZED (SELECT * FROM truss.runtime_graph_replace_delta(changes) WHERE change='deleted' AND kind=item_kind)
 DELETE FROM truss.object o USING delta d
  WHERE (o.id,o.type_id)=(d.object_id,d.record_type);
 GET DIAGNOSTICS objects=ROW_COUNT;
 RETURN ARRAY[keys,objects];
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_delete_records(jsonb,text) FROM PUBLIC;

CREATE FUNCTION truss.runtime_graph_copy_write_items(changes jsonb,writer_xid xid8) RETURNS bigint
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE written bigint;
BEGIN
 INSERT INTO truss.graph_copy_item(kind,type_id,key_bytes,live,object_id,edge_id,version,xid,item)
  SELECT d.kind,d.type_id,d.key_bytes,d.change<>'deleted',
   CASE WHEN d.change<>'deleted' THEN d.object_id END,CASE WHEN d.change<>'deleted' THEN d.edge_id END,
   d.version,writer_xid,d.item FROM truss.runtime_graph_replace_delta(changes) d
  ON CONFLICT(kind,type_id,key_sha256) DO UPDATE SET
   live=excluded.live,object_id=excluded.object_id,edge_id=excluded.edge_id,version=excluded.version,
   xid=excluded.xid,item=excluded.item;
 GET DIAGNOSTICS written=ROW_COUNT;
 RETURN written;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_copy_write_items(jsonb,xid8) FROM PUBLIC;

-- Keep joins set-based even when ANALYZE saw an empty or much smaller store.
CREATE FUNCTION truss.runtime_graph_replace_write(items jsonb, revision int, writer_xid xid8)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp SET enable_nestloop=off AS $$
DECLARE changes jsonb;
BEGIN
 -- Allocate both ids before writing. Ends route to newly allocated nodes or to the current live rows.
 WITH delta AS MATERIALIZED (
  SELECT i.*,decode(i."keyBytes",'hex') AS bytes,
   CASE WHEN i.change='created' THEN nextval('truss.id_seq') ELSE i."objectId" END AS object_id,
   CASE WHEN i.change='created' AND i.kind='link' THEN nextval('truss.id_seq') ELSE i."edgeId" END AS edge_id
  FROM jsonb_to_recordset(items) AS i(kind text,change text,"typeId" int,"recordTypeId" int,
   "keyNumber" smallint,"keyBytes" text,"objectId" bigint,"edgeId" bigint,"sourceTypeId" int,"sourceKeyBytes" text,
   "targetTypeId" int,"targetKeyBytes" text,version bigint,item text,props jsonb)
  WHERE change<>'unchanged'
 ), new_nodes AS MATERIALIZED (
  -- Type ids and hex keys cannot contain the separator.
  SELECT jsonb_object_agg("typeId"::text||':'||"keyBytes",object_id) AS ids
  FROM delta WHERE kind='node' AND change='created'
 ), resolved AS MATERIALIZED (
  -- Keep the id map out of the rows that reach the joins.
  SELECT d.*,(nn.ids->>(d."sourceTypeId"::text||':'||d."sourceKeyBytes"))::bigint AS new_source,
   (nn.ids->>(d."targetTypeId"::text||':'||d."targetKeyBytes"))::bigint AS new_target
  FROM delta d CROSS JOIN new_nodes nn
 ), namespaces AS MATERIALIZED (
  SELECT k.*,truss.runtime_graph_copy_key_namespace(k."recordTypeId",k."keyNumber") AS bytes
  FROM (SELECT DISTINCT "recordTypeId","keyNumber" FROM delta WHERE change<>'deleted') k
 )
 SELECT jsonb_agg(jsonb_build_object(
  'kind',d.kind,'change',d.change,'type_id',d."typeId",'record_type',d."recordTypeId",
  'key_num',d."keyNumber",'key_bytes',d.bytes,'object_id',d.object_id,'edge_id',d.edge_id,
  'source_id',coalesce(d.new_source,s.object_id),'source_type',d."sourceTypeId",
  'target_id',coalesce(d.new_target,t.object_id),'target_type',d."targetTypeId",
  'version',d.version,'item',d.item,'props',d.props,'namespace_bytes',n.bytes,
  'key_transport',convert_to('umf-key-tuple-v1:hex:'||d."keyBytes",'UTF8'))) INTO changes
 FROM resolved d LEFT JOIN namespaces n USING("recordTypeId","keyNumber")
 LEFT JOIN truss.graph_copy_item s ON d.new_source IS NULL AND s.kind='node' AND s.live
  AND (s.type_id,s.key_sha256,s.key_bytes)=(d."sourceTypeId",sha256(decode(d."sourceKeyBytes",'hex')),decode(d."sourceKeyBytes",'hex'))
 LEFT JOIN truss.graph_copy_item t ON d.new_target IS NULL AND t.kind='node' AND t.live
  AND (t.type_id,t.key_sha256,t.key_bytes)=(d."targetTypeId",sha256(decode(d."targetKeyBytes",'hex')),decode(d."targetKeyBytes",'hex'));

 PERFORM truss.runtime_graph_copy_put_records(changes,revision);
 PERFORM truss.runtime_graph_copy_put_edges(changes,revision);
 PERFORM truss.runtime_graph_copy_delete_edges(changes);
 PERFORM truss.runtime_graph_copy_delete_records(changes,'link');
 PERFORM truss.runtime_graph_copy_delete_records(changes,'node');
 PERFORM truss.runtime_graph_copy_write_items(changes,writer_xid);
 RETURN changes;
EXCEPTION WHEN integrity_constraint_violation THEN
  -- A checked plan must fit immediate storage constraints, including when called in a savepoint.
  RAISE EXCEPTION 'copy-store writes violate storage constraints' USING ERRCODE='55000',DETAIL=SQLERRM;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_replace_write(jsonb,int,xid8) FROM PUBLIC;

CREATE FUNCTION truss.graph_replace(original_set bytea,original_options bytea,expected_release text,expected_digest text)
RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE plan jsonb; revision int; writer_xid xid8; totals record; changes jsonb;
BEGIN
 plan:=truss.runtime_graph_replace_check(original_set,original_options,truss.runtime_person(false),expected_release,expected_digest);
 IF plan->>'outcome'='refused' THEN RETURN convert_to(plan::text,'UTF8'); END IF;
 revision:=(plan->>'revision')::int;
 SELECT count(*) FILTER (WHERE change='created') AS created, count(*) FILTER (WHERE change='changed') AS changed,
  count(*) FILTER (WHERE change='deleted') AS deleted, count(*) FILTER (WHERE change='unchanged') AS unchanged
 INTO totals FROM jsonb_to_recordset(plan->'items') AS i(change text);

 writer_xid:=truss.runtime_graph_copy_begin();

 IF totals.created+totals.changed+totals.deleted>0 THEN
  changes:=truss.runtime_graph_replace_write(plan->'items',revision,writer_xid);
 END IF;

 PERFORM truss.runtime_graph_replace_verify(changes,revision,writer_xid);
 PERFORM truss.runtime_graph_copy_end();
 RETURN convert_to(jsonb_build_object('outcome','replaced','created',totals.created::text,
  'changed',totals.changed::text,'deleted',totals.deleted::text,'unchanged',totals.unchanged::text)::text,'UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_replace(bytea,bytea,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_replace(original_set bytea,original_options bytea,expected_release text,expected_digest text)
RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_replace(bytea,bytea,text,text)'::regprocedure,'write');
 RETURN truss.graph_replace(original_set,original_options,expected_release,expected_digest);
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_replace(bytea,bytea,text,text) FROM PUBLIC;
