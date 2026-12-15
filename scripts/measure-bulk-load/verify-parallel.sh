#!/bin/bash
# usage: verify-parallel.sh SOCKET_DIR N
SOCK=$1; N=$2; HERE=$(cd "$(dirname "$0")" && pwd)
P="${TRUSS_PG_BIN:-$(dirname "$(command -v psql)")}/psql -h $SOCK -U ${TRUSS_PG_USER:-truss_local_admin} -d ${TRUSS_PG_DB:-truss_local} -X -Atq -v ON_ERROR_STOP=1"
read MIN MAX < <($P -F' ' -c "SELECT min(id), max(id) FROM truss.object")
START=$(python3 -c 'import time;print(time.time())')
for ((i=0;i<N;i++)); do
  lo=$(( MIN + (MAX-MIN+1)*i/N )); hi=$(( MIN + (MAX-MIN+1)*(i+1)/N - 1 ))
  $P -v lo=$lo -v hi=$hi -f "$HERE/verify-range.sql" > /tmp/ver-out.$i 2>&1 &
done
wait
python3 -c "import time;print('WALL N=$N %.2f' % (time.time()-$START))"
cat /tmp/ver-out.* | tr '\n' ' '; echo
