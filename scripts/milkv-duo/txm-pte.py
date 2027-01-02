#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Write the page-table entries of TXM from a txm-context log (task J).

usage: txm-pte.py --input <boot log> --output <txm-pte.tsv> [--virt]

The mode prints a PTE line for each mapping of each root, neighbours joined:
root 0 is the resident's, the others belong to a module each. Every line has to
keep these rules, or nothing is written:

  - V, A and D are set, W comes with R, and nothing is writable and executable
  - memory is mapped at its own address, a device there or at the alias that the
    resident uses (+0x2000000000)
  - the T-Head type is that of the physical range, as cpu_pte_attr() has it in
    RTMux: cacheable, bufferable, shareable memory from 0x80000000 on, strongly
    ordered and shareable devices below. --virt is for a log of QEMU, which has
    no such bits: they have to be 0
  - no two mappings of a root overlap, and a global one is in every root
  - a user page belongs to one root alone, except for global ones
  - a user page is in the 2 MiB window of its root's module, window n - 1 for root n,
    and not global: text, read-only data, or data and stacks. Outside there is one
    alone, the page of _txm_module_manager_user_mode_entry: 4 KiB that user mode can
    execute and neither read nor write, where resident.ld puts it, right after the
    resident's text and before its data. The resident's root has no other

Exit 0 written; 1 a mapping breaks a rule; 2 the log is not of a passed
txm-context run of TXM, or holds a PTE line that cannot be read.
"""

import argparse
import re
import sys

COLUMNS = ("root", "va", "pa", "size", "level", "flags", "attribute", "type")
LINE = re.compile(r"PTE\t(\d+)\t0x([0-9a-f]+)\t0x([0-9a-f]+)\t0x([0-9a-f]+)\t([012])\t"
                  r"([V-][R-][W-][X-][U-][G-][A-][D-])\t0x([0-9a-f]+)")
DRAM, ALIAS = 0x80000000, 0x2000000000
# Of the ThreadX example: the image of the resident ends before the module windows
# begin (resident.ld), TXM_MODULES_START, _COUNT and TXM_MODULE_WINDOW_SIZE.
RESIDENT, MODULES, COUNT, WINDOW = 0x80200000, 0x84000000, 2, 0x200000
# PTE bits 63 to 59, as the log has them: SO, C, B, SH, Sec.
TYPES = {"memory": 0b01110, "device": 0b10010}


class Invalid(Exception):
    pass


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            text = f.read().replace("\r", "")
    except OSError as e:
        raise Invalid(str(e)) from e
    if re.findall(r"^image: config=(\S+)", text, re.M) != ["TXM"]:
        raise Invalid(f"{path}: not a boot of TXM")
    if re.findall(r"^ThreadX txm-context: (BEGIN|PASS|FAIL)\b", text, re.M) != ["BEGIN", "PASS"]:
        raise Invalid(f"{path}: txm-context did not run once and pass")
    return mappings(path, text)


def mappings(path, text):
    """The PTE lines of a part of a log."""
    rows = []
    for line in re.findall(r"^PTE.*", text, re.M):
        m = LINE.fullmatch(line)
        if not m:
            raise Invalid(f"{path}: cannot read {line!r}")
        root, va, pa, size, level, flags, attr = m.groups()
        rows.append({"root": int(root), "va": int(va, 16), "pa": int(pa, 16),
                     "size": int(size, 16), "level": int(level), "flags": flags,
                     "attribute": int(attr, 16),
                     "type": "memory" if int(pa, 16) >= DRAM else "device"})
    roots = {r["root"] for r in rows}
    if len(roots) < 2 or roots != set(range(len(roots))):
        raise Invalid(f"{path}: mappings of the roots {sorted(roots)}")
    return rows


def overlap(a, b):
    return a["va"] < b["va"] + b["size"] and b["va"] < a["va"] + a["size"]


def is_user_entry(r, rows):
    """Whether r lies as resident.ld puts the page of the user mode entry."""
    if r["flags"] != "V--XUGAD" or r["level"] or r["size"] != 4096:
        return False
    at = {s["va"]: s for s in rows if s["root"] == r["root"]}
    va = RESIDENT
    while va < r["va"] and va in at and at[va]["flags"] == "VR-X-GAD":
        va += at[va]["size"]
    after = at.get(r["va"] + r["size"])
    return va == r["va"] and va > RESIDENT and after is not None and \
        after["flags"] in ("VR---GAD", "VRW--GAD")


def user_problem(r, rows, given, entry):
    """What is wrong with a user page, or None. given, entry: see problems()."""
    if is_user_entry(r, rows) and entry in (None, r["va"]):
        return None
    window = MODULES + (r["root"] - 1) * WINDOW
    if 1 <= r["root"] <= COUNT:
        if window <= r["va"] and r["va"] + r["size"] <= window + WINDOW and \
                r["flags"] in ("VR-XU-AD", "VR--U-AD", "VRW-U-AD"):
            return None
        if r["level"] == 0 and r["size"] == 4096 and r["flags"] in given.get(r["va"], ()):
            return None
    return "is a user page that no module may have"


def problems(rows, virt, given={}, entry=None):
    """What breaks a rule, as (mapping, why). given: {address: flags} of the single pages
    that the resident gave to the module beside its window. entry: the address of the
    user mode entry from the resident's ELF file, where the caller has it."""
    for r in rows:
        f, page = r["flags"], 4096 << 9 * r["level"]
        if not r["size"] or (r["va"] | r["pa"] | r["size"]) % page:
            yield r, "is not made of whole pages"
        if not {"V", "A", "D"} <= set(f) or ("W" in f and "R" not in f):
            yield r, "lacks a flag"
        if {"W", "X"} <= set(f):
            yield r, "is writable and executable"
        if r["va"] != r["pa"] and (r["type"] == "memory" or r["va"] != r["pa"] + ALIAS):
            yield r, "is at another address"
        why = "U" in f and user_problem(r, rows, given, entry)
        if why:
            yield r, why
        want = 0 if virt else TYPES[r["type"]]
        if r["attribute"] != want:
            yield r, f"has the attribute {r['attribute']:#x}, {r['type']} needs {want:#x}"
    what = {n: {tuple(r.values())[1:] for r in rows if r["root"] == n} for n in
            {r["root"] for r in rows}}
    for i, r in enumerate(rows):
        if "G" in r["flags"] and any(tuple(r.values())[1:] not in x for x in what.values()):
            yield r, "is global and not in every root"
        for s in rows[:i]:
            if r["root"] == s["root"] and overlap(r, s):
                yield r, f"overlaps {s['va']:#x}"
            if r["root"] != s["root"] and overlap(r, s) and "U" in r["flags"] and \
                    "U" in s["flags"] and "G" not in r["flags"]:
                yield r, f"is a user page of root {s['root']} too"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--virt", action="store_true")
    a = ap.parse_args()
    rows = read(a.input)
    bad = [f"root {r['root']} {r['va']:#x} {r['flags']} {why}" for r, why in problems(rows, a.virt)]
    for b in bad:
        print(f"txm-pte: FAIL {b}", file=sys.stderr)
    if bad:
        return 1
    with open(a.output, "w", encoding="utf-8") as f:
        print(*COLUMNS, sep="\t", file=f)
        for r in rows:
            print(*(f"{r[c]:#x}" if c in ("va", "pa", "size", "attribute") else r[c]
                    for c in COLUMNS), sep="\t", file=f)
    print(f"txm-pte: {len(rows)} mappings of {len({r['root'] for r in rows})} roots")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Invalid as e:
        print(f"txm-pte: {e}", file=sys.stderr)
        sys.exit(2)
