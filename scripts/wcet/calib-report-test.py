#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test calib-report.py on logs with made-up numbers, in the format of cost-calib.c."""

import base64
import binascii
import os
import re
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
NONE = 2 ** 32 - 1
N = 200
failed = 0

with open(f"{HERE}/../../tests/userland/rt-latency/cost-calib.c", encoding="utf-8") as src:
    SOURCE = src.read()
# The classes and their rules, from the fixture itself.
RULES = {"BLOCK_RULE": "kind=total includes=- base=- sample=block per=1000",
         "SINGLE_RULE": "kind=total includes=- base=- sample=single per=1"}
CLASSES = {name: RULES.get(rule, rule.strip('"')) for name, rule in re.findall(
    r'\[C[A-Z_]+\] = \{"([^"]+)",\s*(BLOCK_RULE|SINGLE_RULE|"[^"]+")\}', SOURCE)}


def ck(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(str(detail)[-1200:])


def log(drop=(), span=lambda c, i: 1020, mhint="0", lost=0, missing=(), word="CALIB",
        walk="cached_walk_all_missed", sc="0", time="250000",
        sxstatus="0", dirty=8000000):
    out = ["RTMux cost-calib: BEGIN", f"sxstatus={sxstatus} clintee=0 mhint={mhint}",
           f"cost-calib: clock cycle=10000000 time={time}"]
    for c, rule in CLASSES.items():
        if c in drop:
            continue
        out += [f"cost-calib: variant class={c} id={v} name={c}_{v}" for v in (0, 1)]
        out.append(f"{word} class={c} {rule}")
        data = b"".join(struct.pack("<5I", i, 20, i % 2, NONE, NONE if i < lost else span(c, i))
                        for i in range(N))
        out.append(f"RECORDS begin metric=CALIB variant={c} count={N} warmup=1000 unit=cycle")
        out += ["R " + base64.b64encode(data[j:j + 57]).decode() for j in range(0, len(data), 57)]
        out.append(f"C 0 {binascii.crc32(data):08x}")
        out.append("RECORDS end metric=CALIB blocks=1")
    out += [f"cost-calib: missing class={c} owner=user reason=no_pins" for c in missing]
    out += [f"cost-calib: walk three_misses=1 fewer=0 none=0 verdict={walk}",
            f"cost-calib: lrsc width=d pairs=1000 failed={sc} interrupted_runs=0",
            "cost-calib: lrsc width=w pairs=1000 failed=0 interrupted_runs=0",
            f"cost-calib: sustained steps=4096 clean=4096000 dirty={dirty}",
            "cost-calib: missing class=sbi owner=kernel", "RTMux cost-calib: PASS", ""]
    return "\n".join(out)


def main():
    with tempfile.TemporaryDirectory() as d:
        def report(*texts):
            names = [f"{d}/{i}.log" for i in range(len(texts))]
            for name, text in zip(names, texts):
                with open(name, "w", encoding="utf-8") as f:
                    f.write(text)
            r = subprocess.run([sys.executable, f"{HERE}/calib-report.py", *names],
                               capture_output=True, text=True, check=False)
            return r.returncode, r.stdout + r.stderr

        ck("the fixture has its 17 classes", len(CLASSES) == 17, CLASSES)
        rc, out = report(log(), log())
        ck("good logs: exit 0", rc == 0 and "missing, of others: sbi(kernel)" in out, out)
        # (1020 - 20) / 1000 of a block, 1020 - 20 of a single one; two logs.
        ck("a variant's figures", f"alu\talu_0\tblock\t{N}\t1\t1\t1\t1\t-" in out and
           f"miss\tmiss_1\tsingle\t{N}\t1000\t1000\t1000\t1000\t-" in out, out)
        rc, out = report(log(span=lambda c, i: 1020 if i % 2 or c != "amo" else 20))
        ck("a variant that costs nothing beside one that does: exit 1",
           rc == 1 and "costs something (amo amo_0)" in out, out)
        rc, out = report(log(lost=3))
        ck("a sample without a span does not count",
           rc == 0 and f"alu\talu_0\tblock\t{N // 2 - 2}\t" in out, out)
        for what, message, kw in (
                ("prefetch on", "prefetch is off", {"mhint": "104"}),
                ("another clock", "that of 1 GHz", {"time": "300000"}),
                ("an SC that failed", "every SC", {"sc": "1"}),
                ("walks of two kinds", "missed the cache three times", {"walk": "mixed"}),
                ("no sign of a walk", "missed the cache three times",
                 {"walk": "no_walk_miss_seen"}),
                ("no mhint", "prefetch is off", {"mhint": "unknown"}),
                ("counters that stop in S-mode", "in every mode", {"sxstatus": "800"}),
                ("counters that stop in M-mode", "in every mode", {"sxstatus": "2000"}),
                # wb 1000 and store 1 a step; clean steps take 1000.
                ("write-backs that a single miss hides", "wb covers", {"dirty": 8200001}),
                ("a class without samples", "is named as missing", {"drop": ("div",)}),
                ("no pins", "of U-mode is missing",
                 {"drop": ("mmio:gpio",), "missing": ("mmio:gpio",)})):
            rc, out = report(log(**kw))
            bad = [x for x in out.split("\n") if x.startswith("FAIL")]
            ck(f"{what}: exit 1, and only that", rc == 1 and len(bad) == 1 and message in bad[0], out)
        rc, out = report(log(word="UNVERIFIED"))
        ck("a functional test: exit 2", rc == 2 and "no costs" in out, out)
        for what, text in (("no PASS", log().replace("RTMux cost-calib: PASS", "")),
                           ("a changed record", log().replace("R AAAA", "R BAAA", 1)),
                           ("a cut log", log()[:5000])):
            rc, out = report(text)
            ck(f"{what}: exit 2", rc == 2, out)
    return failed


if __name__ == "__main__":
    sys.exit(main())
