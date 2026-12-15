#!/bin/bash
# Run the floor scenarios three times each against a private PostgreSQL socket.
# usage: floor-matrix.sh SOCKET_DIR DATA_DIR LABEL [PARALLEL_MAINT_WORKERS]
set -u
SOCK=$1; DATA=$2; LABEL=$3; PMW=${4:-2}
HERE=$(cd "$(dirname "$0")" && pwd)
EXT="ALTER TABLE {s}.object ALTER COLUMN props SET STORAGE EXTERNAL; ALTER TABLE {s}.graph_copy_item ALTER COLUMN item SET STORAGE EXTERNAL;"
SETM="SET LOCAL max_parallel_maintenance_workers=$PMW; SET LOCAL maintenance_work_mem='1GB';"
run() { # name scenario [env...]
  local name=$1 sc=$2; shift 2
  for i in 1 2 3; do
    out=$(env "$@" python3 "$HERE/floor.py" "$SOCK" "$DATA" "$sc" 2>&1 | grep -E "TOTAL|ERROR|^(object|guard|bucket|item) ")
    echo "$LABEL | $name | run $i | $(echo $out | tr '\n' ' ')"
  done
}
run copy_only_pglz         copy_only           FLOOR_SET="$SETM"
run copy_only_external     copy_only           FLOOR_SET="$SETM" FLOOR_POST_CREATE="$EXT"
run idx_first_logged       idx_first           FLOOR_SET="$SETM"
run idx_after_logged       idx_after_logged    FLOOR_SET="$SETM"
run idx_after_logged_ext   idx_after_logged    FLOOR_SET="$SETM" FLOOR_POST_CREATE="$EXT"
run idx_after_unlogged     idx_after_unlogged  FLOOR_SET="$SETM"
run idx_after_unlogged_ext idx_after_unlogged  FLOOR_SET="$SETM" FLOOR_POST_CREATE="$EXT"
