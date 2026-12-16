#!/bin/bash
# usage: prep-parallel.sh SOCKET_DIR N [DOCS]  -- run prep-range.sql in N concurrent sessions
SOCK=$1; N=$2; DOCS=${3:-100000}; HERE=$(cd "$(dirname "$0")" && pwd)
P="${TRUSS_PG_BIN:-$(dirname "$(command -v psql)")}/psql -h $SOCK -U ${TRUSS_PG_USER:-truss_local_admin} -d ${TRUSS_PG_DB:-truss_local} -X -Atq -v ON_ERROR_STOP=1"
$P -c "TRUNCATE bulk_scratch.prep"
START=$(python3 -c 'import time;print(time.time())')
for ((i=0;i<N;i++)); do
  lo=$(( DOCS*i/N + 1 )); hi=$(( DOCS*(i+1)/N ))
  $P -v lo=$lo -v hi=$hi -f "$HERE/prep-range.sql" > /tmp/prep-out.$i 2>&1 &
done
wait
python3 -c "import time;print('WALL N=$N docs=$DOCS %.2f' % (time.time()-$START))"
cat /tmp/prep-out.* | grep -E "RANGE|ERROR" | tr '\n' ' '; echo
$P -c "SELECT 'rows ' || count(*) || ' bad ' || count(*) FILTER (WHERE cardinality(bad) > 0) FROM bulk_scratch.prep"
