#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Compare the M1 medians of TX that task J repeats with those of task I.

usage: check-repeat.py freeze --baseline <baseline.tsv> --limits <file>
       check-repeat.py check --limits <file> --repeat <txm.tsv> --output <file>

Both inputs are reports of summarize.py. A repeated median has to be within 5 %
of task I's. Where the median absolute deviation over task I's boots is above
2.5 %, the limit is twice that deviation.

`freeze` computes the limits from task I alone and never overwrites them, so run
it, and commit the file, before TXM is measured. It refuses a report that has
figures of TXM. `check` takes the limits from that file and nothing else.

Exit 0 written, and every median within its limit; 1 a median outside; 2
missing or unsuitable input.
"""

import argparse
import csv
import hashlib
import os
import sys

TESTS = ("basic", "cooperative", "preemptive", "interrupt", "interrupt-preemption",
         "message", "synchronization", "memory")
LIMIT, NOISY = 0.05, 0.025
LIMITS = ("test", "median", "mad", "limit", "image", "baseline_sha256")
RESULT = ("test", "median", "repeated", "change", "limit", "verdict", "image", "repeated_image")


class Invalid(Exception):
    pass


def table(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f, delimiter="\t"))
    except OSError as e:
        raise Invalid(str(e)) from e


def medians(path, rows):
    """{test: row} of the eight M1 medians of TX."""
    out = {}
    for r in rows:
        if [r.get(c) for c in ("config", "load", "metric", "variant", "build", "profile")] != \
                ["TX", "L0", "M1", "count", "plain", "performance"]:
            continue
        if r["status"] != "ok" or r["test"] in out or int(r["boots"]) < 3:
            raise Invalid(f"{path}: TX {r['test']} needs one result of three boots or more")
        if r["mad_p50_kind"] != "rel" or not float(r["p50"]) > 0:
            raise Invalid(f"{path}: TX {r['test']} has no usable median")
        out[r["test"]] = r
    if set(out) != set(TESTS):
        raise Invalid(f"{path}: TX lacks {', '.join(t for t in TESTS if t not in out) or 'nothing'}")
    return out


def write(path, header, rows, mode):
    try:
        with open(path, mode, encoding="utf-8") as f:
            print(*header, sep="\t", file=f)
            for r in rows:
                print(*(r[c] for c in header), sep="\t", file=f)
    except OSError as e:
        raise Invalid(str(e)) from e


def freeze(a):
    if os.path.exists(a.limits):
        raise Invalid(f"{a.limits} exists: the limits are frozen")
    rows = table(a.baseline)
    if any(r.get("config", "").startswith("TXM") for r in rows):
        raise Invalid(f"{a.baseline} has TXM, which is not to be known yet")
    base = medians(a.baseline, rows)
    with open(a.baseline, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    out = []
    for t in TESTS:
        mad = float(base[t]["mad_p50"])
        out.append({"test": t, "median": base[t]["p50"], "mad": base[t]["mad_p50"],
                    "limit": f"{2 * mad if mad > NOISY else LIMIT:.6g}",
                    "image": base[t]["image"], "baseline_sha256": digest})
    write(a.limits, LIMITS, out, "x")
    print(f"check-repeat: {len(out)} limits frozen in {a.limits}")
    return 0


def check(a):
    limits = {r["test"]: r for r in table(a.limits)}
    if set(limits) != set(TESTS):
        raise Invalid(f"{a.limits} is not a file of freeze")
    again, out = medians(a.repeat, table(a.repeat)), []
    for t in TESTS:
        old, new, limit = float(limits[t]["median"]), float(again[t]["p50"]), float(limits[t]["limit"])
        out.append({"test": t, "median": limits[t]["median"], "repeated": again[t]["p50"],
                    "change": f"{new / old - 1:+.6f}", "limit": limits[t]["limit"],
                    "verdict": "pass" if abs(new - old) <= limit * old else "FAIL",
                    "image": limits[t]["image"], "repeated_image": again[t]["image"]})
    write(a.output, RESULT, out, "w")
    bad = [r for r in out if r["verdict"] != "pass"]
    for r in bad:
        print(f"check-repeat: FAIL {r['test']}: {float(r['change']) * 100:+.2f} %, "
              f"limit {float(r['limit']) * 100:.2f} %", file=sys.stderr)
    print(f"check-repeat: {len(out) - len(bad)} of {len(out)} medians within their limits")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("freeze")
    p.add_argument("--baseline", required=True)
    p.add_argument("--limits", required=True)
    p.set_defaults(run=freeze)
    p = sub.add_parser("check")
    p.add_argument("--limits", required=True)
    p.add_argument("--repeat", required=True)
    p.add_argument("--output", required=True)
    p.set_defaults(run=check)
    a = ap.parse_args()
    return a.run(a)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Invalid, KeyError, ValueError) as e:
        print(f"check-repeat: {e!r}" if not isinstance(e, Invalid) else f"check-repeat: {e}",
              file=sys.stderr)
        sys.exit(2)
