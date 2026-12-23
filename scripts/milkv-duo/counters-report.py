#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Judge task A from the boot logs of counter-calib.

usage: counters-report.py --input <raw/A> --output <evidence dir>
                          [--elf <counter-calib>] [--objdump <cmd>] [--boots 3]

<raw/A> holds default/, noprefetch/ and noclintee/, each written by run.sh.
Writes <raw/A>/counters.tsv and <evidence dir>/counters.txt. Exit 0 when every
check holds, 1 when one does not, 2 when the input is incomplete.

The event-rise checks for I-cache misses, D-cache misses and event 0x24 belong
to task C's gate and are not made here.
"""

import argparse
import csv
import glob
import os
import re
import statistics
import subprocess
import sys

RUNS = ("default", "noprefetch", "noclintee")
SAMPLES = 30
IPLD, DPLD = 1 << 8, 1 << 2


class Incomplete(Exception):
    pass


def fields(line):
    return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", line)}


def read_boot(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read().replace("\r", "")
    if not re.search(r"^RTMux counter-calib: PASS$", text, re.M):
        raise Incomplete(f"{path}: no counter-calib PASS")
    b = {"path": path, "loop": [], "ratio": [], "sweep": []}
    for kind, rest in re.findall(r"^counter-calib: (loop|ratio|sweep) (.*)$", text, re.M):
        b[kind].append(fields(rest))
    m = re.search(r"^sxstatus=(\w+) clintee=([01]) mhint=(\w+)$", text, re.M)
    if not m or m.group(3) == "unknown":
        raise Incomplete(f"{path}: no sxstatus line with an mhint")
    b["clintee"], b["mhint"] = int(m.group(2)), int(m.group(3), 16)
    for n in (100, 10000):
        got = sum(r["n"] == n for r in b["loop"])
        if got != SAMPLES:
            raise Incomplete(f"{path}: {got} loop samples at n={n}, wanted {SAMPLES}")
    if len(b["ratio"]) != 1 or len(b["sweep"]) != SAMPLES:
        raise Incomplete(f"{path}: ratio or sweep rows missing")
    return b


def fip_hashes(evidence, dirs):
    """fip.bin hash of each run directory, from the manifest of run.sh."""
    path = os.path.join(evidence, "manifest.tsv")
    if not os.path.exists(path):
        raise Incomplete(f"no {path}")
    want = {os.path.realpath(d): None for d in dirs}
    with open(path, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            d = os.path.realpath(r["run"])
            if d in want:
                want[d] = r["fip_sha256"]
    if not all(want.values()):
        raise Incomplete("the manifest lacks a fip.bin hash for a run directory")
    return set(want.values())


def judge(runs, hashes):
    """List of (check, holds, detail), and the overhead b."""
    checks = []
    loops = [r for bs in runs.values() for b in bs for r in b["loop"]]
    clean = [r for r in loops if r["irq0"] == r["irq1"]]
    over = {r["instret"] - 2 * r["n"] for r in clean}
    # b is the one constant every uninterrupted sample shares, at both sizes.
    b = min(over) if over else None
    for n in (100, 10000):
        rows = [r for r in loops if r["n"] == n]
        exact = [r for r in rows if r["irq0"] == r["irq1"] and r["instret"] == 2 * n + (b or 0)]
        odd = [r for r in rows if r["irq0"] == r["irq1"] and r["instret"] != 2 * n + (b or 0)]
        checks.append((f"instret n={n}", b is not None and bool(exact) and not odd,
                       f"{len(exact)} exact, {len(odd)} off with no interrupt, b={b}"))
    ratios = [r["cycle"] / r["time"] for bs in runs.values() for x in bs for r in x["ratio"]]
    checks.append(("cycle/time", all(39.6 <= r <= 40.4 for r in ratios),
                   f"{min(ratios):.4f} to {max(ratios):.4f}, wanted 39.6 to 40.4"))
    checks.append(("clintee default", all(x["clintee"] == 1 for x in runs["default"]), "wanted 1"))
    checks.append(("clintee noclintee", all(x["clintee"] == 0 for x in runs["noclintee"]), "wanted 0"))
    checks.append(("prefetch bits", all(not x["mhint"] & (IPLD | DPLD) for x in runs["noprefetch"]),
                   "mhint " + ",".join(f"{x['mhint']:x}" for x in runs["noprefetch"])))
    med = {k: statistics.median(r["dcmiss"] for x in runs[k] for r in x["sweep"])
           for k in ("default", "noprefetch")}
    checks.append(("sweep D-cache misses rise", med["noprefetch"] > med["default"],
                   f"median {med['default']} to {med['noprefetch']}"))
    checks.append(("one fip.bin", len(hashes) == 1, f"{len(hashes)} hash(es)"))
    return checks, b, ratios


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--elf")
    ap.add_argument("--objdump", default="llvm-objdump")
    ap.add_argument("--boots", type=int, default=3)
    args = ap.parse_args()
    try:
        runs, dirs = {}, []
        for k in RUNS:
            d = os.path.join(args.input, k)
            logs = sorted(glob.glob(os.path.join(d, "boot-*.log")))
            if len(logs) != args.boots:
                raise Incomplete(f"{d}: {len(logs)} boots, wanted {args.boots}")
            runs[k] = [read_boot(p) for p in logs]
            dirs.append(d)
        hashes = fip_hashes(args.output, dirs)
        dis = ""
        if args.elf:
            dis = subprocess.run([args.objdump, "-d", "--disassemble-symbols=counter_loop", args.elf],
                                 check=True, capture_output=True, text=True).stdout
    except (Incomplete, OSError, subprocess.CalledProcessError, KeyError) as e:
        print(f"counters-report: {e}", file=sys.stderr)
        return 2

    checks, b, ratios = judge(runs, hashes)
    keys = ["n", "instret", "cycle", "time", "irq0", "irq1", "bytes", "icmiss", "dcmiss", "intoff"]
    with open(os.path.join(args.input, "counters.tsv"), "w") as f:
        print("run", "boot", "row", *keys, sep="\t", file=f)
        for k, bs in runs.items():
            for i, x in enumerate(bs, 1):
                for row in ("loop", "ratio", "sweep"):
                    for r in x[row]:
                        print(k, i, row, *(r.get(c, "NA") for c in keys), sep="\t", file=f)
    ok = all(c[1] for c in checks)
    with open(os.path.join(args.output, "counters.txt"), "w") as f:
        print(f"overhead_b={b}", file=f)
        print(f"cycle_hz={round(statistics.median(ratios) * 25000000)}", file=f)
        for name, holds, detail in checks:
            line = f"{'ok' if holds else 'FAIL'} {name}: {detail}"
            print(line, file=f)
            print(line)
        print(f"result={'PASS' if ok else 'FAIL'}", file=f)
        if dis:
            print("\n" + dis, file=f)
    print(f"counters-report: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
