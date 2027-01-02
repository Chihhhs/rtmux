#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Turn the calibration runs into the cost table of the bound (task K).

usage: calibrate.py --input <raw/K> --output <calib.tsv> [--classes a,b,...]

<raw/K>/plan.tsv names the runs, as matrix.sh writes them. For every cost class
a log holds one line

  CALIB class=<c> kind=<total|increment> includes=<a,b|-> base=<class|->
        sample=<single|block> per=<instructions in one sample>

and then the records of that class, metric CALIB, variant <c>: d1 is the empty
bracket and d3 the whole one, in cycles. A sample that another interrupt hit
has no d3 and does not count.

A cost is (d3 - the smallest d1) / per. A total replaces the instructions that
includes names, an increment is added to the cost of base. A block gives an
average, so its maximum is not that of one instruction; the column sample says so.
The maximum is exact, or rounded up where the decimals do not end: a bound rests on it.

Exit 0 written; 1 a class of --classes, or any class seen, has fewer than
100,000 valid samples under a load or no positive maximum; 2 bad input.
"""

import argparse
import fractions
import importlib.util
import math
import os
import re

import tables as t

_spec = importlib.util.spec_from_file_location("decode_samples", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "../milkv-duo/decode-samples.py"))
ds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ds)

NEEDED = 100_000
OUT = ("class", "load", "n", "min", "median", "p99", "max", "empty", "cost_kind",
       "includes", "base_class", "sample")
HEAD = re.compile(r"^CALIB class=(\S+) kind=(\S+) includes=(\S+) base=(\S+) "
                  r"sample=(\S+) per=(\d+)\s*$", re.M)


def read_log(path):
    try:
        text = ds.read_text(path)
        sets = ds.decode(text, path)
        for _, rec in sets:
            ds.check_sequence(rec, path)
    except (OSError, ds.Invalid) as e:
        raise t.Invalid(str(e)) from e
    if not re.search(r"^RTMux cost-calib: PASS$", text, re.M):
        raise t.Invalid(f"{path}: no cost-calib PASS")
    heads = {}
    for m in HEAD.finditer(text):
        name, kind, inc, base, sample, per = m.groups()
        if (kind not in ("total", "increment") or sample not in ("single", "block") or
                int(per) < 1 or (kind == "increment") != (base != "-") or name in heads):
            raise t.Invalid(f"{path}: bad line: {m.group(0)}")
        heads[name] = (kind, inc, base, sample, int(per))
    names = [h["variant"] for h, _ in sets if h["metric"] == "CALIB"]
    if sorted(names) != sorted(heads) or not heads:
        raise t.Invalid(f"{path}: the CALIB lines and the records name different classes")
    return heads, {h["variant"]: rec for h, rec in sets if h["metric"] == "CALIB"}


def rank(xs, p):
    return xs[max(0, math.ceil(p * len(xs)) - 1)]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--classes", default="", help="classes that have to be there")
    a = ap.parse_args()
    plan = t.read(os.path.join(a.input, "plan.tsv"),
                  ("load", "metric", "applicable", "run", "boots"))
    runs = {(k["run"], k["load"], int(k["boots"])) for k in plan
            if k["metric"] == "CALIB" and k["applicable"] == "yes"}
    if not runs:
        raise t.Invalid(f"{a.input}/plan.tsv has no CALIB run")
    heads, spans, empty = {}, {}, {}
    for run, load, boots in sorted(runs):
        for n in range(1, boots + 1):
            path = os.path.join(a.input, run, f"b{n}", "boot-1.log")
            got, sets = read_log(path)
            for c, h in got.items():
                if heads.setdefault(c, h) != h:
                    raise t.Invalid(f"{path}: class {c} is described in two ways")
                # Every bracket counts for its own cost, also a rejected sample's.
                e = [r[1] for r in sets[c] if r[1] != ds.NONE]
                empty.setdefault((c, load), []).extend(e)
                spans.setdefault((c, load), []).extend(
                    r[4] for r in sets[c] if r[4] != ds.NONE)
    for c, h in heads.items():
        for x in ([] if h[1] == "-" else h[1].split(",")) + ([] if h[2] == "-" else [h[2]]):
            if x not in heads:
                raise t.Invalid(f"class {c} refers to {x}, which was not measured")
    rows, bad = [], []
    for (c, load), xs in sorted(spans.items()):
        kind, inc, base, sample, per = heads[c]
        if not empty[c, load]:
            raise t.Invalid(f"class {c} has no empty bracket under {load}")
        e = min(empty[c, load])
        most = fractions.Fraction(max(xs, default=e) - e, per)
        xs = sorted((x - e) / per for x in xs)
        if len(xs) < NEEDED:
            bad.append(f"{c} has {len(xs)} valid samples under {load}, wanted {NEEDED}")
        elif xs[-1] <= 0:
            bad.append(f"{c} has no positive maximum under {load}")
        else:
            rows.append({"class": c, "load": load, "n": len(xs), "min": xs[0],
                         "median": rank(xs, 0.5), "p99": rank(xs, 0.99), "max": most,
                         "empty": e, "cost_kind": kind, "includes": inc,
                         "base_class": base, "sample": sample})
    bad += [f"{c} was not measured" for c in a.classes.split(",") if c and c not in heads]
    if bad:
        raise t.Failed("; ".join(bad))
    t.write(a.output, OUT, rows)
    print(f"calibrate: {len(heads)} classes, {len(rows)} rows")
    return 0


if __name__ == "__main__":
    t.run(main)
