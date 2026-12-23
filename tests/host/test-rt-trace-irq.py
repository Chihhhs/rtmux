#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""scripts/rt-trace-irq.py must report one duration alike from a trace stamped
in 25 MHz time ticks and from one stamped in 1 GHz cycles (cpu_stamp())."""

import os
import subprocess
import sys
import tempfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../..")
QTIME = "RT   init_qtime: cycles_per_sec=25000000 timer_rate=1 intr=0\n"


def report(head, hz):
    start, spans = 1000, (4000, 8000, 40000)  # ns, multiples of both periods
    out = head
    for i, ns in enumerate(spans):
        t0 = start * hz // 10**9 + i * hz // 1000
        t1 = t0 + ns * hz // 10**9
        out += f"tracelogger: buf 0 ev {2 * i} header=0xc05 d={t0},11,42\n"
        out += f"tracelogger: buf 0 ev {2 * i + 1} header=0xc06 d={t1},42,3\n"
    with tempfile.NamedTemporaryFile("w", suffix=".log") as f:
        f.write(out)
        f.flush()
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts/rt-trace-irq.py"), f.name],
            check=True, capture_output=True, text=True).stdout


want = "irq,pid,count,min_ns,p50_ns,p99_ns,max_ns\n11,42,3,4000,8000,40000,40000\n"
cases = {
    "time": report(QTIME + "trace_clock: unit=time rate=25000000\n", 25000000),
    "cycle": report(QTIME + "trace_clock: unit=cycle rate=1000000000\n", 1000000000),
    "no trace_clock line": report(QTIME, 25000000),
}
bad = [k for k, v in cases.items() if v != want]
for k in bad:
    print(f"test-rt-trace-irq: {k}: got\n{cases[k]}wanted\n{want}")
print(f"test-rt-trace-irq: {'FAIL' if bad else 'PASS'}")
sys.exit(1 if bad else 0)
