-- SPDX-License-Identifier: MIT OR Apache-2.0
CREATE FUNCTION truss.acquire_action_mapping_cut()
RETURNS pg_catalog.void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
 PERFORM truss.acquire_action_store_source_cut();
 LOCK TABLE ONLY truss.action_family_registration IN SHARE MODE NOWAIT;
 IF (SELECT count(*) FROM ONLY truss.action_family_registration)>64 THEN
  RAISE EXCEPTION 'original action declaration scope bound exceeded' USING ERRCODE='54000';
 END IF;
 PERFORM 1 FROM ONLY truss.action_family_registration ORDER BY family_registration_id FOR SHARE NOWAIT;
 PERFORM truss.acquire_action_subject_cut();
 LOCK TABLE ONLY truss.action_role_binding IN SHARE MODE NOWAIT;
 IF (SELECT count(*) FROM ONLY truss.action_role_binding) > 4096 THEN
  RAISE EXCEPTION 'original action mapping scope bound exceeded' USING ERRCODE='54000';
 END IF;
 PERFORM 1 FROM ONLY truss.action_role_binding
  ORDER BY binding_id FOR SHARE NOWAIT;
END;
$$;
REVOKE ALL ON FUNCTION truss.acquire_action_mapping_cut() FROM PUBLIC;
