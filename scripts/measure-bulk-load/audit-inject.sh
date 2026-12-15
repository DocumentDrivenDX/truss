#!/bin/bash
# Defect-injection suite for the audit on a SCRATCH store that holds a clean bulk load (never a real store).
# For each defect: BEGIN, inject (session_replication_role=replica bypasses the guards and foreign keys), run audit-checks.sql, dump the
# rows for the Rust audit, ROLLBACK, run the Rust audit. Prints, per defect, the SQL checks that fired and the Rust audit findings.
# usage: audit-inject.sh PSQL_CMD UMF_REPO UMF_DOC LOADER CONTEXT_JSON RECEIPT_ITEMS WORKDIR
set -e
P=$1; REPO=$2; DOC=$3; LOADER=$4; CTX=$5; RECEIPT=$6; W=$7
HERE="$(cd "$(dirname "$0")" && pwd)"
run_case() {
  name=$1; shift; inject=$1
  cat > $W/case.sql <<SQL
BEGIN;
SET LOCAL session_replication_role = replica;
$inject
\\pset format unaligned
\\o $W/sql_out.txt
\\i $HERE/audit-checks.sql
\\o
\\set audit_path '$W/dump.tsv'
\\i $HERE/audit-dump.sql
ROLLBACK;
SQL
  $P -Atq -v receipt_items=$RECEIPT -v ON_ERROR_STOP=1 -f $W/case.sql >/dev/null
  fired=$(grep -v '^rows_' $W/sql_out.txt | awk '$2 != 0 {printf "%s=%s ", $1, $2}')
  rust=$($LOADER $REPO $DOC x 8 1 audit $CTX $W/dump.tsv 1 2>&1 | grep AUDIT | sed 's/.*findings=//; s/ seconds.*//')
  echo "DEFECT $name | sql: ${fired:-none} | rust: $rust"
}
run_case clean "SELECT 1;"
run_case delete_object_row "DELETE FROM truss.object WHERE id = (SELECT object_id FROM truss.graph_copy_item WHERE kind='node' ORDER BY object_id LIMIT 1 OFFSET 500);"
run_case delete_bucket_row "DELETE FROM truss.object_key_bucket WHERE object_id = (SELECT object_id FROM truss.graph_copy_item WHERE kind='node' ORDER BY object_id LIMIT 1 OFFSET 500);"
run_case delete_item_row "DELETE FROM truss.graph_copy_item WHERE object_id = (SELECT object_id FROM truss.graph_copy_item WHERE kind='node' ORDER BY object_id LIMIT 1 OFFSET 500);"
run_case delete_guard_row "DELETE FROM truss.key_bucket_guard WHERE ctid = (SELECT ctid FROM truss.key_bucket_guard LIMIT 1 OFFSET 500);"
run_case delete_edge_row "DELETE FROM truss.edge WHERE id = (SELECT min(id) FROM truss.edge);"
run_case wrong_guard_hash "UPDATE truss.key_bucket_guard SET key_sha256 = sha256('x'::bytea) WHERE ctid = (SELECT ctid FROM truss.key_bucket_guard LIMIT 1 OFFSET 500);"
run_case duplicate_object_and_bucket "INSERT INTO truss.object SELECT id + 900000000, type_id, props, retained, root_id, root_type, rev, ver, created_at, updated_at FROM truss.object WHERE id = (SELECT min(object_id) FROM truss.graph_copy_item WHERE kind='node'); INSERT INTO truss.object_key_bucket(storage_row_id,type_id,key_num,object_id,namespace_bytes,key_bytes,original_context_bytes) SELECT storage_row_id + 900000000, type_id, key_num, object_id + 900000000, namespace_bytes, key_bytes, original_context_bytes FROM truss.object_key_bucket WHERE object_id = (SELECT min(object_id) FROM truss.graph_copy_item WHERE kind='node');"
run_case swap_two_edge_targets "UPDATE truss.edge e SET target_id = x.t FROM (SELECT id, lead(target_id) OVER (ORDER BY id) AS t FROM (SELECT id, target_id FROM truss.edge ORDER BY id LIMIT 2) q) x WHERE e.id = x.id AND x.t IS NOT NULL;"
run_case swap_ids_of_two_documents "UPDATE truss.object SET id = CASE id WHEN a THEN b ELSE a END FROM (SELECT min(object_id) a, max(object_id) b FROM truss.graph_copy_item WHERE kind='node') s WHERE id IN (s.a, s.b); UPDATE truss.graph_copy_item SET object_id = CASE object_id WHEN a THEN b ELSE a END FROM (SELECT min(object_id) a, max(object_id) b FROM truss.graph_copy_item WHERE kind='node') s WHERE object_id IN (s.a, s.b) AND kind='node'; UPDATE truss.object_key_bucket SET object_id = CASE object_id WHEN a THEN b ELSE a END FROM (SELECT min(object_id) a, max(object_id) b FROM truss.graph_copy_item WHERE kind='node') s WHERE object_id IN (s.a, s.b);"
run_case delete_whole_record_all_tables "WITH o AS (SELECT object_id FROM truss.graph_copy_item WHERE kind='node' ORDER BY object_id LIMIT 1 OFFSET 500), d1 AS (DELETE FROM truss.graph_copy_item WHERE object_id IN (SELECT object_id FROM o)), d2 AS (DELETE FROM truss.object_key_bucket WHERE object_id IN (SELECT object_id FROM o)), d3 AS (DELETE FROM truss.key_bucket_guard WHERE (namespace_sha256, key_sha256) IN (SELECT sha256(namespace_bytes), sha256(key_bytes) FROM truss.object_key_bucket WHERE object_id IN (SELECT object_id FROM o))) DELETE FROM truss.object WHERE id IN (SELECT object_id FROM o);"
run_case change_item_value_not_props "UPDATE truss.graph_copy_item SET item = replace(item, 'Field note', 'Field NOTE') WHERE ctid = (SELECT ctid FROM truss.graph_copy_item WHERE kind='node' LIMIT 1 OFFSET 500);"
