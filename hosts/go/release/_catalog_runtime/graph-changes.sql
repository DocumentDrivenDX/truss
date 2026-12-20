-- SPDX-License-Identifier: MIT OR Apache-2.0
-- Keep grants, data and the inclusive resume boundary on the same snapshot.
CREATE FUNCTION truss.graph_changes_answer(after_position text,person oid) RETURNS SETOF text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex
BEGIN ATOMIC
 WITH RECURSIVE memberships(role_oid) AS (
  SELECT person UNION SELECT m.roleid FROM pg_auth_members m JOIN memberships p ON m.member=p.role_oid
 ), boundary AS MATERIALIZED (
  SELECT s.modules,s.last_replace_xid, 'truss-graph-copy/0.1:'||i.installation_id::text||':'||s.epoch::text||':' AS prefix,
   -- Crash recovery can reuse numbers assigned after the last durable replace.
   least(pg_snapshot_xmin(pg_current_snapshot()),(s.last_replace_xid::text::numeric+1)::text::xid8) AS oldest,
   -- Protocol, two UUIDs with separators and up to 20 decimal digits.
   CASE WHEN octet_length(after_position)<=115 THEN
    (regexp_match(after_position COLLATE "C",
     '^truss-graph-copy/0[.]1:([0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}:){2}(0|[1-9][0-9]{0,19})$'))[3]
   END AS digits
  FROM truss.graph_copy_state s CROSS JOIN truss.catalog_runtime_installation i
 ), decision AS MATERIALIZED (
  SELECT prefix||oldest::text AS position, CASE
   WHEN EXISTS(SELECT FROM jsonb_array_elements(modules) m
    WHERE NOT EXISTS(SELECT FROM truss.module_access a JOIN pg_roles r ON r.rolname::text IN(a.reader_role,a.writer_role)
     JOIN memberships p ON p.role_oid=r.oid
     WHERE a.document_id=m->>'documentId' AND a.module=m->>'moduleId')) THEN 'authorization_denied'
   WHEN last_replace_xid IS NULL THEN 'not_ready'
   WHEN after_position IS NULL THEN NULL
   WHEN digits IS NULL OR digits::numeric>18446744073709551615 THEN 'malformed'
   WHEN after_position<>prefix||digits THEN 'epoch'
   WHEN digits::xid8>oldest THEN 'future'
  END AS reason, digits FROM boundary
 ), sized AS (
  -- One-time filters keep refusals out of both scans, even with a sequential plan.
  SELECT item,octet_length(item) AS bytes FROM truss.graph_copy_item
  WHERE (SELECT reason IS NULL AND after_position IS NULL FROM decision) AND live
  UNION ALL
  SELECT item,octet_length(item) FROM truss.graph_copy_item
  WHERE (SELECT reason IS NULL AND after_position IS NOT NULL FROM decision)
    AND xid>=(SELECT CASE WHEN reason IS NULL THEN digits::xid8 END FROM decision)
 ), grouped AS (
  -- Use the same arbitrary order for item numbers and byte offsets.
  SELECT *,row_number() OVER w AS n,(sum(bytes) OVER w-bytes)/262144 AS bucket
  FROM sized WINDOW w AS (ROWS UNBOUNDED PRECEDING)
 ), parts AS (
  SELECT row_number() OVER (ORDER BY min(n)) AS part,count(*) AS total,string_agg(item,',') AS items
  FROM grouped GROUP BY bucket,CASE WHEN bytes>262144 THEN n END
 )
 SELECT body FROM (
  SELECT part,'{"part":"'||part::text||'","items":['||items||']}' AS body FROM parts
  UNION ALL
  SELECT NULL,CASE
   WHEN reason IS NULL THEN json_build_object('position',position,'parts',count(part)::text,
    'items',coalesce(sum(total),0)::text)::text
   WHEN reason IN('authorization_denied','not_ready') THEN json_build_object('outcome','refused','reason',reason)::text
   ELSE json_build_object('outcome','refused','reason','start_over','detail',reason)::text END
  FROM decision LEFT JOIN parts ON true GROUP BY position,reason
 ) answer ORDER BY part NULLS LAST;
END;
REVOKE ALL ON FUNCTION truss.graph_changes_answer(text,oid) FROM PUBLIC;

CREATE FUNCTION truss.graph_changes(after_position text,expected_release text,expected_digest text) RETURNS SETOF text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
DECLARE person oid; installation truss.catalog_runtime_installation%ROWTYPE;
BEGIN
 person:=truss.runtime_person(false);
 SELECT * INTO STRICT installation FROM truss.runtime_current_installation();
 IF installation.release_id IS DISTINCT FROM expected_release OR installation.release_sha256 IS DISTINCT FROM expected_digest
  OR NOT EXISTS(SELECT FROM truss.setting WHERE key='key_reuse' AND value='"allow"'::jsonb) THEN
  RAISE EXCEPTION 'selected copy-store runtime required' USING ERRCODE='0A000';
 END IF;
 IF pg_current_xact_id_if_assigned() IS NOT NULL THEN
  RAISE EXCEPTION 'changes requires a transaction without writes' USING ERRCODE='25001';
 END IF;
 -- Check the same module membership as graph_changes_answer using only metadata.
 -- A refused caller must never reach the gate or learn the loading generation.
 IF EXISTS(
  WITH RECURSIVE memberships(role_oid) AS (
   SELECT person UNION SELECT m.roleid FROM pg_auth_members m JOIN memberships p ON m.member=p.role_oid
  )
  SELECT FROM truss.graph_copy_state s CROSS JOIN LATERAL jsonb_array_elements(s.modules) m
  WHERE NOT EXISTS(SELECT FROM truss.module_access a JOIN pg_roles r ON r.rolname::text IN(a.reader_role,a.writer_role)
   JOIN memberships p ON p.role_oid=r.oid
   WHERE a.document_id=m->>'documentId' AND a.module=m->>'moduleId')
 ) THEN
  RETURN QUERY SELECT json_build_object('outcome','refused','reason','authorization_denied')::text;
  RETURN;
 END IF;
 -- Authorized feeds take the shared barrier before scanning any COPY items.
 -- Begin drains admitted readers, which hold the barrier through transaction end.
 -- A busy refusal releases the barrier at statement abort. The answer rechecks
 -- authorization on the same snapshot as visibility, rows and the position.
 PERFORM truss.runtime_bulk_reader_admit();
 RETURN QUERY SELECT * FROM truss.graph_changes_answer(after_position,person);
END;
$$;
REVOKE ALL ON FUNCTION truss.graph_changes(text,text,text) FROM PUBLIC;

CREATE FUNCTION truss.person_graph_changes(after_position text,expected_release text,expected_digest text) RETURNS SETOF text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp SET row_security=off SET TimeZone='UTC' SET bytea_output=hex AS $$
BEGIN
 PERFORM truss.require_person_invocation('truss.graph_changes(text,text,text)'::regprocedure,'read');
 RETURN QUERY SELECT * FROM truss.graph_changes(after_position,expected_release,expected_digest);
END;
$$;
REVOKE ALL ON FUNCTION truss.person_graph_changes(text,text,text) FROM PUBLIC;
