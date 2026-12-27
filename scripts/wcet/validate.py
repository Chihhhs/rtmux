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
hash: M2 t1, t2 and t3 with trap, service and wake, M4 with rt, and each lock
class of --irqoff (next to --matrix by default) with its irqoff bound.

Rows of the performance profile are listed and not compared. Exit 0 every maximum
is at or below its bound; 1 one is above; 2 a join that is missing, double, or
between different units.
"""

import argparse
import glob
import os

import tables as t

END = {("M2", "t1"): "trap", ("M2", "t2"): "service", ("M2", "t3"): "wake",
       ("M4", "round-trip"): "rt"}
KEY = ("config", "build", "profile", "load", "path", "endpoint", "lock_class")
OUT = KEY + ("elf_sha256", "unit", "observed", "bound", "bound_over_observed", "verdict")


def observed(a):
    cols = ("config", "load", "metric", "variant", "test", "build", "profile", "status",
            "unit", "max", "elf_sha256")
    rows = [r for r in t.read(a.matrix, cols) if r["status"] == "ok"]
    out, elf = [], {}
    for r in rows:
        elf[r["config"], r["build"], r["load"], r["metric"], r["variant"], r["test"]] = \
            r["elf_sha256"]
        end = END.get((r["metric"], r["test"]))
        if end:
            out.append(dict(r, path=r["variant"], endpoint=end, lock_class="-"))
    classes = {}
    path = a.irqoff or os.path.join(os.path.dirname(a.matrix), "irqoff.tsv")
    wanted = any(r["variant"] == "irqoff" for r in rows)
    if wanted or a.irqoff:
        for r in t.read(path, cols[:7] + ("class", "max")):
            k = tuple(r[c] for c in cols[:7]) + (r["class"],)
            x = classes.setdefault(k, dict(r, path=r["test"], endpoint="irqoff",
                                           lock_class=r["class"], unit="cycle", status="ok"))
            x["max"] = max(t.number(x["max"], "max"), t.number(r["max"], "max"))
            x["elf_sha256"] = elf.get((r["config"], r["build"], r["load"], r["metric"],
                                       r["variant"], r["test"]), "NA")
    return out + list(classes.values())


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--matrix", required=True)
    ap.add_argument("--bounds", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--irqoff")
    a = ap.parse_args()
    files = sorted(glob.glob(a.bounds))
    if not files:
        raise t.Invalid(f"no file matches {a.bounds}")
    limits = {}
    for f in files:
        for r in t.read(f, KEY + ("unit", "bound", "elf_sha256")):
            limits.setdefault(tuple(r[c] for c in KEY), []).append(r)
    rows, broken, above, seen = [], [], [], set()
    for o in observed(a):
        key = tuple(o[c] for c in KEY)
        name = " ".join(key)
        row = {c: o[c] for c in KEY}
        row.update(elf_sha256=o["elf_sha256"], unit=o["unit"], observed=o["max"])
        rows.append(row)
        if o["profile"] != "bounded":
            row["verdict"] = "not compared"
            continue
        if key in seen:
            broken.append(f"{name}: measured twice")
            continue
        seen.add(key)
        got = [b for b in limits.get(key, []) if o["elf_sha256"] in b["elf_sha256"].split(",")]
        if len(got) != 1:
            other = "" if got or key not in limits else ", but for another ELF"
            broken.append(f"{name}: {len(got)} bounds{other}")
            continue
        if got[0]["unit"] != o["unit"]:
            broken.append(f"{name}: {o['unit']} against {got[0]['unit']}")
            continue
        most, bound = t.number(o["max"], name), t.number(got[0]["bound"], name)
        row.update(bound=bound, verdict="pass" if most <= bound else "ABOVE",
                   bound_over_observed=bound / most if most else "n/a")
        if most > bound:
            above.append(f"{name}: {t.show(most)} above {t.show(bound)}")
    if broken:
        raise t.Invalid("; ".join(broken))
    if not rows:
        raise t.Invalid(f"{a.matrix} has nothing to compare")
    t.write(a.output, OUT, rows)
    if above:  # the table keeps the bound that was broken
        raise t.Failed("; ".join(above))
    print(f"validate: {sum(r['verdict'] == 'pass' for r in rows)} maxima within their bounds, "
          f"{sum(r['verdict'] == 'not compared' for r in rows)} not compared")
    return 0


if __name__ == "__main__":
    t.run(main)
