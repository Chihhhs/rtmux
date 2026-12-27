#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test the arithmetic of summarize.py on numbers worked out by hand."""

import math
import sys

import summarize as s

K = {"metric": "M7"}
CASES = (
    ("p99 of 1..100 is the 99th", s.percentile(range(1, 101), 0.99), 99),
    ("p50 of four is the second", s.percentile([1, 2, 3, 4], 0.5), 2),
    ("p99.9 of 1..1000 is the 999th", s.percentile(range(1, 1001), 0.999), 999),
    ("p99 of one sample", s.percentile([7], 0.99), 7),
    ("relative deviation", s.spread([90, 100, 130]), (100, 0.1, "rel")),
    ("a negative median", s.spread([-90, -100, -130]), (-100, 0.1, "rel")),
    ("zero median: absolute", s.spread([0, 0, 0]), (0, 0, "abs")),
    ("mixed zero: absolute", s.spread([0, 0, 5]), (0, 0, "abs")),
    ("mixed signs around zero", s.spread([-4, 0, 6]), (0, 4, "abs")),
)


def main():
    bad = 0
    for name, got, want in CASES:
        ok = got == want
        bad |= not ok
        print(("ok   " if ok else "FAIL ") + name + ("" if ok else f": {got}"))
    for name, boots in (("zero-median fixture", [[0], [0], [0]]),
                        ("mixed-zero fixture", [[0], [0], [3]]),
                        ("no sample at all", [[], [], []])):
        r = s.reduce_key(K, "interrupts", boots)
        text = [s.show(v) for v in r.values()]
        ok = not any(x.lower() in ("nan", "inf") for x in text) and r["status"] == "ok"
        bad |= not ok
        print(("ok   " if ok else "FAIL ") + name + ("" if ok else f": {r}"))
    for x in (math.nan, math.inf):
        try:
            s.show(x)
            bad = 1
            print(f"FAIL {x} was written")
        except s.Rejected:
            print(f"ok   {x} is refused")
    return int(bad)


if __name__ == "__main__":
    sys.exit(main())
