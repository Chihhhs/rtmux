#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Synthetic-input test of the host scripts of tasks A to C: each must pass good
data (exit 0), fail data that misses its gate (1) and refuse incomplete data (2).
No number here is a measurement.
"""

import os
import random
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
results = []


def run(script, *args):
    r = subprocess.run([sys.executable, os.path.join(HERE, script), *args],
                       capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def check(name, got, want, text="", needle=""):
    ok = got == want and needle in text
    results.append(ok)
    print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f": exit {got}, wanted {want}\n{text}"))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


# --- counters-report.py
def counter_log(run_name, fault):
    clintee = 0 if run_name == "noclintee" and fault != "clintee" else 1
    mhint = 0 if run_name == "noprefetch" and fault != "mhint" else 0x104
    miss = 16384 if run_name == "noprefetch" and fault != "sweep" else 900
    out = [f"sxstatus={1 << 17 if clintee else 0:x} clintee={clintee} mhint={mhint:x}",
           "RTMux counter-calib: BEGIN"]
    for n in (100, 10000):
        for k in range(30):
            hit = k == 7  # one sample takes an interrupt
            inst = 2 * n + 1 + (1500 if hit else 0) + (3 if fault == "instret" and k == 9 else 0)
            out.append(f"counter-calib: loop n={n} instret={inst} cycle={2 * n} time={n // 20} "
                       f"irq0={k} irq1={k + hit}")
    out.append(f"counter-calib: ratio cycle={250000000 * (41 if fault == 'ratio' else 40)} time=250000000")
    for _ in range(29 if fault == "rows" else 30):
        out.append(f"counter-calib: sweep bytes=1048576 icmiss=1 dcmiss={miss} intoff=0 cycle=9")
    return "\r\n".join(out + ["RTMux counter-calib: PASS", ""])


def counters(name, want, fault=None, needle=""):
    with tempfile.TemporaryDirectory() as t:
        raw, ev = t + "/ev/raw/A", t + "/ev"
        rows = ["run\tfip_sha256"]
        for i, r in enumerate(("default", "noprefetch", "noclintee")):
            for b in (1, 2, 3):
                write(f"{raw}/{r}/boot-{b}.log", counter_log(r, fault))
            rows.append(f"{raw}/{r}\t{'x' if fault == 'fip' and i else 'f'}")
        write(ev + "/manifest.tsv", "\n".join(rows) + "\n")
        got, text = run("counters-report.py", "--input", raw, "--output", ev)
        check(f"counters {name}", got, want, text, needle)


# --- cache-fit.py: a 32 KiB 4-way (128 sets) D-cache, a 32 KiB 2-way I-cache
def cache_log(rng, fault, boot):
    out = ["RTMux cache-probe: BEGIN"]

    def row(c, sweep, sets, x, alloc, rep, rate):
        miss = max(0, int(10000 * (rate + rng.uniform(0, 0.01))))
        out.append(f"cache-probe: row cache={c} sweep={sweep} sets={sets} x={x} alloc={alloc} "
                   f"rep={rep} accesses=10000 misses={miss}")

    for rep in range(30):
        row("d", "alu", 0, 0, 0, rep, 0)
    for c, ways in (("i", 2), ("d", 4)):
        true_sets = 32768 // 64 // ways
        for alloc in (0, 1):
            for rep in range(29 if fault == "reps" else 30):
                for k in range(12, 19):
                    limit = 32768
                    if fault == "noisy" and c == "d" and rep < 5:
                        limit = 16384
                    if fault == "boots" and c == "d" and boot == 2:
                        limit = 65536
                    row(c, "size", 0, 1 << k, alloc, rep, 0.9 if 1 << k > limit else 0.02)
                for s in (64, 128, 256, 512) if fault != "short" else (64, 128, 256):
                    # n lines s sets apart fall on true_sets/s sets each
                    spread = max(1, true_sets // s)
                    for n in range(1, 10):
                        row(c, "conflict", s, n, alloc, rep, 0.9 if n > ways * spread else 0.02)
    return "\n".join(out + ["RTMux cache-probe: PASS", ""])


def cache(name, want, expect=(), fault=None):
    with tempfile.TemporaryDirectory() as t:
        rng = random.Random(1)
        for b in range(1, 3 if fault == "missing" else 4):
            write(f"{t}/B/R0/boot-{b}.log", cache_log(rng, fault, b))
        got, text = run("cache-fit.py", "--input", t + "/B", "--output", t + "/cache.txt")
        missing = [e for e in expect if e not in text.split()]
        check(f"cache {name}", got, want, text + f"\nmissing: {missing}", "" if not missing else "\0")


# --- check-wiring.py
DTS = """/dts-v1/;
/ { #address-cells = <0x02>; #size-cells = <0x02>; compatible = "cvitek,cv181x";
  gpio@03020000 { compatible = "snps,dw-apb-gpio"; reg = <0x00 0x3020000 0x00 0x1000>;
    #address-cells = <0x01>; #size-cells = <0x00>;
    gpio-controller@0 { compatible = "snps,dw-apb-gpio-port"; reg = <0x00>;
      interrupts = <0x3c 0x04>; }; };
};
"""
COLS = ("header_pin pad bank bit direction mux_register mux_value base plic_irq trigger "
        "idle_voltage document analyzer_channel").split()


def wiring(name, want, needle="", log=True, mux="3", **change):
    rows = []
    for d, pin, bit, reg in (("out", "1", "28", "0x1000"), ("in", "2", "29", "0x1004")):
        r = dict(zip(COLS, (pin, "PAD", "0", bit, d, reg, "0x3", "0x3020000", "60", "rising",
                            "0", "test", pin)))
        if d == "in":
            r.update(change)
        rows.append("\t".join(r[c] for c in COLS))
    with tempfile.TemporaryDirectory() as t:
        write(t + "/v.dts", DTS)
        write(t + "/w.tsv", "\n".join(["\t".join(COLS)] + rows) + "\n")
        if log != "missing":
            write(t + "/raw/C/boot-1.log", "soph# mw.l 0x1000 0x3; md.l 0x1000 1\r\n"
                  f"00001000: 00000003      ....\r\n00001004: 0000000{mux}      ....\r\n")
        got, text = run("check-wiring.py", "--dts", t + "/v.dts", "--wiring", t + "/w.tsv",
                        *([] if log else ["--no-readback"]))
        check(f"wiring {name}", got, want, text, needle)


counters("good", 0)
counters("instret off without an interrupt", 1, "instret", "FAIL instret")
counters("ratio", 1, "ratio", "FAIL cycle/time")
counters("clintee stuck", 1, "clintee", "FAIL clintee noclintee")
counters("prefetch bits stuck", 1, "mhint", "FAIL prefetch")
counters("sweep does not rise", 1, "sweep", "FAIL sweep")
counters("two firmwares", 1, "fip", "FAIL one fip")
counters("rows missing", 2, "rows")
good_i = ("R0.icache_size=32768", "R0.icache_ways=2", "R0.icache_sets=256")
cache("good", 0, good_i + ("R0.dcache_size=32768", "R0.dcache_ways=4", "R0.dcache_sets=128"))
cache("noisy D-cache is unknown", 0, good_i + ("R0.dcache_size=unknown", "R0.dcache_ways=unknown"), "noisy")
cache("boots disagree", 0, good_i + ("R0.dcache_size=unknown",), "boots")
cache("set counts stop at the true one", 0, ("R0.icache_ways=unknown", "R0.dcache_ways=4"), "short")
cache("boot missing", 2, (), "missing")
cache("repetition missing", 2, (), "reps")
wiring("good", 0)
wiring("no readback log", 2, "No such file", log="missing")
wiring("preview", 2, "not checked", log=False)
wiring("same bit", 1, "same bit", bit="28")
wiring("wrong irq", 1, "DTB says 60", plic_irq="61")
wiring("wrong mux", 1, "reads 0x4", mux="4")
wiring("console pin", 1, "console", header_pin="17")
wiring("empty column", 2, "no document", document="")
print(f"analysis-test: {'PASS' if all(results) else 'FAIL'} ({sum(results)}/{len(results)})")
sys.exit(0 if all(results) else 1)
