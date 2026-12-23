-- SPDX-License-Identifier: MIT OR Apache-2.0
CREATE EVENT TRIGGER truss_schema_ddl_writer_barrier ON ddl_command_start
 WHEN TAG IN ('CREATE SCHEMA','ALTER SCHEMA','DROP SCHEMA')
 EXECUTE FUNCTION truss.runtime_fence_routine_ddl_writer();
ALTER EVENT TRIGGER truss_schema_ddl_writer_barrier ENABLE ALWAYS;
