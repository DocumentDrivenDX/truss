#!/usr/bin/env python3
# SPDX-License-Identifier: MIT OR Apache-2.0
"""macOS memory sampler for the first-start gate. PSS (ADR-013's metric) exists only on Linux (/proc/PID/smaps_rollup);
macOS has none, so this reports two bounds every second for the postmaster tree plus the loader, psql and Python driver:
  footprint: sum of `footprint` (private dirty memory per process; shared_buffers is not counted by it), and
  rss: sum of resident set sizes (counts shared pages once per process, so it overstates).
A PSS-like estimate is footprint_sum + shared_buffers (the shared segment counted once, fully touched: an upper bound).
Prints PEAK lines at SIGTERM. usage: footprint-sample.py PGDATA_DIR OUT_CSV"""
import os, re, signal, subprocess, sys, time
pgdata, out = sys.argv[1], sys.argv[2]
stop = False
def handler(*a):
    global stop; stop = True
signal.signal(signal.SIGTERM, handler); signal.signal(signal.SIGINT, handler)
UNIT = {'KB': 1 / 1024, 'MB': 1, 'GB': 1024, 'bytes': 1 / 1048576, 'B': 1 / 1048576}
peak = {'fp': 0, 'rss': 0}
f = open(out, 'w'); f.write('t,procs,footprint_mb,rss_mb\n'); t0 = time.time()
while not stop:
    try:
        master = int(open(os.path.join(pgdata, 'postmaster.pid')).readline())
    except Exception:
        time.sleep(0.5); continue
    rows = []
    for line in subprocess.run(['ps', '-axo', 'pid=,ppid=,rss=,command='], capture_output=True, text=True).stdout.splitlines():
        p = line.split(None, 3)
        if len(p) == 4: rows.append((int(p[0]), int(p[1]), int(p[2]), p[3]))
    kids = {master}; ch = True
    while ch:
        ch = False
        for pid, ppid, _, _ in rows:
            if ppid in kids and pid not in kids: kids.add(pid); ch = True
    mine = [(pid, rss) for pid, _, rss, c in rows if pid in kids or any(k in c for k in ('umf-loader', 'bulk-e3', ' -h /tmp/ub/sock'))]
    rss = sum(r for _, r in mine) / 1024
    fp = 0.0
    out_txt = subprocess.run(['footprint'] + [str(p) for p, _ in mine], capture_output=True, text=True).stdout
    for m in re.finditer(r'Footprint: ([\d.]+) (KB|MB|GB|bytes|B)', out_txt):
        fp += float(m.group(1)) * UNIT[m.group(2)]
    f.write(f'{time.time()-t0:.1f},{len(mine)},{fp:.0f},{rss:.0f}\n'); f.flush()
    peak['fp'] = max(peak['fp'], fp); peak['rss'] = max(peak['rss'], rss)
    time.sleep(float(os.environ.get("SAMPLE_S", "4")))
print('PEAK footprint_mb=%.0f rss_mb=%.0f' % (peak['fp'], peak['rss']))
