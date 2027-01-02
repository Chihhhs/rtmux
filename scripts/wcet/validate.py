#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Compare every observed maximum with its bound (task V).

usage: validate.py --matrix bounded.tsv --bounds 'bounds-*.tsv' --output v.tsv
                   [--irqoff irqoff.tsv]

--matrix is what summarize.py writes and --bounds what ipath.py writes. They are
joined on configuration, build, profile, load, path, endpoint, lock class and ELF
hash. The two sides name a path in their own way:

  measured (metric, variant, test)        bound (path, endpoint)
  M2, ist or chan, t1 / t2 / t3           ist or chan, trap / service / wake
  M4, ipc, round-trip                     M4, rt
  M6, irqoff, ist or chan: each class     irqoff, irqoff with the class
    of --irqoff (next to --matrix)

A lock class is a number in a measurement, that of enum lock_class in the measured
kernel, and a name in a bound. Its row has both (lock_number), and the ELF hash
says that they are of the same kernel.

Every maximum gets one row with a verdict:
  pass, ABOVE     compared with a complete bound
  incomplete      ipath.py has only <endpoint>-part or <endpoint>-none, which
                  bounds nothing, so nothing is compared; the column why repeats
                  what is missing
  missing, double, another ELF, another unit
                  the join failed
  not compared    a row of the performance profile
One row does not keep the others from being compared, and --output is written in
every case. Only exit 0 means that the maxima are validated.

Exit 0 every maximum is at or below a complete bound; 1 one is above or has no
complete bound; 2 a join that failed, or input that cannot be read.
"""

import argparse
import glob
import os

import tables as t

# (metric, variant) of a measurement -> path of a bound
PATH = {("M2", "ist"): "ist", ("M2", "chan"): "chan", ("M4", "ipc"): "M4"}
END = {("M2", "t1"): "trap", ("M2", "t2"): "service", ("M2", "t3"): "wake",
       ("M4", "round-trip"): "rt"}
IRQOFF = ("ist", "chan")  # the runs of M2 that metric M6 reads its windows from
KEY = ("config", "build", "profile", "load", "path", "endpoint", "lock_class")
OUT = ("metric", "variant", "test") + KEY + (
    "elf_sha256", "unit", "observed", "bound", "bound_over_observed", "verdict", "why")
UNFINISHED = ("-part", "-none")  # of an endpoint without a complete bound
BROKEN = ("missing", "double", "another ELF", "another unit")


def observed(a):
    """The maxima that have a bound, with the path and the endpoint of that bound."""
    cols = ("config", "load", "metric", "variant", "test", "build", "profile", "status",
            "unit", "max", "elf_sha256")
    rows = [r for r in t.read(a.matrix, cols) if r["status"] == "ok"]
    out, elf = [], {}
    for r in rows:
        elf[r["config"], r["build"], r["profile"], r["load"], r["metric"], r["variant"],
            r["test"]] = r["elf_sha256"]
        end = END.get((r["metric"], r["test"]))
        if end and not r["config"].startswith("TX"):  # ThreadX stays a measured reference
            path = PATH.get((r["metric"], r["variant"]))
            if not path:
                raise t.Invalid(f"{a.matrix}: no path for {r['metric']} {r['variant']}")
            out.append(dict(r, path=path, endpoint=end, lock_class="-"))
    classes = {}
    path = a.irqoff or os.path.join(os.path.dirname(a.matrix), "irqoff.tsv")
    wanted = any(r["variant"] == "irqoff" for r in rows)
    if wanted or a.irqoff:
        for r in t.read(path, cols[:7] + ("class", "max")):
            if r["metric"] != "M6" or r["test"] not in IRQOFF or not r["class"].isdecimal():
                raise t.Invalid(f"{path}: not a window of M6 with the number of its class: "
                                f"{r['metric']} {r['test']} {r['class']!r}")
            k = tuple(r[c] for c in cols[:7]) + (r["class"],)
            x = classes.setdefault(k, dict(r, path="irqoff", endpoint="irqoff",
                                           lock_class=r["class"], unit="cycle", status="ok"))
            x["max"] = max(t.exact(x["max"], "max"), t.exact(r["max"], "max"))
            x["elf_sha256"] = elf.get((r["config"], r["build"], r["profile"], r["load"],
                                       r["metric"], r["variant"], r["test"]), "NA")
    return out + list(classes.values())


def bounds(pattern):
    """{key, a lock class as its number: [row]}, endpoints without their suffix."""
    files = sorted(glob.glob(pattern))
    if not files:
        raise t.Invalid(f"no file matches {pattern}")
    out = {}
    for f in files:
        for r in t.read(f, KEY + ("lock_number", "unit", "bound", "elf_sha256"), ("reason",)):
            end = r["endpoint"]
            for x in UNFINISHED:
                end = end.removesuffix(x)
            r["complete"] = end == r["endpoint"]
            if end == "irqoff" and r["lock_class"] != "RAW" and not r["lock_number"].isdecimal():
                raise t.Invalid(f"{f}: lock class {r['lock_class']} has no number")
            lock = r["lock_number"] if r["lock_number"].isdecimal() else r["lock_class"]
            key = tuple({**r, "endpoint": end, "lock_class": lock}[c] for c in KEY)
            out.setdefault(key, []).append(r)
    return out


def compare(o, limits):
    """What the table says about one observed maximum."""
    name = " ".join(o[c] for c in OUT[:3] + KEY if o[c] != "-")
    if o["profile"] != "bounded":
        return {"verdict": "not compared"}
    every = limits.get(tuple(o[c] for c in KEY), [])
    got = [b for b in every if o["elf_sha256"] in b["elf_sha256"].split(",")]
    if not got:
        return {"verdict": "another ELF" if every else "missing"}
    b = got[0]
    row = {"lock_class": b["lock_class"], "used": b}
    if len(got) > 1:
        return dict(row, verdict="double")
    if b["unit"] != o["unit"]:
        return dict(row, verdict="another unit", why=f"{o['unit']} against {b['unit']}")
    if not b["complete"]:
        return dict(row, verdict="incomplete", why=f"{b['endpoint']}: {b['reason']}")
    most, bound = t.exact(o["max"], name), t.exact(b["bound"], name)
    return dict(row, bound=bound, verdict="pass" if most <= bound else "ABOVE",
                bound_over_observed=float(bound / most) if most else "n/a")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--matrix", required=True)
    ap.add_argument("--bounds", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--irqoff")
    a = ap.parse_args()
    limits = bounds(a.bounds)
    rows, seen, said, used = [], set(), {}, set()
    for o in observed(a):
        row = {c: o[c] for c in OUT[:3] + KEY}
        row.update(elf_sha256=o["elf_sha256"], unit=o["unit"], observed=o["max"])
        key = tuple(row.values())[:len(OUT[:3] + KEY)]
        row.update({"verdict": "double", "why": "measured twice"} if key in seen
                   else compare(o, limits))
        seen.add(key)
        used.add(id(row.pop("used", None)))
        rows.append(row)
        said.setdefault(row["verdict"], []).append(" ".join(
            str(row[c]) for c in OUT[:3] + ("config", "load", "lock_class") if row[c] != "-") + (
                f" ({t.show(row['observed'])} above {t.show(row['bound'])})"
                if row["verdict"] == "ABOVE" else ""))
    if not rows:
        raise t.Invalid(f"{a.matrix} has nothing to compare")
    t.write(a.output, OUT, rows)  # also when one fails: it keeps the bound that was broken
    n = {v: len(x) for v, x in said.items()}
    print(f"validate: {n.get('pass', 0)} maxima within their bounds, "
          f"{n.get('not compared', 0)} not compared, {n.get('incomplete', 0)} without a "
          f"complete bound")
    idle = [b for bs in limits.values() for b in bs if b["complete"] and id(b) not in used]
    if idle:
        print(f"validate: {len(idle)} bounds that nothing was measured for: " + ", ".join(
            sorted({" ".join(b[c] for c in ("load", "path", "endpoint", "lock_class")
                             if b[c] != "-") for b in idle})))
    bad = "; ".join(f"{v}: {', '.join(said[v])}" for v in ("ABOVE", *BROKEN, "incomplete")
                    if v in said)
    if any(v in said for v in BROKEN):
        raise t.Invalid(bad)
    if bad:
        raise t.Failed(bad)
    return 0


if __name__ == "__main__":
    t.run(main)
