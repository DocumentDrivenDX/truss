#!/bin/bash
# Usage: bash sample-rss.sh <workdir-tag> <out.csv> [binary-path]
set -u
TAG="$1"; OUT="$2"; BIN="${3:-/tmp/go-batch-scale}"
echo "epoch_ms,phase,procs,total_rss_kb,max_proc_rss_kb" > "$OUT"
while true; do
  ms="$(perl -MTime::HiRes=time -e 'printf "%.0f", time()*1000')"
  phase="$(cat "$TAG/.phase" 2>/dev/null || echo gone)"
  snap="$(ps -axo pid=,ppid=,rss=,command= 2>/dev/null)"
  read -r procs total maxproc <<< "$(printf '%s\n' "$snap" | awk -v bin="$BIN" -v tag="$TAG" '
    { pid[$1]=$2; rss[$1]=$3; cmd[$1]=substr($0, index($0,$4)) }
    END {
      for (p in cmd) {
        if (index(cmd[p], bin) == 1 || (index(cmd[p], "bin/postgres -D ") && index(cmd[p], tag))) root[p]=1
      }
      for (iter=0; iter<6; iter++)
        for (p in pid) if (pid[p] in root) root[p]=1
      n=0; t=0; m=0
      for (p in root) { n++; t+=rss[p]; if (rss[p]>m) m=rss[p] }
      print n+0, t+0, m+0
    }')"
  echo "$ms,$phase,$procs,$total,$maxproc" >> "$OUT"
  pgrep -f "$BIN -count" >/dev/null 2>&1 || break
  sleep 0.2
done