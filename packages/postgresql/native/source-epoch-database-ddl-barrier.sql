CREATE EVENT TRIGGER truss_database_ddl_writer_barrier ON ddl_command_start
 EXECUTE FUNCTION truss.runtime_fence_routine_ddl_writer();
ALTER EVENT TRIGGER truss_database_ddl_writer_barrier ENABLE ALWAYS;
