#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Show what is behind each cost of a calibration run, and check its conditions (task K).

usage: calib-report.py <boot log of cost-calib>...

calibrate.py reduces a class to one row. This prints every variant of it (each
instruction, each register, data and code), in cycles and with the same empty bracket,
and then the conditions that the samples rest on. The logs have to be of one load.

Exit 0: every condition holds; 1: one does not, or a class has no samples and the log
does not name it as missing; 2: bad input, as a log with --no-hpm or --no-instret.
"""

import re
import sys

import calibrate as c
import tables as t

# Of docs/wcet/cost-calib.md, what U-mode measures.
CLASSES = ("alu", "load", "store", "mul", "div", "amo", "lrsc", "fence-block", "fence:fence",
           "branch", "csr:cycle", "csr:time", "csr:fcsr", "mmio:gpio", "miss", "wb", "walk")
PREFETCH = 1 << 8 | 1 << 2  # IPLD and DPLD of MHINT, as in counters-report.py
STOPPED = 1 << 13 | 1 << 11 | 1 << 10  # PMDM, PMDS, PMDU: no counter runs in that mode
RATIO = (39.6, 40.4)        # cycle to time, the gate of task A


def fields(line):
    return dict(x.split("=", 1) for x in line.split() if "=" in x)


def lines(text, kind):
    return [fields(x) for x in re.findall(rf"^cost-calib: {kind} (.*)$", text, re.M)]


def conditions(path, text, heads):
    """(what, whether it holds, the figures) of one log"""
    m = re.search(r"^sxstatus=([0-9a-f]+) clintee=[01] mhint=(\w+)$", text, re.M)
    yield ("the counters run in every mode", bool(m) and not int(m[1], 16) & STOPPED,
           f"sxstatus={m[1]}" if m else "no sxstatus line")
    m = None if m and m[2] == "unknown" else m
    yield ("prefetch is off", bool(m) and not int(m[2], 16) & PREFETCH,
           f"mhint={m[2]}" if m else "no mhint line")
    for r in lines(text, "clock"):
        x = int(r["cycle"]) / int(r["time"])
        yield "cycle/time is that of 1 GHz", RATIO[0] <= x <= RATIO[1], f"{x:.3f}"
    found = lines(text, "lrsc")
    yield ("every SC after its LR succeeded, when no interrupt came between",
           len(found) == 2 and all(r["failed"] == "0" and int(r["pairs"]) for r in found),
           ", ".join(f"{r['width']}: {r['failed']} of {r['pairs']}" for r in found))
    walk = re.findall(r"^cost-calib: walk .*verdict=(\S+)$", text, re.M)
    yield ("every walk missed the cache three times", walk == ["cached_walk_all_missed"],
           ",".join(walk) or "no walk line")
    missing = {r["class"] for r in lines(text, "missing") if r.get("owner") == "user"}
    lost = [x for x in CLASSES if x not in heads and x not in missing]
    yield "every class has samples or is named as missing", not lost, ",".join(lost) or "-"
    yield "no class of U-mode is missing", not missing, ",".join(sorted(missing)) or "-"
    print(f"{path}: missing, of others: " + " ".join(
        f"{r['class']}({r.get('owner')})" for r in lines(text, "missing")
        if r.get("owner") != "user"))


def sustained(path, text, most):
    """Do the largest costs cover misses that follow each other without a pause?

    A step of the chase is a load, a move, an add and a branch, and a store in the dirty
    one; the fourth alu is for the call around the 4096 steps.
    """
    found = lines(text, "sustained")
    if len(found) != 1 or not {"alu", "load", "store", "miss", "wb"} <= set(most):
        yield "the sustained misses were measured", False, f"{len(found)} lines"
        return
    clean, dirty = (int(found[0][k]) / int(found[0]["steps"]) for k in ("clean", "dirty"))
    for what, x, limit in (
            ("load and miss cover", clean, most["load"] + most["miss"] + 4 * most["alu"]),
            ("wb covers", dirty - clean, most["wb"] + most["store"])):
        yield f"{what} misses without a pause", x <= limit, f"{x:.1f} of {limit:.1f} cycles"


def main():
    if len(sys.argv) < 2 or sys.argv[1].startswith("-"):
        raise t.Invalid("usage: calib-report.py <boot log>...")
    heads, sets, names, checks, texts = {}, {}, {}, [], {}
    for path in sys.argv[1:]:
        text = c.ds.read_text(path)
        if re.search(r"^UNVERIFIED class=", text, re.M):
            raise t.Invalid(f"{path}: a functional test, its figures are no costs")
        got, recs = c.read_log(path)
        texts[path] = text
        for k, h in got.items():
            if heads.setdefault(k, h) != h:
                raise t.Invalid(f"{path}: class {k} is described in two ways")
            sets.setdefault(k, []).extend(recs[k])
        for r in lines(text, "variant"):
            if names.setdefault((r["class"], int(r["id"])), r["name"]) != r["name"]:
                raise t.Invalid(f"{path}: variant {r['id']} of {r['class']} has two names")
        checks += [(path, *x) for x in conditions(path, text, got)]
    print("# derived costs, (d3 - smallest d1 of the class) / per. max is the largest one seen: "
          "a calibration value, no proven upper bound")
    print("# miss, wb and walk are increments; a block is an average of its instructions")
    print("class", "variant", "sample", "n", "min", "median", "p99", "max", "cache_misses", sep="\t")
    top = {}
    for k, recs in sets.items():
        per = heads[k][4]
        empty = min((r[1] for r in recs if r[1] != c.ds.NONE), default=0)
        for v in sorted({r[2] for r in recs}):
            mine = [r for r in recs if r[2] == v and r[4] != c.ds.NONE]
            xs = sorted((r[4] - empty) / per for r in mine)
            seen = sorted({r[3] for r in mine} - {c.ds.NONE})
            if not xs:
                continue
            top[k, v] = xs[-1]
            print(k, names.get((k, v), v), heads[k][3], len(xs), *(t.show(x) for x in (
                xs[0], c.rank(xs, 0.5), c.rank(xs, 0.99), xs[-1])),
                f"{seen[0]}..{seen[-1]}" if seen else "-", sep="\t")
    for (k, v), x in top.items():
        if x <= 0:
            checks.append(("all logs", "every variant costs something", False,
                           f"{k} {names.get((k, v), v)}"))
    most = {k: max(x for (j, _), x in top.items() if j == k) for k, _ in top}
    checks += [(path, *x) for path, text in texts.items() for x in sustained(path, text, most)]
    for path, what, ok, figures in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {path}: {what} ({figures})")
    return 0 if all(x[2] for x in checks) else 1


if __name__ == "__main__":
    t.run(main)
