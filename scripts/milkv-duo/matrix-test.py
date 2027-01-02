#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test matrix.sh, summarize.py and decode-samples.py with a fake run.sh.

The fake one writes the log that a board would, with made-up numbers. This file
is that program too: matrix.sh finds it through RUN_SH.
"""

import base64
import binascii
import csv
import hashlib
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
N = 2000
NONE = 0xFFFFFFFF


def records(metric, variant, rows, unit="cycle", fault=""):
    data = b"".join(struct.pack("<5I", *(x & NONE for x in r)) for r in rows)
    out = [f"RECORDS begin metric={metric} variant={variant} count={len(rows)} "
           f"warmup=1000 unit={unit}"]
    blocks = 0
    for i in range(0, len(data), 4096):
        part = data[i:i + 4096]
        out += ["R " + base64.b64encode(part[j:j + 57]).decode()
                for j in range(0, len(part), 57)]
        crc = binascii.crc32(part) ^ (fault == "crc")
        out.append(f"C {blocks} {crc:08x}")
        blocks += 1
    return out + [f"RECORDS end metric={metric} blocks={blocks}"]


def fake_run():
    a, args = {}, []
    for k, v in zip(sys.argv[1::2], sys.argv[2::2]):
        if k == "--fixture-arg":
            args.append(v)
        else:
            a[k] = v
    mode, config, out = a["--mode"], a["--config"], a["--out"]
    fault, _, where = os.environ.get("FAULT", "").partition("@")
    if where and where not in out:
        fault = ""
    rnd = random.Random("" if fault == "twin" else out[out.rindex("raw"):])
    with open(os.environ["FAKE_ORDER"], "a") as f:
        print(out, a.get("--bootarg", ""), *args, file=f)
    if config.replace("+i", "").replace("+t", "") not in ("TX", "TX100", "TXM", "R0"):
        return 2
    system = "ThreadX" if config.startswith("TX") else "RTMux"
    shown = "R0" if fault == "image" else config
    log = [f"image: config={shown} build=0123456789ab", f"{system} {mode}: BEGIN"]
    # No two boots of a board print the same: firmware and U-Boot show times.
    log.insert(0, "boot" if fault == "twin" else f"boot {out}")
    n = next((int(x[10:]) for x in args if x.startswith("--samples=")), N)
    if mode.startswith("tm-"):
        for i in range(9 if fault == "short" else 10):
            if "--outer-acq" in args:
                log.append("OUTERACQ total=300000")
            log += ["EVENT24 metric=M1 total=0",
                    f"interval: time_ticks={750000000 + (fault == 'long') * 60000}",
                    f"Time Period Total:  {100000 + rnd.randrange(100)}", ""]
    elif mode in ("m2-gpio", "chan-load"):
        depth = any(x.startswith("--depth") for x in args)
        rows = []
        for i in range(n):
            t1 = 100 + rnd.randrange(50)
            rows.append([i, t1 if "+i" in config or system == "ThreadX" else NONE,
                         t1 + 300, t1 + 500 if config == "TXM" else NONE,
                         NONE if depth else t1 + 900])
        if fault == "gap":
            rows[7][0] = 8
        if fault == "repeat":
            rows[7][0] = 6
        if fault == "backward":
            rows[7][4] = -5 & NONE
        if fault == "order":
            rows[7][2] = 1
        if fault == "module-order":
            rows[7][3] = rows[7][2] - 1
        if fault == "module-lost":
            rows[7][3] = NONE
        log.append(f"EVENT24 metric=M2 total={n * 40} edges={n + 1000}")
        if "+i" in config:
            log += ["IRQOFF class=3 n=10 max=700 p99=512",
                    "IRQOFF class=9 n=10 max=900 p99=1024"]
        log += records("M2", "x", rows, fault=fault)
    elif mode in ("m3-wake", "wake-rows"):
        log += records("M3", "-", [[i, NONE, NONE, NONE, rnd.randrange(60) - 2]
                                   for i in range(n)], "time")
    elif mode in ("m4-ipc", "m5-sem", "sem-pair"):
        m4 = mode == "m4-ipc"
        log += records("M4" if m4 else "M5", "-",
                       [[i, 100, 300, NONE if m4 else 0, 500] for i in range(n)])
    elif mode == "cost-calib":
        pass        # matrix.py does not look at what calibrate.py reads
    elif mode in ("m7-spin", "tickless-active"):
        k = 0 if fault == "quiet" else 60000
        log += [f"{mode}: ticks=1500000000 interrupts={k} stamped=1 records={k}"]
        if "+i" in config or system == "ThreadX":
            log += records("M7", "-", [[i, 900 + i % 7, 0, NONE, i] for i in range(k)])
    else:
        return 2
    every = next((x[15:] for x in args if x.startswith("--sample-every=")), None)
    if every:       # enough for a reader that must not take it
        log.append(f"TRACE begin format=1 sample_every={every}")
    log.append(f"{system} {mode}: {'FAIL' if fault == 'fail' else 'PASS'}")
    os.makedirs(out)
    with open(os.path.join(out, "boot-1.log"), "w") as f:
        f.write("\r\n".join(log) + "\r\n")
    ok = fault != "fail"
    with open(os.path.join(out, "boots.tsv"), "w") as f:
        f.write(f"boot\tmode\tresult\treason\n1\t{mode}\t{'pass' if ok else 'fail'}\t\n")
    return 0 if ok else 1


tmp = tempfile.mkdtemp()
failed = 0


def ck(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(str(detail)[-1500:])


def matrix(name, *extra, configs="R0,TX,TX100", loads="L0,L1,L2", metrics="M1,M2,M3,M7",
           boots=3, seed=1, fault="", resume=False):
    d = os.path.join(tmp, name)
    if not resume:
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
    env = dict(os.environ, RUN_SH=os.path.abspath(__file__), FAULT=fault,
               EVIDENCE=f"{d}/ev", FAKE_ORDER=f"{d}/order")
    cmd = [f"{HERE}/matrix.sh", "--configs", configs, "--loads", loads, "--metrics",
           metrics, "--boots", str(boots), "--seed", str(seed), "--out", f"{d}/raw",
           "--table", f"{tmp}/metrics.tsv", *extra]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    return r.returncode, r.stdout + r.stderr, d


def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def main():
    with open(f"{HERE}/metrics.tsv") as f, open(f"{tmp}/metrics.tsv", "w") as g:
        g.write(re.sub(r"\t100000\t|\t1000000\t", f"\t{N}\t", f.read()))

    rc, out, d = matrix("all")
    ck("a full matrix runs and is summarized", rc == 0, out)
    if rc:
        return
    res, plan = rows(f"{d}/ev/baseline.tsv"), rows(f"{d}/raw/plan.tsv")
    key = ("config", "load", "metric", "variant", "test", "build")
    ck("one row per key of the plan, in its order",
       [[r[k] for k in key] for r in res] == [[r[k] for k in key] for r in plan])
    ck("a result or a reason for every key",
       all((r["status"] == "ok" and r["p50"] != "-") if p["applicable"] == "yes" else
           (r["status"] == "excluded" and len(r["reason"]) > 5) for r, p in zip(res, plan)))
    text = "".join(open(f"{d}/ev/{f}").read() for f in ("baseline.tsv", "matrix.tsv", "baseline.md"))
    ck("no NaN and no infinity", not re.search(r"\b(nan|inf)\b", text, re.I))

    def get(*want):
        got = [r for r in res if [r[k] for k in key] == list(want)]
        return got[0] if len(got) == 1 else {}
    xs = sorted(int(x) for b in (1, 2, 3) for x in re.findall(
        r"Total:  (\d+)", open(f"{d}/raw/R0/L0/tm-basic/b{b}/boot-1.log").read()))
    m1 = get("R0", "L0", "M1", "count", "basic", "plain")
    ck("M1 is the median of 30 intervals, with the range",
       m1.get("n") == "30" and float(m1["p50"]) == (xs[14] + xs[15]) / 2 and
       [int(m1["min"]), int(m1["max"])] == [xs[0], xs[-1]], m1)
    m3 = get("R0", "L0", "M3", "wake", "late", "plain")
    ck("M3 keeps negative lateness", m3.get("min") == "-2" and m3["n"] == str(3 * N), m3)
    ck("L2 has t2 and no t3",
       get("R0", "L2", "M2", "chan", "t2", "+i").get("status") == "ok" and
       get("R0", "L2", "M2", "chan", "t3", "-").get("status") == "excluded")
    ck("a key with build +i ran on the +i image",
       all(("+i" in p["run"].split("/")[0]) == (p["build"] == "+i")
           for p in plan if p["applicable"] == "yes"))
    for line in open(f"{d}/ev/SHA256SUMS"):
        want, name = line.split()
        if hashlib.sha256(open(f"{d}/ev/{name}", "rb").read()).hexdigest() != want:
            ck(f"SHA256SUMS: {name}", False)
    repeat(f"{d}/ev/baseline.tsv")
    before = open(f"{d}/order").read()
    rc, out, _ = matrix("all", resume=True)
    ck("a finished matrix is not run again", rc == 0 and open(f"{d}/order").read() == before, out)
    rc, out, _ = matrix("all", resume=True, metrics="M1")
    ck("another plan in the same directory: exit 2", rc == 2 and "another plan" in out, out)

    small = {"configs": "R0", "loads": "L0", "metrics": "M2"}
    o = [open(matrix(f"s{i}", configs="TX", metrics="M1", loads="L0", seed=s)[2] + "/order").read()
         .replace(f"/s{i}/", "/") for i, s in ((1, 5), (2, 5), (3, 6))]
    ck("the seed fixes the order", o[0] == o[1] and o[0] != o[2] and
       sorted(o[0].split("\n")) == sorted(o[2].split("\n")))

    rc, out, d = matrix("bounded", "--profile", "bounded", metrics="M2,M3,M6")
    ck("bounded: runs", rc == 0, out)
    if rc == 0:
        runs = open(f"{d}/order").read().strip().split("\n")
        ck("bounded: only +i, prefetch off",
           all("R0+i/" in r and " rtmux.noprefetch=1 " in r for r in runs), runs[:3])
        off = rows(f"{d}/ev/irqoff.tsv")
        ck("bounded: bounded.tsv, and irqoff.tsv has every class",
           os.path.exists(f"{d}/ev/bounded.tsv") and {r["class"] for r in off} == {"3", "9"} and
           not os.path.exists(f"{d}/ev/matrix.tsv"))
        ev = [r for r in rows(f"{d}/ev/bounded.tsv") if r["variant"] == "event24" and r["test"] == "ist"]
        ck("event 0x24 is per edge", all(abs(float(r["p50"]) - N * 40 / (N + 1000)) < 1e-3 for r in ev), ev)

    rc, out, d = matrix("calib", "--profile", "bounded", configs="R0+i", metrics="CALIB")
    runs = open(f"{d}/order").read().strip().split("\n") if rc == 0 else []
    ck("CALIB: on +i with prefetch off, the load as arguments, and no summary",
       len(runs) == 9 and not os.path.exists(f"{d}/ev") and "calibrate.py" in out and
       all("R0+i/" in r and " rtmux.noprefetch=1" in r and
           ("--load" in r) == ("/L1/" in r) and ("--depth=256" in r) == ("/L2/" in r)
           for r in runs), out + str(runs))
    rc, out, _ = matrix("calib2", configs="R0", metrics="CALIB,M5")
    ck("CALIB with another metric: exit 2", rc == 2 and "plan of its own" in out, out)

    rc, out, d = matrix("quiet", configs="TX", loads="L0", metrics="M7", fault="quiet")
    ck("M7 without interrupts: count 0 with an absolute deviation, cycles NA",
       rc == 0 and [(r["test"], r["p50"], r["mad_p50_kind"]) for r in rows(f"{d}/ev/baseline.tsv")
                    if r["status"] == "ok"] == [("count", "0", "abs"), ("cycles", "NA", "-")], out)

    txm = {"configs": "TXM", "loads": "L0", "metrics": "M2"}
    rc, out, d = matrix("txm", **txm)
    got = {r["test"]: r for r in rows(f"{d}/ev/baseline.tsv")} if rc == 0 else {}
    ck("TXM M2: the module's stamp, and its distance from the resident's",
       list(got) == ["t1", "t2", "t2b", "t2b-t2", "t3"] and
       {got["t2b-t2"][k] for k in ("min", "p50", "max")} == {"200"} and
       int(got["t2"]["max"]) + 200 == int(got["t2b"]["max"]) and got["t3"]["n"] == str(3 * N), out)

    # The ELF of a ThreadX figure is found by the build id that the log has.
    rc, out, d = matrix("elf", configs="TX,TXM", loads="L0", metrics="M1,M2")
    want = {}
    for config, name, build in (("TX", "tm_basic", "0123456789ab"), ("TX", "tm_message", "old"),
                                ("TX", "fixtures/m2-gpio", "0123456789ab"),
                                ("TXM", "tm-all", "0123456789ab"),
                                ("TXM", "fixtures/m2-gpio", "0123456789ab")):
        path = f"{d}/images/{config}/{name}.elf"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = f"{name}\0\nimage: config={config} build={build}\n\0".encode()
        with open(path, "wb") as f:
            f.write(data)
        want[config, name] = hashlib.sha256(data).hexdigest() if build != "old" else "NA"
    r = subprocess.run([sys.executable, f"{HERE}/summarize.py", "--input", f"{d}/raw", "--output",
                        f"{d}/ev3", "--report", "x", "--images", f"{d}/images"],
                       capture_output=True, text=True, check=False)
    got = {(x["config"], x["metric"], x["test"]): x["elf_sha256"]
           for x in rows(f"{d}/ev3/x.tsv")} if r.returncode == 0 else {}
    ck("the ELF of a ThreadX figure, or NA for another build",
       got.get(("TX", "M1", "basic")) == want["TX", "tm_basic"] and
       got.get(("TX", "M1", "message")) == "NA" and
       got.get(("TX", "M2", "t3")) == want["TX", "fixtures/m2-gpio"] and
       got.get(("TXM", "M1", "message")) == want["TXM", "tm-all"] and
       got.get(("TXM", "M2", "t2b")) == want["TXM", "fixtures/m2-gpio"], out + r.stderr + str(got))

    for fault, args, want, say in (
            ("gap", small, 1, "sequence number"),
            ("repeat", small, 1, "sequence number"),
            ("backward", small, 1, "backward"),
            ("order", small, 1, "out of order"),
            ("module-order", txm, 1, "out of order"),
            ("module-lost", txm, 1, "lacks the span"),
            ("crc", small, 1, "bad CRC"),
            ("short", dict(small, metrics="M1"), 1, "wanted 10"),
            ("long", dict(small, metrics="M1"), 1, "time ticks"),
            ("image@+i", small, 1, "planned for R0+i"),
            ("twin", dict(small, metrics="M1"), 1, "the same log as"),
            ("fail", small, 1, "no summary")):
        rc, out, d = matrix("bad", fault=fault, **args)
        ck(f"{fault}: exit {want}, no report",
           rc == want and say in out and not os.path.exists(f"{d}/ev/baseline.tsv"), out)
        if fault == "fail":
            rc, out, _ = matrix("bad", resume=True, **args)
            ck("a boot that failed is not overwritten: exit 2", rc == 2 and "move it away" in out, out)
        if fault == "gap":
            log = f"{d}/raw/R0/L0/chan-load-ist/b1/boot-1.log"
            r = subprocess.run([sys.executable, f"{HERE}/decode-samples.py", log],
                               capture_output=True, text=True, check=False)
            ck("decode-samples: a gap: exit 2", r.returncode == 2 and "sequence" in r.stderr)

    # One log lacks: missing input, not a rejected run.
    rc, out, d = matrix("hole", **small)
    os.remove(f"{d}/raw/R0/L0/chan-load-ist/b2/boot-1.log")
    r = subprocess.run([sys.executable, f"{HERE}/summarize.py", "--input", f"{d}/raw",
                        "--output", f"{d}/ev2", "--report", "x"], capture_output=True, text=True,
                       check=False)
    ck("a missing log: exit 2", r.returncode == 2 and not os.path.exists(f"{d}/ev2"), r.stderr)

    ck("a load without a row: exit 2", matrix("x1", loads="L9")[0] == 2)
    traced()
    with open(f"{tmp}/metrics.tsv") as f:
        text = f.read()
    line = next(x for x in text.split("\n") if x.startswith("TX\tL0,L1\tM3"))
    with open(f"{tmp}/metrics.tsv", "a") as f:
        f.write(line + "\n")
    rc, out, _ = matrix("x3", configs="TX", loads="L0", metrics="M3")
    ck("a key twice in metrics.tsv: exit 2", rc == 2 and "twice" in out, out)


def repeat(baseline):
    """check-repeat.py on a report of summarize.py, and on changed copies of it."""
    d = f"{tmp}/repeat"
    os.makedirs(d)
    base = rows(baseline)

    def copy(name, change):
        """baseline with change(row) done to each M1 row of TX"""
        out = [dict(r) for r in base]
        for r in out:
            if (r["config"], r["load"], r["metric"]) == ("TX", "L0", "M1"):
                change(r)
        with open(f"{d}/{name}", "w", newline="") as f:
            w = csv.DictWriter(f, base[0], delimiter="\t", lineterminator="\n")
            w.writeheader()
            w.writerows(r for r in out if r["status"] != "gone")
        return f"{d}/{name}"

    def run(what, *args):
        r = subprocess.run([sys.executable, f"{HERE}/check-repeat.py", what, *args],
                           capture_output=True, text=True, check=False)
        return r.returncode, r.stdout + r.stderr

    def scale(test, factor):
        def change(r):
            r["p50"] = "100000" if r["test"] != test else str(100000 * factor)
        return change

    def noise(r):
        r["p50"], r["mad_p50"] = "100000", {"basic": "0.04", "memory": "0.025"}.get(r["test"], "0.001")
    limits = f"{d}/limits.tsv"
    rc, out = run("freeze", "--baseline", baseline, "--limits", f"{d}/own.tsv")
    ck("repeat: a report of summarize.py gives eight limits", rc == 0 and len(rows(f"{d}/own.tsv")) == 8, out)
    rc, out = run("check", "--limits", f"{d}/own.tsv", "--repeat", baseline, "--output", f"{d}/o")
    ck("repeat: a report against itself passes", rc == 0 and "8 of 8" in out, out)
    rc, out = run("freeze", "--baseline", copy("noisy", noise), "--limits", limits)
    got = {r["test"]: r["limit"] for r in rows(limits)} if rc == 0 else {}
    ck("repeat: 5 %, and twice the deviation above 2.5 % alone",
       (got.pop("basic", 0), set(got.values())) == ("0.08", {"0.05"}), out)
    for test, factor, want in (("message", 1.05, 0), ("message", 0.95, 0), ("message", 1.0501, 1),
                               ("message", 0.9499, 1), ("basic", 1.08, 0), ("basic", 0.919, 1)):
        rc, out = run("check", "--limits", limits, "--repeat", copy("again", scale(test, factor)),
                      "--output", f"{d}/o")
        ck(f"repeat: {test} at {factor}: exit {want}",
           rc == want and (not want or f"FAIL {test}" in out), out)
    rc, out = run("freeze", "--baseline", baseline, "--limits", limits)
    ck("repeat: frozen limits stay: exit 2", rc == 2 and "frozen" in out, out)
    for name, change, say in (
            ("TXM is known", lambda r: r.update(config="TXM"), "has TXM"),
            ("a test is missing", lambda r: r.update(status="gone") if r["test"] == "memory" else None,
             "lacks memory"),
            ("two boots", lambda r: r.update(boots="2"), "three boots")):
        rc, out = run("freeze", "--baseline", copy("bad", change), "--limits", f"{d}/no")
        ck(f"repeat: {name}: exit 2", rc == 2 and say in out and not os.path.exists(f"{d}/no"), out)


def traced():
    """--trace: the images, the densities apart, and nothing that reads them as plain."""
    both = {"configs": "TX,TXM", "loads": "L0,L1", "metrics": "M1,M2,M3,M4,M5,M7", "boots": 1}
    rc, out, d = matrix("t1", "--trace", "--sample-every", "4", **both)
    ck("--trace: TX and TXM, every metric", rc == 0 and "decompose.py" in out, out)
    plan, runs = rows(f"{d}/raw/plan.tsv"), open(f"{d}/order").read().splitlines()
    yes = [r for r in plan if r["applicable"] == "yes"]
    spans = {("M2", "t3"), ("M3", "late"), ("M4", "round-trip"), ("M5", "pair")}
    want = {(c, "L0", "M1", t) for c in ("TX", "TXM") for t in M1_TESTS} | \
        {(c, x, m, t) for c in ("TX", "TXM") for x in ("L0", "L1") for m, t in spans} | \
        {(c, "L0", "M7", "cycles") for c in ("TX", "TXM")}
    ck("the plan has each operation once", len(yes) == len(want) == len(runs) and
       {(r["config"], r["load"], r["metric"], r["test"]) for r in yes} == want, out)
    ck("the density is in the plan, the directory and the arguments",
       {r["sample_every"] for r in plan} == {"4"} and {r["build"] for r in yes} == {"+t"} and
       all(r["run"].endswith("-every4") and "+t/" in r["run"] for r in yes) and
       all("-every4/b1" in x and "--sample-every=4" in x for x in runs), runs)
    ck("a fixture takes as many samples as the trace needs, and a test none",
       all(("--samples=4096" in x) == ("/m" in x and "m7-spin" not in x) for x in runs), runs)
    ck("what is not an operation is excluded with a reason",
       all(r["reason"] != "-" for r in plan if r["applicable"] == "no") and
       ("M5", "get") in {(r["metric"], r["test"]) for r in plan if r["applicable"] == "no"})

    # The plan is that of one density, and of traced or plain runs, never of both.
    before = len(runs)
    for what, extra in (("another density", ("--trace", "--sample-every", "8")),
                        ("the plain runs", ())):
        rc, out, _ = matrix("t1", *extra, resume=True, **both)
        ck(f"{what} into the same directory: refused",
           rc == 2 and len(open(f"{d}/order").read().splitlines()) == before, out)
    rc, out, _ = matrix("t1", "--trace", "--sample-every", "4", resume=True, **both)
    ck("the same again goes on where it was", rc == 0 and
       len(open(f"{d}/order").read().splitlines()) == before, out)

    def summarize(where):
        r = subprocess.run([sys.executable, f"{HERE}/summarize.py", "--input", where, "--output",
                            f"{d}/ev2", "--report", "x"], capture_output=True, text=True,
                           check=False)
        return r.returncode, r.stdout + r.stderr
    rc, out = summarize(f"{d}/raw")
    ck("summarize: a traced plan: exit 2", rc == 2 and "traced" in out and
       not os.path.exists(f"{d}/ev2"), out)
    # A traced log that got among the plain ones.
    one = {"configs": "TX", "loads": "L0", "metrics": "M5", "boots": 1}
    rc, out, p = matrix("t2", **one)
    ck("without --trace the plan is as it was", rc == 0 and
       "sample_every" not in rows(f"{p}/raw/plan.tsv")[0], out)
    log = f"{p}/raw/TX/L0/m5-sem/b1/boot-1.log"
    with open(log) as f:
        text = f.read()
    with open(log, "w") as f:
        f.write(text.replace("RECORDS begin", "TRACE begin format=1\nRECORDS begin"))
    rc, out = summarize(f"{p}/raw")
    ck("summarize: a traced log in a plain plan: rejected", rc == 1 and "traced run" in out, out)

    rc, out, d = matrix("t3", "--trace", configs="R0+i", loads="L0", metrics="M1,M5", boots=1)
    text = open(f"{d}/order").read()
    ck("--trace: R0+i, at density 1", rc == 0 and "raw/R0+i/L0/sem-pair-every1/" in text and
       "--event24" not in text, out + text)
    for what, message, extra, kw in (
            ("--sample-every without --trace", "is for --trace", ("--sample-every", "2"), {}),
            ("density 0", "1 to 1024", ("--trace", "--sample-every", "0"), {}),
            ("density 1025", "1 to 1024", ("--trace", "--sample-every", "1025"), {}),
            ("the plain R0", "R0+i", ("--trace",), {"configs": "R0"}),
            ("M6", "M6 is not traced", ("--trace",), {"metrics": "M6"}),
            ("M7 at a density that 60 s do not hold", "--sample-every 57",
             ("--trace", "--sample-every", "58"), {"metrics": "M7"})):
        rc, out, _ = matrix("x2", *extra, **{**one, **kw})
        ck(f"{what}: exit 2", rc == 2 and message in out, out)
    ck("M7 at the last density that fits", matrix("x2", "--trace", "--sample-every", "57",
                                                  "--dry-run", **{**one, "metrics": "M7"})[0] == 0)


M1_TESTS = ("basic", "cooperative", "preemptive", "interrupt", "interrupt-preemption", "message",
            "synchronization", "memory")

if __name__ == "__main__":
    if "FAKE_ORDER" in os.environ and "--mode" in sys.argv:
        sys.exit(fake_run())
    try:
        main()
    finally:
        shutil.rmtree(tmp)
    sys.exit(failed)
