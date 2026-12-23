#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
import os, signal, subprocess, sys, time

pgdata, out = sys.argv[1], sys.argv[2]
peak = {'sum': 0, 'pg': 0, 'client': 0, 'procs': 0, 'maxone': 0}
stop = False
def handler(*a):
    global stop; stop = True
signal.signal(signal.SIGTERM, handler); signal.signal(signal.SIGINT, handler)
f = open(out, 'w'); f.write('t,pg_kb,client_kb,procs,max_single_kb\n')
t0 = time.time()
while not stop:
    try:
        master = int(open(os.path.join(pgdata, 'postmaster.pid')).readline())
    except Exception:
        time.sleep(0.2); continue
    rows = []
    for line in subprocess.run(['ps', '-axo', 'pid=,ppid=,rss=,command='], capture_output=True, text=True).stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
    kids = {master}
    changed = True
    while changed:
        changed = False
        for pid, ppid, rss, cmd in rows:
            if ppid in kids and pid not in kids:
                kids.add(pid); changed = True
    pg = sum(r for pid, _, r, _ in rows if pid in kids)
    client = sum(r for pid, _, r, c in rows if pid not in kids and ('bulk-client' in c or 'bulk-e2e2' in c or 'bulk-e3' in c or 'umf-loader' in c or ' -h /tmp/tbs/sock' in c or ' -h /tmp/ub/sock' in c))
    mx = max([r for pid, _, r, _ in rows if pid in kids] or [0])
    n = len(kids)
    f.write(f'{time.time()-t0:.1f},{pg},{client},{n},{mx}\n'); f.flush()
    peak['pg'] = max(peak['pg'], pg); peak['client'] = max(peak['client'], client); peak['sum'] = max(peak['sum'], pg + client)
    peak['procs'] = max(peak['procs'], n); peak['maxone'] = max(peak['maxone'], mx)
    time.sleep(0.2)
print('PEAK sum_mb=%.0f pg_mb=%.0f client_mb=%.0f postgres_processes=%d max_single_process_mb=%.0f' % (
    peak['sum'] / 1024, peak['pg'] / 1024, peak['client'] / 1024, peak['procs'], peak['maxone'] / 1024))
