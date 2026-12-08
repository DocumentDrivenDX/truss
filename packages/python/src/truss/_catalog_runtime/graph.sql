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
-- returned, and the caller must read every module those documents declare.
CREATE FUNCTION truss.graph_read_after(after_position text,maximum_transactions int,selected_documents jsonb,maximum_bytes int,
 expected_release text,expected_digest text) RETURNS bytea
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE installation truss.catalog_runtime_installation%ROWTYPE;lower_xid numeric:=0;frontier numeric;next_xid numeric;writer xid8;
 documents text[];selected record;transactions jsonb:='[]';facts jsonb;found_count int:=0;result bytea;captured_revision int;
BEGIN
 PERFORM truss.runtime_person(false);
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
 FOR selected IN SELECT document_id,module FROM truss.type_def WHERE document_id=ANY(documents) AND retired_rev IS NULL
  UNION SELECT document_id,module FROM truss.rel_def WHERE document_id=ANY(documents) AND retired_rev IS NULL LOOP
  IF NOT truss.runtime_can_read(selected.document_id,selected.module) THEN
   RAISE EXCEPTION 'current feed module reader required' USING ERRCODE='P1403';END IF;
 END LOOP;
 next_xid:=frontier;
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
  transactions:=transactions||jsonb_build_array(jsonb_build_object('writerXid',writer::text,
   'position','truss-graph-feed/0.1:'||(writer::text::numeric+1)::text,'facts',facts));
  IF octet_length(transactions::text)>maximum_bytes THEN RAISE EXCEPTION 'whole feed transaction exceeds byte limit' USING ERRCODE='54000';END IF;
 END LOOP;
 IF captured_revision IS DISTINCT FROM (SELECT rev FROM truss.schema_head WHERE id=1) THEN RAISE EXCEPTION 'feed context changed' USING ERRCODE='55P03';END IF;
 result:=convert_to(jsonb_build_object('transactions',transactions,'next','truss-graph-feed/0.1:'||next_xid::text)::text,'UTF8');
 IF octet_length(result)>maximum_bytes THEN RAISE EXCEPTION 'whole feed page exceeds byte limit' USING ERRCODE='54000';END IF;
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
