-- Private cluster logins and memberships belong to the host.
CREATE ROLE truss_local_registrar LOGIN;
CREATE ROLE truss_local_graph LOGIN;
CREATE ROLE truss_local_reader NOLOGIN;
CREATE ROLE truss_local_writer NOLOGIN;
GRANT truss_local_registration TO truss_local_registrar WITH SET FALSE;
GRANT truss_local_reader, truss_local_writer TO truss_local_graph WITH SET FALSE;
SET LOCAL SESSION AUTHORIZATION truss_local_registrar;
