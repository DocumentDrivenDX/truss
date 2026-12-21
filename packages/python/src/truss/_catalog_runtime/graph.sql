-- SPDX-License-Identifier: MIT OR Apache-2.0
-- Graph interface (CONTRACT-016): key-addressed group requests resolve keys
-- before execution, so a retry may translate to different group input. The
-- original frozen request is returned to its own writer, who replays it through
-- recover_group_request; nothing here executes or changes a request.
CREATE FUNCTION truss.graph_original_request(selected_request text,expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE person oid;installation truss.catalog_runtime_installation%ROWTYPE;ns bytea;rk bytea;
 receipt truss.request_receipt%ROWTYPE;attempt truss.runtime_object_attempt%ROWTYPE;selected uuid;
BEGIN
 person:=truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest THEN
  RAISE EXCEPTION 'selected installed group runtime required' USING ERRCODE='0A000';END IF;
 IF selected_request IS NULL OR octet_length(selected_request) NOT BETWEEN 1 AND 1024 THEN
  RAISE EXCEPTION 'bounded request identity required' USING ERRCODE='22023';END IF;
 ns:=convert_to('truss-person:'||installation.installation_id||':'||person::text,'UTF8');rk:=convert_to(selected_request,'UTF8');
 SELECT * INTO receipt FROM truss.request_receipt WHERE namespace_sha256=sha256(ns) AND request_sha256=sha256(rk)
  AND namespace_identity_utf8=ns AND request_id_utf8=rk;
 IF NOT FOUND THEN RETURN NULL;END IF;
 selected:=truss.runtime_authorize_retained_request(receipt.storage_row_id);
 IF receipt.payload_state<>'complete' THEN RETURN convert_to('{"outcome":"expired"}','UTF8');END IF;
 SELECT * INTO STRICT attempt FROM truss.runtime_object_attempt WHERE id=selected;
 IF NOT attempt.complete OR attempt.actor_oid IS DISTINCT FROM person OR attempt.receipt_id IS DISTINCT FROM receipt.storage_row_id THEN
  RAISE EXCEPTION 'retained original request correspondence required' USING ERRCODE='55000';END IF;
 RETURN convert_to(jsonb_build_object('outcome','found',
  'inputBase64',replace(encode(attempt.input_bytes,'base64'),chr(10),''),
  'requestBase64',replace(encode(attempt.request_bytes,'base64'),chr(10),''),
  'documentsBase64',replace(encode(attempt.documents_bytes,'base64'),chr(10),''))::text,'UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_original_request(text,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_original_request(selected_request text, expected_release text, expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_original_request(text,text,text)'::regprocedure,'write');
 RETURN truss.graph_original_request("selected_request","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_original_request(selected_request text, expected_release text, expected_digest text) FROM PUBLIC;

-- Committed transactions after an opaque position, oldest first, without consumer
-- registration (CONTRACT-016 feed.read_after). A position names the next writer
-- xid at or below the snapshot xmin, so every xid below it had finished when it
-- was issued: a transaction that commits late is never skipped (CONTRACT-006).
-- Only journal facts of entities declared by the selected documents are
-- returned, and the caller must read every module those documents declare. A
-- selected document that declares no modules authorizes nobody: its empty
-- modules array cannot skip admission and refuses with the same P1403.
CREATE FUNCTION truss.graph_read_after(after_position text,maximum_transactions int,selected_documents jsonb,maximum_bytes int,
 expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;lower_xid numeric:=0;frontier numeric;next_xid numeric;writer xid8;
 documents text[];selected record;transactions jsonb;page_items jsonb[]:='{}';item jsonb;item_bytes int;item_sep int;
 accepted int:=0;accepted_body int:=0;wrapper int;pos text;facts jsonb;found_count int:=0;result bytea;captured_revision int;
 selected_document text;source_document jsonb;feed_module jsonb;document_authorized boolean;
 required_modules jsonb[]:='{}';required_pair jsonb;person oid;
BEGIN
 PERFORM truss.runtime_require_history();
 -- Resolve the actor once: every readership check below runs against live
 -- membership for that same private actor.
 person:=truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest THEN
  RAISE EXCEPTION 'selected installed runtime required' USING ERRCODE='0A000';END IF;
 IF maximum_transactions IS NULL OR maximum_transactions NOT BETWEEN 1 AND 1000 OR maximum_bytes IS NULL OR maximum_bytes NOT BETWEEN 1 AND 16777216
 OR jsonb_typeof(selected_documents) IS DISTINCT FROM 'array' OR jsonb_array_length(selected_documents) NOT BETWEEN 1 AND 64
 OR EXISTS(SELECT 1 FROM jsonb_array_elements(selected_documents) d WHERE jsonb_typeof(d.value) IS DISTINCT FROM 'string'
  OR octet_length(d.value#>>'{}') NOT BETWEEN 1 AND 4096) THEN
  RAISE EXCEPTION 'bounded feed request required' USING ERRCODE='22023';END IF;
 SELECT array_agg(DISTINCT d.value#>>'{}') INTO documents FROM jsonb_array_elements(selected_documents) d;
 IF after_position IS NOT NULL THEN
  IF after_position !~ '^truss-graph-feed/0\.1:(0|[1-9][0-9]{0,19})$' THEN RAISE EXCEPTION 'issued feed position required' USING ERRCODE='22023';END IF;
  lower_xid:=split_part(after_position,':',2)::numeric;
 END IF;
 captured_revision:=(SELECT rev FROM truss.schema_head WHERE id=1);
 frontier:=pg_snapshot_xmin(pg_current_snapshot())::text::numeric;
 IF lower_xid>frontier THEN RAISE EXCEPTION 'issued feed position required' USING ERRCODE='22023';END IF;
 -- Authorize every module each selected document declares from its original
 -- source before the gate, so a selection matching no definition row cannot
 -- reach the loading check and an EXECUTE-only login learns nothing.
 FOR selected_document IN SELECT value#>>'{}' FROM jsonb_array_elements(selected_documents) LOOP
  SELECT d.document INTO source_document FROM truss.schema_doc d
   WHERE d.doc_id=selected_document AND d.rev<=captured_revision ORDER BY d.rev DESC LIMIT 1;
  IF NOT FOUND THEN RAISE EXCEPTION 'authorized feed document required' USING ERRCODE='P1403';END IF;
  document_authorized:=false;
  FOR feed_module IN SELECT value FROM jsonb_array_elements(source_document::jsonb->'modules') LOOP
   IF NOT truss.runtime_can_read_qualified(selected_document,feed_module->>'id',person) THEN
    RAISE EXCEPTION 'current feed module reader required' USING ERRCODE='P1403';END IF;
   -- Remember each admitted module so publication re-checks it against live membership.
   required_modules:=array_append(required_modules,jsonb_build_array(selected_document,feed_module->>'id'));
   document_authorized:=true;
  END LOOP;
  -- An empty modules array authorizes nobody, so it refuses here with the same
  -- P1403 instead of falling through to the gate without any authorization.
  IF NOT document_authorized THEN RAISE EXCEPTION 'current feed module reader required' USING ERRCODE='P1403';END IF;
 END LOOP;
 -- F3v reader gate: the feed read refuses a durable loading generation after
 -- document admission and before the first journal row is scanned.
 PERFORM truss.runtime_bulk_reader_admit();
 -- A crash can reuse xids below the snapshot xmin that are above every commit, so resume after the last one.
 next_xid:=greatest(lower_xid,coalesce((SELECT j.xid::text::numeric+1 FROM truss.journal j
 WHERE j.xid<frontier::text::xid8 ORDER BY j.xid DESC LIMIT 1),lower_xid));
 FOR writer IN SELECT DISTINCT j.xid FROM truss.journal j
  WHERE j.xid>=lower_xid::text::xid8 AND j.xid<frontier::text::xid8
   AND (j.entity_kind='o' AND EXISTS(SELECT 1 FROM truss.type_def t WHERE t.type_id=j.entity_type AND t.document_id=ANY(documents))
    OR j.entity_kind='e' AND EXISTS(SELECT 1 FROM truss.rel_def r WHERE r.rel_type_id=j.entity_type AND r.document_id=ANY(documents)))
  ORDER BY j.xid LIMIT maximum_transactions+1 LOOP
  found_count:=found_count+1;
  IF found_count>maximum_transactions THEN next_xid:=writer::text::numeric;EXIT;END IF;
  SELECT jsonb_agg(jsonb_build_object('seq',j.seq::text,'at',to_char(j.at,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'kind',j.entity_kind::text,'typeId',j.entity_type::text,'id',j.entity_id::text,'version',j.ver::text,
    'eventBase64',j.new_value->>'bytesBase64') ORDER BY j.seq) INTO facts
   FROM truss.journal j WHERE j.xid=writer
    AND (j.entity_kind='o' AND EXISTS(SELECT 1 FROM truss.type_def t WHERE t.type_id=j.entity_type AND t.document_id=ANY(documents))
     OR j.entity_kind='e' AND EXISTS(SELECT 1 FROM truss.rel_def r WHERE r.rel_type_id=j.entity_type AND r.document_id=ANY(documents)));
  -- Keep items in an expanded array: array_append is amortized constant time, while || copies the prefix.
  -- The byte check is the empty page for this writer's position, plus each item's text, plus ', ' between
  -- items. That is the previous full-prefix encoding. The page is serialized once after the loop.
  pos:='truss-graph-feed/0.1:'||(writer::text::numeric+1)::text;
  item:=jsonb_build_object('writerXid',writer::text,'position',pos,'facts',facts);
  item_bytes:=octet_length(convert_to(item::text,'UTF8'));
  wrapper:=octet_length(convert_to(jsonb_build_object('transactions','[]'::jsonb,'next',pos)::text,'UTF8'));
  item_sep:=CASE WHEN accepted>0 THEN 2 ELSE 0 END;
  IF wrapper+accepted_body+item_bytes+item_sep>maximum_bytes THEN
   IF found_count=1 THEN RAISE EXCEPTION 'whole feed transaction exceeds byte limit' USING ERRCODE='54000';END IF;
   next_xid:=writer::text::numeric;EXIT;
  END IF;
  accepted_body:=accepted_body+item_bytes+item_sep;
  accepted:=accepted+1;
  page_items:=array_append(page_items,item);
 END LOOP;
 transactions:=to_jsonb(page_items);
 result:=convert_to(jsonb_build_object('transactions',transactions,'next','truss-graph-feed/0.1:'||next_xid::text)::text,'UTF8');
 IF octet_length(result)>maximum_bytes THEN RAISE EXCEPTION 'whole feed page exceeds byte limit' USING ERRCODE='54000';END IF;
 PERFORM truss.runtime_require_catalog_revision(captured_revision);
 -- Do not publish rows authorized only by earlier role membership: a revocation committed while this read ran refuses the page.
 FOR required_pair IN SELECT pair FROM unnest(required_modules) AS admitted(pair) LOOP
  IF NOT truss.runtime_can_read_qualified(required_pair->>0,required_pair->>1,person) THEN
   RAISE EXCEPTION 'current feed module reader required' USING ERRCODE='P1403';END IF;
 END LOOP;
 RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_read_after(text,int,jsonb,int,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_read_after(after_position text, maximum_transactions integer, selected_documents jsonb, maximum_bytes integer, expected_release text, expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_read_after(text,integer,jsonb,integer,text,text)'::regprocedure,'read');
 RETURN truss.graph_read_after("after_position","maximum_transactions","selected_documents","maximum_bytes","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_read_after(after_position text, maximum_transactions integer, selected_documents jsonb, maximum_bytes integer, expected_release text, expected_digest text) FROM PUBLIC;

-- Association edges (CONTRACT-016, ADR-011): an edge of a relationship with an
-- association record is paired with exactly one live object of that record. The
-- record's primary key is one required string field; the edge's order_key holds
-- that key text, so edges list in byte order of their key. Checked at group finish.
CREATE INDEX edge_association_key ON truss.edge USING btree (rel_type_id, order_key) WHERE order_key IS NOT NULL;

CREATE FUNCTION truss.runtime_association_object(selected_type int,key_text text) RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE selected_key smallint;tuple bytea;found_ids bigint[];
BEGIN
 SELECT key_num INTO STRICT selected_key FROM truss.key_def WHERE type_id=selected_type AND is_primary AND retired_rev IS NULL;
 tuple:=convert_to('umf-key-tuple-v1:hex:'||encode(truss.derive_catalog_key_tuple(selected_type,selected_key,
  jsonb_build_array(jsonb_build_object('kind','string','text',key_text))),'hex'),'UTF8');
 SELECT array_agg(b.object_id) INTO found_ids FROM truss.object_key_bucket b JOIN truss.object o ON o.id=b.object_id AND o.type_id=b.type_id
  WHERE b.type_id=selected_type AND b.key_num=selected_key AND b.key_sha256=sha256(tuple) AND b.key_bytes=tuple;
 IF cardinality(found_ids)=1 THEN RETURN found_ids[1];END IF;
 RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_association_object(int,text) FROM PUBLIC;

CREATE FUNCTION truss.runtime_association_key(selected_type int,props jsonb) RETURNS text
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE property int;cell jsonb;
BEGIN
 SELECT prop_ids[1] INTO STRICT property FROM truss.key_def WHERE type_id=selected_type AND is_primary AND retired_rev IS NULL;
 cell:=props->property::text;
 IF jsonb_typeof(cell)='string' THEN RETURN cell#>>'{}';END IF;
 RETURN cell->>'text';
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_association_key(int,jsonb) FROM PUBLIC;

CREATE FUNCTION truss.runtime_association_validate(selected_attempt uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE selected record;edge_count bigint;object_count bigint;
BEGIN
 -- Every live touched edge of an association relationship must carry a non-null order_key.
 IF EXISTS(SELECT 1 FROM truss.runtime_edge_transition t JOIN truss.rel_def r USING(rel_type_id)
  JOIN truss.edge e ON e.id=t.edge_id
  WHERE t.attempt_id=selected_attempt AND r.assoc_type_id IS NOT NULL AND e.order_key IS NULL) THEN
  RAISE EXCEPTION 'association edge requires non-null key' USING ERRCODE='22023';END IF;
 -- Every touched (relationship, key) across before and after images of edge and
 -- association-object transitions must end with 0 edges + 0 objects or 1 edge + 1 object.
 FOR selected IN
  SELECT DISTINCT rel_type_id,assoc_type_id,key_text FROM (
   SELECT r.rel_type_id,r.assoc_type_id,t.before_edge->>'order_key' key_text
    FROM truss.runtime_edge_transition t JOIN truss.rel_def r USING(rel_type_id)
    WHERE t.attempt_id=selected_attempt AND r.assoc_type_id IS NOT NULL AND t.before_edge IS NOT NULL
   UNION ALL
   SELECT r.rel_type_id,r.assoc_type_id,t.after_edge->>'order_key' key_text
    FROM truss.runtime_edge_transition t JOIN truss.rel_def r USING(rel_type_id)
    WHERE t.attempt_id=selected_attempt AND r.assoc_type_id IS NOT NULL AND t.after_edge IS NOT NULL
   UNION ALL
   SELECT r.rel_type_id,r.assoc_type_id,truss.runtime_association_key(t.type_id,t.before_object->'props') key_text
    FROM truss.runtime_object_transition t JOIN truss.rel_def r ON r.assoc_type_id=t.type_id
    WHERE t.attempt_id=selected_attempt AND t.before_object IS NOT NULL
   UNION ALL
   SELECT r.rel_type_id,r.assoc_type_id,truss.runtime_association_key(t.type_id,t.after_object->'props') key_text
    FROM truss.runtime_object_transition t JOIN truss.rel_def r ON r.assoc_type_id=t.type_id
    WHERE t.attempt_id=selected_attempt AND t.after_object IS NOT NULL
  ) touched WHERE key_text IS NOT NULL LOOP
  SELECT count(*) INTO edge_count FROM truss.edge e WHERE e.rel_type_id=selected.rel_type_id AND e.order_key=selected.key_text;
  object_count:=CASE WHEN truss.runtime_association_object(selected.assoc_type_id,selected.key_text) IS NULL THEN 0 ELSE 1 END;
  IF edge_count NOT IN (0,1) OR edge_count<>object_count THEN
   RAISE EXCEPTION 'association edge requires exactly one association object with its key' USING ERRCODE='22023';END IF;
 END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_association_validate(uuid) FROM PUBLIC;

-- Return true only when the current caller may read the relationship, its
-- association record, both endpoint records and their primary-key fields.
CREATE FUNCTION truss.runtime_can_read_graph_edge_qualified(selected truss.edge,qualified_actor oid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE relation truss.rel_def%ROWTYPE;owner record;
BEGIN
 SELECT * INTO relation FROM truss.rel_def WHERE rel_type_id=selected.rel_type_id AND retired_rev IS NULL;
 IF NOT FOUND OR relation.assoc_type_id IS NULL THEN RETURN false;END IF;
 FOR owner IN
  SELECT relation.document_id AS document_id,relation.module AS module
  UNION SELECT t.document_id,t.module FROM truss.type_def t WHERE t.type_id IN (relation.assoc_type_id,selected.source_type,selected.target_type)
  UNION SELECT t.document_id,p.declaration_module FROM truss.key_def k JOIN truss.type_def t ON t.type_id=k.type_id
   JOIN truss.prop_def p ON p.prop_id=ANY(k.prop_ids)
   WHERE k.type_id IN (relation.assoc_type_id,selected.source_type,selected.target_type) AND k.is_primary AND k.retired_rev IS NULL LOOP
  IF NOT truss.runtime_can_read_qualified(owner.document_id,owner.module,qualified_actor) THEN RETURN false;END IF;
 END LOOP;
 RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_can_read_graph_edge_qualified(truss.edge,oid) FROM PUBLIC;

CREATE FUNCTION truss.runtime_can_read_graph_edge(selected truss.edge) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 RETURN truss.runtime_can_read_graph_edge_qualified(selected,truss.runtime_person(false));
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_can_read_graph_edge(truss.edge) FROM PUBLIC;

-- Return true only when the caller may still read every association-record value
-- carried in an edge row. Key values are covered by the edge check above.
CREATE FUNCTION truss.runtime_can_read_graph_values(answer jsonb,qualified_actor oid) RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 RETURN NOT EXISTS(SELECT 1 FROM jsonb_object_keys(answer->'object'->'props') value_key
  JOIN truss.prop_def p ON p.prop_id=value_key::int JOIN truss.type_def t ON t.type_id=p.type_id
  WHERE NOT truss.runtime_can_read_qualified(t.document_id,p.declaration_module,qualified_actor)
   OR p.cardinality IN ('array','map') AND NOT truss.runtime_item_chain_readable_qualified(p.item,qualified_actor));
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_can_read_graph_values(jsonb,oid) FROM PUBLIC;

-- Project only primary-key properties of an endpoint object, after checking
-- read authority on each key property's declaration module.
CREATE FUNCTION truss.runtime_graph_key_props(selected_object truss.object) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE selected_key truss.key_def%ROWTYPE;props jsonb:='{}';pid int;prop truss.prop_def%ROWTYPE;owner_doc text;
BEGIN
 SELECT document_id INTO STRICT owner_doc FROM truss.type_def WHERE type_id=selected_object.type_id;
 SELECT * INTO selected_key FROM truss.key_def WHERE type_id=selected_object.type_id AND is_primary AND retired_rev IS NULL;
 IF NOT FOUND THEN RETURN '{}'::jsonb;END IF;
 FOREACH pid IN ARRAY selected_key.prop_ids LOOP
  SELECT * INTO STRICT prop FROM truss.prop_def WHERE prop_id=pid;
  IF NOT truss.runtime_can_read(owner_doc,prop.declaration_module) THEN
   RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
  IF selected_object.props ? pid::text THEN
   props:=props||jsonb_build_object(pid::text,selected_object.props->pid::text);
  END IF;
 END LOOP;
 RETURN props;
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_key_props(truss.object) FROM PUBLIC;

-- One association edge as returned by the graph reads: the edge row, its paired
-- object's readable values and both endpoints' primary-key values, by catalog ids.
CREATE FUNCTION truss.runtime_graph_edge_row(selected truss.edge) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE relation truss.rel_def%ROWTYPE;item truss.object%ROWTYPE;source_row truss.object%ROWTYPE;target_row truss.object%ROWTYPE;
 item_props jsonb;object_id bigint;
BEGIN
 IF NOT truss.runtime_can_read_graph_edge(selected) THEN RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 SELECT * INTO STRICT relation FROM truss.rel_def WHERE rel_type_id=selected.rel_type_id;
 object_id:=truss.runtime_association_object(relation.assoc_type_id,selected.order_key);
 SELECT * INTO STRICT item FROM truss.object WHERE id=object_id AND type_id=relation.assoc_type_id;
 SELECT * INTO STRICT source_row FROM truss.object WHERE id=selected.source_id AND type_id=selected.source_type;
 SELECT * INTO STRICT target_row FROM truss.object WHERE id=selected.target_id AND type_id=selected.target_type;
 SELECT coalesce(jsonb_object_agg(p.prop_id::text,item.props->p.prop_id::text),'{}'::jsonb) INTO item_props
  FROM truss.prop_def p JOIN truss.type_def t ON t.type_id=p.type_id
  WHERE p.type_id=item.type_id AND p.retired_rev IS NULL AND item.props ? p.prop_id::text
   AND truss.runtime_can_read(t.document_id,p.declaration_module)
   AND (p.cardinality NOT IN ('array','map') OR truss.runtime_item_chain_readable(p.item));
 RETURN jsonb_build_object('relTypeId',relation.rel_type_id::text,'relationshipId',relation.rel_id,'documentId',relation.document_id,'moduleId',relation.module,
  'edgeId',selected.id::text,'edgeVersion',selected.ver::text,'key',selected.order_key,
  'object',jsonb_build_object('id',item.id::text,'typeId',item.type_id::text,'version',item.ver::text,'props',item_props),
  'source',jsonb_build_object('id',source_row.id::text,'typeId',source_row.type_id::text,'props',truss.runtime_graph_key_props(source_row)),
  'target',jsonb_build_object('id',target_row.id::text,'typeId',target_row.type_id::text,'props',truss.runtime_graph_key_props(target_row)));
END;
$$;
REVOKE ALL ON FUNCTION truss.runtime_graph_edge_row(truss.edge) FROM PUBLIC;

CREATE FUNCTION truss.graph_edge_by_key(selected_document text,selected_module text,selected_relationship text,key_text text,expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;relation truss.rel_def%ROWTYPE;selected truss.edge%ROWTYPE;
 captured_revision int;row jsonb;person oid;association_document text;association_module text;
BEGIN
 person:=truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest THEN
  RAISE EXCEPTION 'selected installed runtime required' USING ERRCODE='0A000';END IF;
 captured_revision:=(SELECT rev FROM truss.schema_head WHERE id=1);
 IF key_text IS NULL OR octet_length(key_text) NOT BETWEEN 1 AND 4096 THEN RAISE EXCEPTION 'bounded edge key required' USING ERRCODE='22023';END IF;
 SELECT * INTO relation FROM truss.rel_def WHERE document_id=selected_document AND module=selected_module AND rel_id=selected_relationship AND retired_rev IS NULL;
 IF NOT FOUND OR relation.assoc_type_id IS NULL THEN RAISE EXCEPTION 'association relationship required' USING ERRCODE='22023';END IF;
 IF NOT truss.runtime_can_read_qualified(relation.document_id,relation.module,person) THEN RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 SELECT document_id,module INTO association_document,association_module FROM truss.type_def WHERE type_id=relation.assoc_type_id;
 -- F3 reader gate: admission precedes the first write-surface table read; the
 -- named busy refusal keeps the host observation mapping across entrypoints.
 PERFORM truss.runtime_bulk_reader_admit();
 SELECT * INTO selected FROM truss.edge WHERE rel_type_id=relation.rel_type_id AND order_key=key_text;
 -- Do not publish an answer authorized only by earlier role membership: re-check
 -- the relationship and its association record before returning anything.
 IF NOT truss.runtime_can_read_qualified(relation.document_id,relation.module,person)
  OR NOT truss.runtime_can_read_qualified(association_document,association_module,person) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 IF NOT FOUND THEN PERFORM truss.runtime_require_catalog_revision(captured_revision); RETURN NULL;END IF;
 row:=truss.runtime_graph_edge_row(selected);
 PERFORM truss.runtime_require_catalog_revision(captured_revision);
 -- Building the row reads further tables: re-check the whole edge before returning it.
 IF NOT truss.runtime_can_read_graph_edge_qualified(selected,person)
  OR NOT truss.runtime_can_read_graph_values(row,person) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 RETURN convert_to(row::text,'UTF8');
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_edge_by_key(text,text,text,text,text,text) FROM PUBLIC;

-- Association edges incident to one node, out/in/both, one or all readable
-- association relationships, ordered by relationship id, document, module then
-- key in byte order, after an optional continuation cursor. Self-loop once.
CREATE FUNCTION truss.graph_incident_edges(node_id bigint,node_type int,direction text,selected_rel_type int,after_cursor jsonb,
 maximum_edges int,maximum_bytes int,expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;node_owner truss.type_def%ROWTYPE;selected truss.edge%ROWTYPE;
 rows jsonb;page_items jsonb[]:='{}';item jsonb;item_bytes int;item_sep int;accepted int:=0;accepted_body int:=0;wrapper int;counted int:=0;more boolean:=false;
 after_doc text;after_mod text;after_rel text;after_key text;result bytea;captured_revision int;person oid;
 page_edges truss.edge[]:='{}';admitted_edge truss.edge;
BEGIN
 person:=truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest THEN
  RAISE EXCEPTION 'selected installed runtime required' USING ERRCODE='0A000';END IF;
 captured_revision:=(SELECT rev FROM truss.schema_head WHERE id=1);
 IF direction NOT IN ('out','in','both') OR direction IS NULL
  OR maximum_edges IS NULL OR maximum_edges NOT BETWEEN 1 AND 1000
  OR maximum_bytes IS NULL OR maximum_bytes NOT BETWEEN 1 AND 16777216 THEN
  RAISE EXCEPTION 'bounded neighborhood request required' USING ERRCODE='22023';END IF;
 IF after_cursor IS NOT NULL THEN
  IF jsonb_typeof(after_cursor) IS DISTINCT FROM 'object'
   OR after_cursor-ARRAY['documentId','moduleId','relationshipId','key']<>'{}'::jsonb
   OR NOT after_cursor ?& ARRAY['documentId','moduleId','relationshipId','key']
   OR EXISTS(SELECT 1 FROM jsonb_each(after_cursor) c WHERE jsonb_typeof(c.value) IS DISTINCT FROM 'string' OR octet_length(c.value#>>'{}') NOT BETWEEN 1 AND 4096) THEN
   RAISE EXCEPTION 'exact neighborhood continuation required' USING ERRCODE='22023';END IF;
  after_doc:=after_cursor->>'documentId';after_mod:=after_cursor->>'moduleId';
  after_rel:=after_cursor->>'relationshipId';after_key:=after_cursor->>'key';
 END IF;
 SELECT * INTO node_owner FROM truss.type_def WHERE type_id=node_type AND retired_rev IS NULL;
 IF NOT FOUND OR NOT truss.runtime_can_read_qualified(node_owner.document_id,node_owner.module,person) THEN RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 -- F3 reader gate: take the barrier before scanning any edges. Catalog
 -- admission above requires READ COMMITTED.
 PERFORM truss.runtime_bulk_reader_admit();
 -- The size check always uses more=true, matching the previous candidate encoding. Append is linear; serialize once.
 wrapper:=octet_length(convert_to(jsonb_build_object('edges','[]'::jsonb,'more',true)::text,'UTF8'));
 FOR selected IN
  SELECT e.* FROM truss.edge e JOIN truss.rel_def r ON r.rel_type_id=e.rel_type_id
  WHERE r.assoc_type_id IS NOT NULL AND r.retired_rev IS NULL AND e.order_key IS NOT NULL
   AND (selected_rel_type IS NULL OR e.rel_type_id=selected_rel_type)
   AND truss.runtime_can_read_graph_edge_qualified(e,person)
   AND (direction IN ('out','both') AND e.source_id=node_id AND e.source_type=node_type
    OR direction IN ('in','both') AND e.target_id=node_id AND e.target_type=node_type)
   AND (after_cursor IS NULL
    OR (r.rel_id COLLATE "C",r.document_id COLLATE "C",r.module COLLATE "C",e.order_key COLLATE "C")
     >(after_rel COLLATE "C",after_doc COLLATE "C",after_mod COLLATE "C",after_key COLLATE "C"))
  ORDER BY r.rel_id COLLATE "C",r.document_id COLLATE "C",r.module COLLATE "C",e.order_key COLLATE "C" LIMIT maximum_edges+1 LOOP
  counted:=counted+1;
  IF counted>maximum_edges THEN more:=true;EXIT;END IF;
  item:=truss.runtime_graph_edge_row(selected);
  item_bytes:=octet_length(convert_to(item::text,'UTF8'));
  item_sep:=CASE WHEN accepted>0 THEN 2 ELSE 0 END;
  IF wrapper+accepted_body+item_bytes+item_sep>maximum_bytes THEN
   IF counted=1 THEN RAISE EXCEPTION 'neighborhood edge exceeds byte limit' USING ERRCODE='54000';END IF;
   more:=true;EXIT;
  END IF;
  accepted_body:=accepted_body+item_bytes+item_sep;
  accepted:=accepted+1;
  page_items:=array_append(page_items,item);
  -- Remember each admitted edge so publication re-checks its readership.
  page_edges:=array_append(page_edges,selected);
 END LOOP;
 rows:=to_jsonb(page_items);
 result:=convert_to(jsonb_build_object('edges',rows,'more',more)::text,'UTF8');
 IF octet_length(result)>maximum_bytes THEN RAISE EXCEPTION 'neighborhood page exceeds byte limit' USING ERRCODE='54000';END IF;
 PERFORM truss.runtime_require_catalog_revision(captured_revision);
 -- Do not publish rows authorized only by earlier role membership: re-check the
 -- node and every admitted edge's readership before returning the page.
 IF NOT truss.runtime_can_read_qualified(node_owner.document_id,node_owner.module,person) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 FOREACH admitted_edge IN ARRAY page_edges LOOP
  IF NOT truss.runtime_can_read_graph_edge_qualified(admitted_edge,person) THEN
   RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 END LOOP;
 IF EXISTS(SELECT 1 FROM unnest(page_items) answer WHERE NOT truss.runtime_can_read_graph_values(answer,person)) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_incident_edges(bigint,int,text,int,jsonb,int,int,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_edge_by_key(selected_document text, selected_module text, selected_relationship text, key_text text, expected_release text, expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_edge_by_key(text,text,text,text,text,text)'::regprocedure,'read');
 RETURN truss.graph_edge_by_key("selected_document","selected_module","selected_relationship","key_text","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_edge_by_key(selected_document text, selected_module text, selected_relationship text, key_text text, expected_release text, expected_digest text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_incident_edges(node_id bigint, node_type integer, direction text, selected_rel_type integer, after_cursor jsonb, maximum_edges integer, maximum_bytes integer, expected_release text, expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_incident_edges(bigint,integer,text,integer,jsonb,integer,integer,text,text)'::regprocedure,'read');
 RETURN truss.graph_incident_edges("node_id","node_type","direction","selected_rel_type","after_cursor","maximum_edges","maximum_bytes","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_incident_edges(node_id bigint, node_type integer, direction text, selected_rel_type integer, after_cursor jsonb, maximum_edges integer, maximum_bytes integer, expected_release text, expected_digest text) FROM PUBLIC;

-- Scoped lookup of the paired edge row or association object created in a
-- committed transaction with the same key. Authorizes only the relationship's
-- and association record's modules (not unrelated modules in the document) and
-- inspects only create/metadata/delete journal rows.
CREATE FUNCTION truss.graph_association_partner(writer_xid text,selected_document text,selected_module text,selected_relationship text,
 partner_kind text,key_text text,expected_release text,expected_digest text) RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;relation truss.rel_def%ROWTYPE;assoc_owner truss.type_def%ROWTYPE;
 target_type int;target_xid xid8;frontier xid8;selected truss.journal%ROWTYPE;event jsonb;image jsonb;key_prop int;item jsonb;found_key text;
 partner_id bigint;
BEGIN
 PERFORM truss.runtime_require_history();
 PERFORM truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest THEN
  RAISE EXCEPTION 'selected installed runtime required' USING ERRCODE='0A000';END IF;
 IF writer_xid IS NULL OR writer_xid !~ '^(0|[1-9][0-9]{0,19})$'
  OR partner_kind IS NULL OR partner_kind NOT IN ('o','e')
  OR key_text IS NULL OR octet_length(key_text) NOT BETWEEN 1 AND 4096 THEN
  RAISE EXCEPTION 'bounded partner request required' USING ERRCODE='22023';END IF;
 target_xid:=writer_xid::xid8;
 frontier:=pg_snapshot_xmin(pg_current_snapshot());
 SELECT * INTO relation FROM truss.rel_def WHERE document_id=selected_document AND module=selected_module AND rel_id=selected_relationship AND retired_rev IS NULL;
 IF NOT FOUND OR relation.assoc_type_id IS NULL THEN RAISE EXCEPTION 'association relationship required' USING ERRCODE='22023';END IF;
 SELECT * INTO STRICT assoc_owner FROM truss.type_def WHERE type_id=relation.assoc_type_id;
 IF NOT truss.runtime_can_read(relation.document_id,relation.module) OR NOT truss.runtime_can_read(assoc_owner.document_id,assoc_owner.module) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 -- F3v reader gate: the association-partner scan refuses a durable loading
 -- generation after admission and before any journal row is decoded.
 PERFORM truss.runtime_bulk_reader_admit();
 -- An invisible xid answers NULL exactly as an idle store does, but only once
 -- admission has passed: during a loading generation the gate above refuses
 -- before this frontier comparison, so no caller learns the generation from a
 -- silently skipped scan.
 IF target_xid>=frontier THEN RETURN NULL;END IF;
 target_type:=CASE WHEN partner_kind='o' THEN relation.assoc_type_id ELSE relation.rel_type_id END;
 IF partner_kind='o' THEN
  SELECT prop_ids[1] INTO STRICT key_prop FROM truss.key_def WHERE type_id=relation.assoc_type_id AND is_primary AND retired_rev IS NULL;
 END IF;
 FOR selected IN SELECT * FROM truss.journal j WHERE j.xid=target_xid AND j.entity_kind=partner_kind::char(1) AND j.entity_type=target_type
  AND j.op IN ('create','metadata','delete') ORDER BY j.seq LOOP
  event:=convert_from(decode(selected.new_value->>'bytesBase64','base64'),'UTF8')::jsonb;
  image:=CASE WHEN event->>'operation'='delete' THEN event->'before' ELSE event->'after' END;
  IF partner_kind='e' THEN
   found_key:=image->'orderKey'->>'text';
  ELSE
   found_key:=NULL;
   FOR item IN SELECT value FROM jsonb_array_elements(image->'properties') LOOP
    IF (item->>'propertyId')::int=key_prop THEN found_key:=item->'value'->>'text';EXIT;END IF;
   END LOOP;
  END IF;
  IF found_key=key_text THEN
   -- Do not publish an answer authorized only by earlier role membership: leave the scan and re-check.
   partner_id:=selected.entity_id;EXIT;
  END IF;
 END LOOP;
 -- An absent partner is an answer too, so it is re-checked the same way.
 IF NOT truss.runtime_can_read(relation.document_id,relation.module) OR NOT truss.runtime_can_read(assoc_owner.document_id,assoc_owner.module) THEN
  RAISE EXCEPTION 'current graph reader required' USING ERRCODE='P1403';END IF;
 RETURN partner_id;
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_association_partner(text,text,text,text,text,text,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_association_partner(writer_xid text, selected_document text, selected_module text, selected_relationship text, partner_kind text, key_text text, expected_release text, expected_digest text) RETURNS bigint
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_association_partner(text,text,text,text,text,text,text,text)'::regprocedure,'read');
 RETURN truss.graph_association_partner("writer_xid","selected_document","selected_module","selected_relationship","partner_kind","key_text","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_association_partner(writer_xid text, selected_document text, selected_module text, selected_relationship text, partner_kind text, key_text text, expected_release text, expected_digest text) FROM PUBLIC;

-- Every retained event of one entity below the snapshot frontier, oldest first
-- by (writer xid, seq), in one call (CONTRACT-020 OQ-2). It is read_history
-- paged to its end inside one statement snapshot: the entity selection, reader
-- authorization, retained-module rules and complete-group checks are those of
-- read_history (runtime_history_entity and runtime_history_group). Bounded by
-- maximum_events and maximum_bytes: exceeding either raises 54000, never a
-- truncated result.
--
-- Output (UTF-8 JSON, as bytea):
--   {"outcome":"events","safeWatermarkXid":"<frontier>",
--    "events":[{"contentBase64","sha256","writerXid","seq","version"},...]}
-- Each event is the member read_history returns in a page: contentBase64 is the
-- retained event bytes (truss-history-event), with a graph-only delete clock
-- projection for Weft 0.4.59. sha256 hashes the returned bytes.
-- writerXid/seq/version are decimal strings. Events are ordered by
-- (writerXid, seq) as integers. An entity with no retained events yields an
-- empty array. There is no cursor: the result is complete or refused.
-- The selection is the read_history E8 object {kind,documentId,moduleId,definitionId,id}.
-- Refusals: 22023 bounds or selection, P1403 unauthorized reader, 0A000 wrong
-- release or profile, 54000 exceeds maximum_events or maximum_bytes, 55P03
-- catalog changed during the read, P1010 or 55000 retained history unavailable.
CREATE FUNCTION truss.graph_entity_events(selection jsonb,maximum_events int,maximum_bytes int,expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE entity jsonb;frontier xid8;captured_revision int;after_xid xid8:='0';after_seq bigint:=0;first_event truss.journal%ROWTYPE;
 items jsonb;collected jsonb[]:='{}';member jsonb;total_events int:=0;total_bytes int:=0;result bytea;events jsonb;missing_event boolean;
 collected_groups_xid xid8[]:='{}';collected_groups_ver bigint[]:='{}';required_group int;person oid;
BEGIN
 IF maximum_events IS NULL OR maximum_events NOT BETWEEN 1 AND 65536 OR maximum_bytes IS NULL OR maximum_bytes NOT BETWEEN 1 AND 16777216 THEN
  RAISE EXCEPTION 'bounded entity events request required' USING ERRCODE='22023';END IF;
 -- Resolve the actor once so every group dependency below is checked against live membership.
 person:=truss.runtime_person(false);
 entity:=truss.runtime_history_entity(selection,expected_release,expected_digest);
 -- F3v reader gate: entity-event reads refuse a durable loading generation
 -- here, after admission and before the first journal group is collected.
 PERFORM truss.runtime_bulk_reader_admit();
 captured_revision:=(SELECT rev FROM truss.schema_head WHERE id=1);frontier:=pg_snapshot_xmin(pg_current_snapshot());
 LOOP
  SELECT * INTO first_event FROM truss.journal j WHERE j.entity_kind=(CASE entity->>'kind' WHEN 'object' THEN 'o' ELSE 'e' END)::char(1)
   AND j.entity_id=(entity->>'id')::bigint AND j.entity_type=(entity->>'typeId')::int AND j.xid<frontier
   AND (j.xid,j.seq)>(after_xid,after_seq) ORDER BY j.xid,j.seq LIMIT 1;
  EXIT WHEN NOT FOUND;
  -- The group routine refuses at the remaining event and byte allowance.
  items:=truss.runtime_history_group_qualified(entity,first_event.xid,first_event.ver,maximum_events-total_events,greatest(maximum_bytes-total_bytes,0),person);
  IF (first_event.xid,(items->0->>'seq')::bigint)<=(after_xid,after_seq) THEN RAISE EXCEPTION 'complete group cursor required' USING ERRCODE='22023';END IF;
  total_events:=total_events+jsonb_array_length(items);
  total_bytes:=total_bytes+octet_length(items::text);
  IF total_events>maximum_events OR total_bytes>maximum_bytes THEN RAISE EXCEPTION 'entity events exceed bound' USING ERRCODE='54000';END IF;
  -- Append each member. Chunk concatenation with || copies the events already collected.
  FOR member IN SELECT value FROM jsonb_array_elements(items) LOOP collected:=array_append(collected,member);END LOOP;
  after_xid:=first_event.xid;after_seq:=(items->-1->>'seq')::bigint;
  -- Remember each collected group so publication re-checks it against live membership.
  collected_groups_xid:=array_append(collected_groups_xid,first_event.xid);
  collected_groups_ver:=array_append(collected_groups_ver,first_event.ver);
 END LOOP;
 -- Weft reads before.updatedAt to date deletions. The complete original
 -- group has already passed history validation, so project the journal clock
 -- only in the response used for graph decoding.
 SELECT coalesce(jsonb_agg(CASE WHEN j.op='delete' THEN
  item.value||jsonb_build_object('contentBase64',replace(encode(projected.bytes,'base64'),chr(10),''),
   'sha256',encode(sha256(projected.bytes),'hex')) ELSE item.value END ORDER BY item.ordinality),'[]'::jsonb),
  coalesce(bool_or(j.seq IS NULL),false) INTO events,missing_event
 FROM unnest(collected) WITH ORDINALITY AS item(value,ordinality)
 LEFT JOIN truss.journal j ON j.entity_kind=(CASE entity->>'kind' WHEN 'object' THEN 'o' ELSE 'e' END)::char(1)
  AND j.entity_type=(entity->>'typeId')::int AND j.entity_id=(entity->>'id')::bigint
  AND j.xid=(item.value->>'writerXid')::xid8 AND j.seq=(item.value->>'seq')::bigint
 LEFT JOIN LATERAL (
  SELECT CASE WHEN j.op='delete' THEN convert_to(jsonb_set(
   convert_from(decode(item.value->>'contentBase64','base64'),'UTF8')::jsonb,
   '{before,updatedAt}',to_jsonb(to_char(j.at,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')))::text,'UTF8') END AS bytes
 ) projected ON true;
 IF missing_event THEN RAISE EXCEPTION 'retained history unavailable' USING ERRCODE='P1010';END IF;
 result:=convert_to(jsonb_build_object('outcome','events','safeWatermarkXid',frontier::text,'events',events)::text,'UTF8');
 IF octet_length(result)>maximum_bytes THEN RAISE EXCEPTION 'entity events exceed bound' USING ERRCODE='54000';END IF;
 PERFORM truss.runtime_require_catalog_revision(captured_revision);
 PERFORM truss.runtime_history_entity(selection,expected_release,expected_digest);
 -- Do not publish groups authorized only by earlier role membership: re-check every collected group dependency.
 FOR required_group IN 1..coalesce(array_length(collected_groups_xid,1),0) LOOP
  PERFORM truss.runtime_history_group_qualified(entity,collected_groups_xid[required_group],collected_groups_ver[required_group],
   maximum_events,maximum_bytes,person);
 END LOOP;
 RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_entity_events(jsonb,int,int,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_entity_events(selection jsonb, maximum_events integer, maximum_bytes integer, expected_release text, expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_entity_events(jsonb,integer,integer,text,text)'::regprocedure,'read');
 RETURN truss.graph_entity_events("selection","maximum_events","maximum_bytes","expected_release","expected_digest");
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_entity_events(selection jsonb, maximum_events integer, maximum_bytes integer, expected_release text, expected_digest text) FROM PUBLIC;
