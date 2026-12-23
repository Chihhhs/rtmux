#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Fit the cache shape from the cache-probe boots (task B).

usage: cache-fit.py --input <raw/B> --output <cache.txt>

<raw/B>/<config>/boot-*.log hold rows of the form
  cache-probe: row cache=<i|d> sweep=<size|conflict|alu> sets=<n> x=<n>
               alloc=<0|1> rep=<n> accesses=<n> misses=<n>
x is the working set in bytes for a size sweep and the number of conflicting
lines for a conflict sweep; sets is the candidate set count, 0 when it does not
apply. ALU rows are the controls: no memory access, so their rate is noise.

A transition is the first step whose miss rate is at least twice the previous
and at least the threshold higher. The threshold is 0.10, or twice the range of
the controls when that range is above 0.05. The value before it is the capacity
or the associativity. A field is written only when it is a power of two that at
least 27 of 30 repetitions agree on, in each boot and for both allocations;
otherwise it is `unknown`, and the bound counts every access as a miss.

Exit 0 written, 2 incomplete input.
"""

import argparse
import collections
import glob
import os
import re
import sys

ROW = re.compile(
    r"^cache-probe: row cache=([id]) sweep=(size|conflict|alu) sets=(\d+) x=(\d+) "
    r"alloc=([01]) rep=(\d+) accesses=(\d+) misses=(\d+)\s*$", re.M)
LINE, BOOTS, REPS, AGREE = 64, 3, 30, 27


class Incomplete(Exception):
    pass


def power2(n):
    return n > 0 and n & (n - 1) == 0


def transition(points, thr):
    """x before the first jump of [(x, rate)], or None."""
    points = sorted(points)
    for (x0, r0), (_, r1) in zip(points, points[1:]):
        if r1 >= 2 * r0 and r1 - r0 >= thr:
            return x0
    return None


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read().replace("\r", "")
    if not re.search(r"^(RTMux|ThreadX) cache-probe: PASS$", text, re.M):
        raise Incomplete(f"{path}: no cache-probe PASS")
    # sweeps[cache, sweep, sets, alloc][rep] = [(x, rate)]
    sweeps = collections.defaultdict(lambda: collections.defaultdict(list))
    alu = []
    for c, sweep, sets, x, alloc, rep, acc, miss in ROW.findall(text):
        rate = int(miss) / int(acc)
        if sweep == "alu":
            alu.append(rate)
        else:
            sweeps[c, sweep, int(sets), int(alloc)][int(rep)].append((int(x), rate))
    if not alu or not sweeps:
        raise Incomplete(f"{path}: no control or sweep rows")
    for key, reps in sweeps.items():
        if len(reps) != REPS or len({len(p) for p in reps.values()}) != 1:
            raise Incomplete(f"{path}: {key} has {len(reps)} repetitions or uneven ones")
    return sweeps, alu


def agreed(boots, cache, sweep, sets, thr):
    """The value every boot and both allocations agree on, or None."""
    values = set()
    for sweeps in boots:
        for alloc in (0, 1):
            reps = sweeps.get((cache, sweep, sets, alloc))
            if not reps:
                return None
            v, n = collections.Counter(transition(p, thr) for p in reps.values()).most_common(1)[0]
            if v is None or n < AGREE or not power2(v):
                return None
            values.add(v)
    return values.pop() if len(values) == 1 else None


def fit(boots, thr):
    out = {}
    for c in "id":
        size = agreed(boots, c, "size", 0, thr)
        ways = nsets = None
        if size:
            # Lines s sets apart spread over several sets when s is below the
            # true count, and then ways * s still gives the capacity. Above it
            # the product exceeds the capacity, so the largest match is it,
            # provided a candidate beyond it, or a direct-mapped cache of this
            # size, rules out a larger one.
            cand = sorted({k[2] for b in boots for k in b if k[0] == c and k[1] == "conflict"})
            for s in reversed(cand):
                w = agreed(boots, c, "conflict", s, thr)
                if w and w * s * LINE == size:
                    if s != cand[-1] or w == 1:
                        ways, nsets = w, s
                    break
        for key, v in (("size", size), ("ways", ways), ("sets", nsets)):
            out[f"{c}cache_{key}"] = v if v else "unknown"
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    try:
        dirs = sorted(d for d in glob.glob(os.path.join(args.input, "*")) if os.path.isdir(d))
        if not dirs:
            raise Incomplete(f"no run directory in {args.input}")
        lines = [f"line_bytes={LINE}"]
        for d in dirs:
            logs = sorted(glob.glob(os.path.join(d, "boot-*.log")))
            if len(logs) != BOOTS:
                raise Incomplete(f"{d}: {len(logs)} boots, wanted {BOOTS}")
            data = [read(p) for p in logs]
            alu = [r for _, a in data for r in a]
            span = max(alu) - min(alu)
            thr = 2 * span if span > 0.05 else 0.10
            name = os.path.basename(d)
            lines.append(f"{name}.threshold={thr:.4f}")
            lines += [f"{name}.{k}={v}" for k, v in fit([s for s, _ in data], thr).items()]
    except (Incomplete, OSError, ZeroDivisionError) as e:
        print(f"cache-fit: {e}", file=sys.stderr)
        return 2
    with open(args.output, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
