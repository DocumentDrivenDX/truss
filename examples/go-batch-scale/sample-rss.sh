#!/bin/bash
# sample-rss.sh — external memory sampler for go-batch-scale measurements.
#
# Usage: bash sample-rss.sh <workdir-tag> <out.csv> [binary-path]
#
# While the measurement tool runs, this samples every 0.2 s: the resident set
# size (RSS) of the tool process plus its embedded PostgreSQL process tree —
# the postmaster matched by the "-D" data path under <workdir-tag>, plus all
# descendant backends (helper processes rewrite their title but keep ppid) —
# alongside the current phase marker the tool writes to <workdir-tag>/.phase.
# RSS sums double-count shared pages, so they are conservative against any
# memory limit. A 0.2 s sampling interval can miss short peaks.
#
# Output CSV columns: epoch_ms,phase,procs,total_rss_kb,max_proc_rss_kb.
# The loop ends by itself once the tool process is gone.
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
      # roots: the measurement program and the postmaster holding our data dir
      for (p in cmd) {
        if (index(cmd[p], bin) == 1 || (index(cmd[p], "bin/postgres -D ") && index(cmd[p], tag))) root[p]=1
      }
      # close under parents (helper backends rewrite their title but keep ppid)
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