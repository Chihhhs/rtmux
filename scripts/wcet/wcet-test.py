#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test calibrate.py, ipath.py, predict.py and validate.py on made-up numbers.

Every expected figure is worked out by hand in the comment beside it. Needs a
RISC-V GCC (CROSS_COMPILE). Nothing here says anything about the board: all costs, cache
shapes and properties are made up. The names of metrics, tests and lock classes are those
of metrics.tsv, lock.h and the tables in docs/wcet.
"""

import base64
import binascii
import csv
import hashlib
import importlib.util
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from fractions import Fraction

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
import fetch as fetch_rules
import tables as t

CC = os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + "gcc"
tmp = tempfile.mkdtemp()
failed = 0


def ck(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(str(detail)[-1200:])


def run(script, *args):
    r = subprocess.run([sys.executable, f"{HERE}/{script}", *args], capture_output=True,
                       text=True, check=False, cwd=tmp)
    return r.returncode, r.stdout + r.stderr


def put(name, columns, *rows):
    os.makedirs(os.path.dirname(f"{tmp}/{name}"), exist_ok=True)
    with open(f"{tmp}/{name}", "w") as f:
        for r in (columns.split(), *rows):
            print(*r, sep="\t", file=f)


def get(name):
    with open(f"{tmp}/{name}", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


# ---- calibrate.py

def calib_log(classes, n, lost=0):
    out = ["RTMux cost-calib: BEGIN"]
    for c, (head, empty, span) in classes.items():
        out.append(f"CALIB class={c} {head}")
        data = b"".join(struct.pack("<5I", i, empty, 2 ** 32 - 1, 2 ** 32 - 1,
                                    2 ** 32 - 1 if i < lost else span(i)) for i in range(n))
        out.append(f"RECORDS begin metric=CALIB variant={c} count={n} warmup=0 unit=cycle")
        for b in range(0, len(data), 4096):
            part = data[b:b + 4096]
            out += ["R " + base64.b64encode(part[j:j + 57]).decode()
                    for j in range(0, len(part), 57)]
            out.append(f"C {b // 4096} {binascii.crc32(part):08x}")
        out.append(f"RECORDS end metric=CALIB blocks={(len(data) + 4095) // 4096}")
    return "\n".join(out + ["RTMux cost-calib: PASS", ""])


def calibrate():
    plan = ("k/plan.tsv", "load metric applicable run boots",
            ("L0", "CALIB", "yes", "R0+i/L0/cost-calib", "2"))
    put(*plan)
    block = "kind=total includes=- base=- sample=block per=1000"
    single = "kind=increment includes=- base=load sample=single per=1"
    good = {"load": (block, 20, lambda i: 2020), "miss": (single, 10, lambda i: 10 + i % 100)}

    def logs(classes, **kw):
        for b in (1, 2):
            os.makedirs(f"{tmp}/k/R0+i/L0/cost-calib/b{b}", exist_ok=True)
            with open(f"{tmp}/k/R0+i/L0/cost-calib/b{b}/boot-1.log", "w") as f:
                f.write(calib_log(classes, 50000, **kw))
    go = ("calibrate.py", "--input", "k", "--output", "calib.tsv")
    logs(good)
    rc, out = run(*go, "--classes", "load,miss")
    r = {x["class"]: x for x in get("calib.tsv")} if rc == 0 else {}
    # load: (2020 - 20) / 1000 = 2; miss: 0..99, nearest rank.
    ck("calibrate: min, median, p99, max, kinds", rc == 0 and
       [r["load"][k] for k in ("n", "min", "max", "empty", "sample")] ==
       ["100000", "2", "2", "20", "block"] and
       [r["miss"][k] for k in ("min", "median", "p99", "max", "cost_kind", "base_class")] ==
       ["0", "49", "98", "99", "increment", "load"], out)
    ck("calibrate: a class that is wanted and missing: exit 1",
       run(*go, "--classes", "sbi")[0] == 1)
    logs({"load": ("kind=total includes=- base=- sample=block per=3", 20, lambda i: 21)})
    rc, out = run(*go)
    ck("calibrate: a maximum that is no decimal is rounded up",  # 1 / 3
       rc == 0 and get("calib.tsv")[0]["max"] == "0.333334", out)
    logs(good, lost=1)
    rc, out = run(*go)
    ck("calibrate: 99,998 valid samples: exit 1", rc == 1 and "99998" in out, out)
    logs({"load": (block, 20, lambda i: 20)})
    rc, out = run(*go)
    ck("calibrate: no positive maximum: exit 1", rc == 1 and "positive" in out, out)
    logs({"miss": good["miss"]})
    rc, out = run(*go)
    ck("calibrate: a base that was not measured: exit 2", rc == 2 and "refers to load" in out, out)
    os.remove(f"{tmp}/k/R0+i/L0/cost-calib/b2/boot-1.log")
    ck("calibrate: a missing log: exit 2", run(*go)[0] == 2)


# ---- ipath.py

SRC = """
    .globl start, outer, inner, callee, part, twice, again, table, odd, mid, panic, stop, held, held2, timer, dev
start:                      # nested loops: 3 turns of 4 turns
    li      a0, 4
outer:
    li      a1, 5
inner:
    addi    a1, a1, -1
    bnez    a1, inner
    addi    a0, a0, -1
    bnez    a0, outer
    ret
callee:                     # the dear side counts, the panic side does not
    beqz    a0, 1f
    beq     a0, a1, panic
    mul     a0, a0, a0
    mul     a0, a0, a0
1:  ret
panic:
    div     a0, a0, a0
    j       panic
twice:                      # two calls; part lies in the callee
    addi    sp, sp, -16
    sd      ra, 0(sp)
    call    leaf
    call    leaf
    ld      ra, 0(sp)
    addi    sp, sp, 16
    ret
leaf:
    nop
part:
    nop
    ret
again:                      # recursion
    addi    sp, sp, -16
    beqz    a0, 1f
    call    again
1:  ret
held:                       # two windows with interrupts off
    csrci   sstatus, 2
    csrsi   sstatus, 2
held_end:
    ret
held2:
    csrci   sstatus, 2
    nop
    csrsi   sstatus, 2
held2_end:
    ret
table:
    jalr    ra, 0(a0)
    li      a0, 0
    ret
odd:                        # a cycle with two entries
    beqz    a0, 2f
mid:
    addi    a0, a0, -1
2:  addi    a0, a0, -2
    bnez    a0, mid
    ret
stop:
    csrr    a0, sepc
    csrr    a1, scause
    sret
clock:
    csrr    a0, time
    ret
timer:                      # an SBI call
    ecall
    ret
dev:
    lw      a0, 0(a0)
    ret
"""
GATES = """
    .globl gates, fork, gate1, gate2, dead, lost, lost_jump
gates:                      # two places that turn interrupts on, one behind the other
    csrci   sstatus, 2
fork:
    beqz    a0, gate2
gate1:
    csrsi   sstatus, 2
gate1_end:
    mul     a0, a0, a0
    mul     a0, a0, a0
gate2:
    mul     a0, a0, a0
gate2_on:
    csrsi   sstatus, 2
gate2_end:
    ret
dead:                       # the call never comes back
    beqz    a0, 1f
    call    lost
1:  ret
lost:
    beqz    a2, lost_jump
    j       panic
lost_jump:
    jr      a1
"""
USER = """
    .globl start
start:                      # no sret here, so the ecall is a program's
    ecall
    ret
"""
COSTS = {"alu": 1, "load": 1000, "store": 1000, "branch": 10, "mul": 100, "div": 10 ** 6,
         "csr": 7, "csr:sepc": 5, "sret": 3, "miss": 0, "wb": 0, "walk": 0, "hw": 40, "mtrap": 0}
PATHS = ("config build path segment endpoint lock_class entry exit elf sha256 load irq symbol lock_number")
LOCK = {"3": "TURNSTILE_OWNER", "4": "SCHED"}  # enum lock_class


def ipath():
    r = subprocess.run([sys.executable, f"{HERE}/ipath.py", "--self-test"],
                       capture_output=True, text=True, check=False)
    ck("ipath: --self-test", r.returncode == 0, r.stdout + r.stderr)
    with open(f"{tmp}/x.S", "w") as f:
        f.write(SRC)
    subprocess.run([CC, "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static",
                    "-Wl,-Ttext=0x10000,-e,start,--no-relax", "-o", f"{tmp}/x.elf", f"{tmp}/x.S"],
                   check=True)
    with open(f"{tmp}/x.elf", "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()

    def costs(leave=None, **kw):
        put("costs", "class max cost_kind includes base_class sample",
            *[(c, v, "total", "-", "-", "single") for c, v in {**COSTS, **kw}.items()
              if c != leave])
    with open(f"{tmp}/u.S", "w") as f:
        f.write(USER)
    subprocess.run([CC, "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static",
                    "-Wl,-Ttext=0x10000,-e,start,--no-relax", "-o", f"{tmp}/u.elf", f"{tmp}/u.S"],
                   check=True)
    with open(f"{tmp}/u.elf", "rb") as f:
        usha = hashlib.sha256(f.read()).hexdigest()
    loops = [("x.elf", "outer", "n - 1", "x.S", "-", "A1", "Asserted"),
             ("x.elf", "inner", "n", "x.S", "x.c", "P1", "Proven")]

    def tables(*paths, params=(), loop=loops, indirect=(), sites=(), cache=(), ids=()):
        put("paths", PATHS, *[("R0", "+i") + p[:3] + (LOCK.get(p[3], p[3]),) + p[4:] +
                              ("-",) * (11 - len(p)) + (p[3],) for p in paths])
        put("loops", "elf address bound source evidence_file evidence_id status", *loop)
        rows = ("*", "horizon", 100000), ("*", "n", 1), ("L0", "n", 4), *params
        put("params", "load name value" + " evidence_id" * bool(ids),
            *[r + ((dict(ids).get(r[1], "-"),) if ids else ()) for r in rows])
        put("indirect", "elf address targets", *indirect)
        put("sites", "elf address class", *sites)
        put("cache", "elf address access drops argument", *cache)

    def go(*more):
        rc, out = run("ipath.py", "--config", "R0+i", "--out", "bounds-R0.tsv", "--interference",
                      "steps", *more, *[x for n in ("paths", "loops", "params", "costs", "indirect",
                                             "sites", "cache") for x in (f"--{n}", n)])
        return rc, out, get("bounds-R0.tsv") if rc < 2 else []

    def one(entry, leave="ret", elf="x.elf", more=(), **kw):
        tables(("p", "s", "rt", "-", entry, leave, elf,
                kw.pop("sha", usha if elf == "u.elf" else sha), "L0", "off"), **kw)
        return go(*more)
    costs()
    rc, out, b = one("start")
    # inner: 4 * 11 + 11 = 55; an outer turn: 1 + 55 + 11 = 67; 1 + 4 * 67 + 10.
    ck("ipath: nested loops", rc == 0 and b[0]["bound"] == "279" and
       (b[0]["proven"], b[0]["asserted"]) == ("1", "1"), (out, b))
    rc, out, b = one("callee")
    ck("ipath: the dearer branch, without the one into the panic loop",  # 10 + 10 + 200 + 10
       rc == 0 and b[0]["bound"] == "230", (out, b))
    rc, out, b = one("twice")
    # 1 + 1000 + 2 * (auipc 1 + jalr 10 + leaf 12) + 1000 + 1 + 10
    ck("ipath: two calls", rc == 0 and b[0]["bound"] in ("2058", "2056"), (out, b))
    whole = int(b[0]["bound"]) if b else 0
    rc, out, b = one("twice", "part")  # all but the second leaf's end and the return
    ck("ipath: an exit inside a callee", rc == 0 and int(b[0]["bound"]) == whole - 1011 - 11, (out, b))
    rc, out, b = one("stop", "sret")
    ck("ipath: a CSR with its own cost, and one without", rc == 0 and b[0]["bound"] == "15", (out, b))
    fn = "x.elf", "table", "callee,leaf"
    rc, out, b = one("table", indirect=[fn])
    ck("ipath: the dearest target of an indirect call",  # 10 + 230 + 1 + 10
       rc == 0 and b[0]["bound"] == "251", (out, b))
    rc, out, b = one("leaf", sites=[("x.elf", "part", "hw")])
    ck("ipath: a site with another class", rc == 0 and b[0]["bound"] == "51", (out, b))
    costs(miss=100)
    rc, out, b = one("leaf", cache=[("x.elf", "part", "fetch", "miss", "same line as leaf")])
    ck("ipath: a hit that was argued for", rc == 0 and b[0]["bound"] == "212", (out, b))
    costs()
    for name, kw, say in (
            ("another hash", dict(entry="start", sha="0" * 64), "SHA-256"),
            ("recursion", dict(entry="again"), "recursion"),
            ("a cycle with two entries", dict(entry="odd"), "two entries"),
            ("no target set", dict(entry="table"), "without a target set"),
            ("no loop row", dict(entry="start", loop=loops[:1]), "without a bound"),
            ("an exit that is not reached", dict(entry="leaf", leave="sret"), "not reached"),
            ("a function that never returns", dict(entry="panic"), "not reached")):
        rc, out, _ = one(**kw)
        ck(f"ipath: {name}: exit 1", rc == 1 and say in out, out)
    costs(leave="mul")
    rc, out, _ = one("callee")
    ck("ipath: a missing cost class: exit 1", rc == 1 and "class mul" in out, out)
    costs()
    rc, out, _ = one("start", loop=[loops[0], loops[1][:2] + ("m",) + loops[1][3:]])
    ck("ipath: a bound over an unknown parameter: exit 1", rc == 1 and "parameter m" in out, out)

    irq = [("*", "irq.tick.burst", 1), ("*", "irq.tick.spacing", 200),
           ("*", "irq.tick.cost", "@tick"), ("*", "irq.tick.delays", "ist:service,ist:wake")]
    part = ("x.elf", sha, "L0", "off")
    rows = [("ist", "C_hw", "trap", "-", "calib:hw", "-") + part,
            ("ist", "W_off", "trap", "-", "leaf", "ret") + part,
            ("ist", "W_off", "trap", "-", "callee", "ret") + part,
            ("ist", "C_claim", "service", "-", "stop", "sret") + part,
            ("ist", "C_ready", "wake", "-", "leaf", "ret") + part,
            ("tick", "tick", "source", "-", "leaf", "ret") + part,
            ("irqoff", "hold", "irqoff", "3", "held", "held_end") + part,
            ("irqoff", "hold", "irqoff", "4", "held2", "held2_end") + part]
    tables(*rows, params=irq)
    rc, out, b = go()
    got = {x["endpoint"]: x["bound"] for x in b if x["lock_class"] != "SCHED"}
    # trap 40 + 230. service 285: +(1+2)*12 = 321, still 2 periods. wake 297: +36 = 333.
    ck("ipath: alternatives, sums, and interference at its fixed point",
       got == {"trap": "270", "service": "321", "wake": "333", "irqoff": "14"}, (out, b))
    ck("ipath: every iteration is written", rc == 0 and [
        x["cycles"] for x in get("steps") if x["endpoint"] == "wake"] == ["297", "333"])
    shutil.copy(f"{tmp}/bounds-R0.tsv", f"{tmp}/good.tsv")
    two = [(*x[:2], "@tick+@tick") if x[1].endswith("cost") else x for x in irq]
    tables(*rows, params=two)
    rc, out, b = go()
    ck("ipath: a source that is two segments long", rc == 0 and {  # 285 + 3 * 24
        x["endpoint"]: x["bound"] for x in b}["service"] == "357", (out, b))
    tables(*rows, params=irq, ids=[("irq.tick.spacing", "A9")])
    rc, out, b = go()
    ck("ipath: the assumption of a source is in every bound that it delays, and no other",
       rc == 0 and {x["endpoint"] for x in b if "A9=1" in x["assumptions"]} == {"service", "wake"},
       (out, b))
    tables(*rows, params=irq, ids=[("n", "A9")])
    rc, out, _ = go()
    ck("ipath: an assumption of a parameter of no source: exit 2", rc == 2 and "source only" in out,
       out)
    # One loop, with a row for the path tick and one for all others: a bound needs both.
    tables(("p", "s", "rt", "-", "start", "ret") + part,
           ("tick", "tick", "source", "-", "start", "ret") + part,
           params=irq[:1] + [("*", "irq.tick.spacing", 10000)] + irq[2:3] +
           [("*", "irq.tick.delays", "rt")])
    put("loops", "elf address bound source evidence_file evidence_id status kind paths",
        *[x + ("loop", "-") for x in loops], loops[0][:5] + ("A7", "Asserted", "loop", "tick"))
    rc, out, b = go()
    ck("ipath: two rows for one loop, the path's and the source's, are both named",
       rc == 0 and b[0]["assumptions"] == "A1=1,A7=1,P1=1" and b[0]["asserted"] == "2", (out, b))
    # A site without a row: no class has a bound. An open one: only its own has none.
    for name, use, want in (
            ("a window that no row names", rows[:-1], {"3": "irqoff-part"}),
            ("an open window", rows[:-1] + [
                ("irqoff", "hold", "irqoff", "4", "open:why", "-", "x.elf", sha, "L0", "off", "held2")],
             {"3": "irqoff", "4": "irqoff-part"}),
            ("an open window beside one that is analyzed", rows + [
                ("irqoff", "hold", "irqoff", "4", "open:why", "-", "x.elf", sha, "L0", "off", "held2")],
             {"3": "irqoff", "4": "irqoff-part"})):
        tables(*use, params=irq)
        rc, out, b = go()
        ck(f"ipath: {name}: a part, no bound", rc == 0 and {
            x["lock_number"]: x["endpoint"] for x in b if x["lock_class"] != "-"} == want, (out, b))
    tables(*rows[:3], ("ist", "W_x", "service", "-", "open:why", "-") + part, *rows[3:], params=irq)
    rc, out, b = go()
    ck("ipath: what is open stays open in the later endpoints", rc == 0 and [
        x["endpoint"] for x in b if x["lock_class"] == "-"] == [
            "trap", "service-part", "wake-part"], (out, b))
    tables(*rows, params=irq[:1] + [("*", "irq.tick.spacing", 12)] + irq[2:])
    rc, out, b = go()
    ck("ipath: a source that never lets go: exit 1", rc == 1 and "horizon" in out, out)
    ck("ipath: and what it does not delay keeps its bound", {
        x["endpoint"]: x["bound"] for x in b if x["lock_class"] in ("-", LOCK["3"])} == {
            "trap": "270", "service-none": "NA", "wake-none": "NA", "irqoff": "14"}, b)

    # ---- machine mode, devices, rounding
    costs(sbi=7, mtrap=13, ecall=50)
    rc, out, b = one("timer")  # 7 + 13 for the timer that it sets, 10, 13 for one set before
    ck("ipath: an SBI call, and the timer interrupts of machine mode",
       rc == 0 and b[0]["bound"] == "43", (out, b))
    rc, out, b = one("start", elf="u.elf")
    ck("ipath: an ecall of a program is no SBI call",  # 50 + 10 + 13
       rc == 0 and b[0]["bound"] == "73" and "sbi" not in b[0]["counts"], (out, b))
    costs(sbi=7)
    rc, out, b = one("start", elf="u.elf")
    ck("ipath: nor is it priced as one when ecall has no cost", rc == 1 and "class ecall" in out and
       (b[0]["endpoint"], b[0]["bound"]) == ("rt-none", "NA"), (out, b))
    site = [("x.elf", "dev", "mmio:plic-claim")]
    heavy = {"miss": 100, "wb": 30, "walk": 200}
    for name, kw, want in (  # the fetches: 2 * 300; the load's walk: 200; the return: 10
            ("its own class", {"mmio:plic-claim": 500, "mmio": 600}, "1310"),
            ("class mmio for one without", {"mmio": 600}, "1410")):
        costs(**heavy, **kw)
        rc, out, b = one("dev", sites=site)
        ck(f"ipath: a device access: {name}, no miss, a walk", rc == 0 and b[0]["bound"] == want,
           (out, b))
    costs(**heavy)
    rc, out, b = one("dev", sites=site)
    ck("ipath: a device access is never priced as a load", rc == 1 and "mmio" in out and
       b[0]["bound"] == "NA", (out, b))
    for hw, want in (("0.000001", "12"), (22526135, "22526146")):  # 1 + hw + 10
        costs(hw=hw)
        rc, out, b = one("leaf", sites=[("x.elf", "part", "hw")],
                         params=[("L0", "horizon", 10 ** 9)])
        ck(f"ipath: a bound is never below the sum: {want}", rc == 0 and b[0]["bound"] == want,
           (out, b))
    for bad in ("nan", "inf", "-1", "1/3"):
        costs(hw=bad)
        rc, out, _ = one("leaf", sites=[("x.elf", "part", "hw")])
        ck(f"ipath: a cost of {bad}: refused", rc != 0, out)
    costs()

    # ---- W_off from the windows, and a parameter that only one of them needs
    w = [rows[0], ("ist", "W_off", "trap", "-", "longest:irqoff", "-", "-", "-", "L0", "off"),
         *rows[3:5]] + rows[6:]
    tables(*w)
    rc, out, b = go()
    # 40 + 15, the longer window: csrrci 7 + nop 1 + csrrsi 7
    ck("ipath: W_off is the longest window", rc == 0 and [
        x["bound"] for x in b if x["endpoint"] == "trap"] == ["55"], (out, b))
    tables(*w[:-1], ("irqoff", "hold", "irqoff", "4", "open:why", "-", "x.elf", sha, "L0", "off",
                     "held2"))
    rc, out, b = go()
    ck("ipath: with one window open it is a part", rc == 0 and [
        x["endpoint"] for x in b if x["path"] == "ist" and x["lock_class"] == "-"] == [
            "trap-part", "service-part", "wake-part"], (out, b))
    shutil.copy(f"{tmp}/bounds-R0.tsv", f"{tmp}/open.tsv")
    pa = ("irqoff", "more", "irqoff", "4", "start", "ret") + part
    free = ("M4", "all", "rt", "-", "leaf", "ret") + part
    tables(*w, pa, free, loop=[loops[0], loops[1][:2] + ("pa_blocks",) + loops[1][3:]])
    rc, out, b = go()
    got = {(x["path"], x["endpoint"], x["lock_number"]): x for x in b}
    ck("ipath: without pa_blocks only what needs it has no bound", rc == 1 and {
        k: x["bound"] for k, x in got.items() if k[1] in ("irqoff", "irqoff-none", "rt")} == {
            ("irqoff", "irqoff", "3"): "14", ("irqoff", "irqoff-none", "4"): "NA",
            ("M4", "rt", "-"): "12"} and ("ist", "trap-part", "-") in got and
       "pa_blocks" in got["irqoff", "irqoff-none", "4"]["reason"], (out, b))
    shutil.copy(f"{tmp}/bounds-R0.tsv", f"{tmp}/partial.tsv")
    rows_of(tables, go)
    cache(one, costs)
    return sha


def rows_of(tables, go):
    """The columns of paths.tsv that say what a row leaves out, and what it rests on."""
    with open(f"{tmp}/g.S", "w") as f:
        f.write(SRC + GATES)
    subprocess.run([CC, "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static",
                    "-Wl,-Ttext=0x10000,-e,start,--no-relax", "-o", f"{tmp}/g.elf", f"{tmp}/g.S"],
                   check=True)
    with open(f"{tmp}/g.elf", "rb") as f:
        part = "g.elf", hashlib.sha256(f.read()).hexdigest(), "L0", "off"
    tables(loop=[("g.elf", "outer", "n - 1", "x.S", "-", "A1", "Asserted"),
                 ("g.elf", "inner", "n", "x.S", "x.c", "P1", "Proven")])

    def rows(*paths, cut=(), to=()):
        put("paths", PATHS + " stops ways rests", *[
            ("R0", "+i") + p + part + ("-", p[3]) + tuple(kw.get(x, "-") for x in (
                "stops", "ways", "rests")) for *p, kw in paths for p in [tuple(p)]])
        put("excluded", "elf address excluded source evidence_id status", *cut)
        put("indirect", "elf address targets evidence_id", *to)
        rc, out, b = go("--excluded", "excluded")
        return rc, out, [x for x in b if x["load"] == "L0"]
    stops = {"stops": "gate1,gate2_on"}
    for name, leave, kw, want in (
            ("without stops a way passes the first gate", "gate2_end", {}, "331"),
            ("stops: not any more", "gate2_end", stops, "124"),  # 7 + 10 + 100 + 7
            ("stops: the first gate keeps its exit", "gate1_end", stops, "24"),
            ("ways: the branch goes one way", "gate2_end", {"ways": "fork:gate2"}, "124")):
        rc, out, b = rows(("p", "s", "rt", "-", "gates", leave, kw))
        ck(f"ipath: {name}", rc == 0 and b[0]["bound"] == want, (out, b))
    for name, leave, kw, say in (
            ("ways: what the other way leads to is not reached", "gate1_end",
             {"ways": "fork:gate2"}, "not reached"),
            ("ways: no successor of the branch", "gate2_end", {"ways": "fork:gate2_on"}, "no branch"),
            ("rests: a branch without a row in excluded", "ret", {"rests": "callee"}, "rests on")):
        rc, out, b = rows(("p", "s", "rt", "-", "gates", leave, kw))
        ck(f"ipath: {name}: exit 1", rc == 1 and say in out, out)
    cut = [("g.elf", "fork", "gate1", "x.S", "A7", "Asserted")]
    rc, out, b = rows(("p", "s", "rt", "-", "leaf", "ret", {"rests": "fork"}), cut=cut)
    ck("ipath: what a row rests on is in its assumptions", rc == 0 and "A7=1" in b[0]["assumptions"],
       (out, b))
    rc, out, b = rows(("p", "s", "rt", "-", "start", "ret", {}), ("p", "s", "rt", "-", "twice", "ret", {}))
    ck("ipath: the largest row of a segment, and the assumptions of all", rc == 0 and
       b[0]["bound"] in ("2058", "2056") and b[0]["assumptions"] == "A1=1,P1=1", (out, b))
    rc, out, b = rows(("p", "s", "rt", "-", "dead", "ret", {}),
                      cut=[("g.elf", "lost", "lost_jump", "x.S", "A7", "Asserted")],
                      to=[("g.elf", "lost_jump", "panic", "E9")])
    ck("ipath: that a call never returns rests on the jump, not on the excluded branch",
       rc == 0 and b[0]["bound"] == "20" and "E9=1" in b[0]["assumptions"] and
       "A7" not in b[0]["assumptions"], (out, b))
    rc, out, b = rows(
        ("irqoff", "hold", "irqoff", "3", "held", "held_end", {}),
        ("irqoff", "hold", "irqoff", "3", "gates", "gate2_end", stops),
        ("irqoff", "hold", "irqoff", "4", "inside:why", "-", {"at": "held2"}))
    ck("ipath: an inside row without its place is no answer for a window", rc == 0 and
       b[0]["endpoint"] == "irqoff-part", (out, b))
    with open(f"{tmp}/paths", encoding="utf-8") as f:
        text = f.read().split("\n")
    k = (PATHS + " stops ways rests").split().index("symbol")
    for n, line in enumerate(text):
        if "inside:why" in line:
            x = line.split("\t")
            x[k] = "held2"
            text[n] = "\t".join(x)
    with open(f"{tmp}/paths", "w", encoding="utf-8") as f:
        f.write("\n".join(text))
    rc, out, b = go("--excluded", "excluded")
    ck("ipath: a window inside another one costs nothing and leaves nothing open", rc == 0 and [
        (x["endpoint"], x["lock_number"], x["bound"]) for x in b if x["load"] == "L0"] == [
            ("irqoff", "3", "124")], (out, b))


# ---- the fetch model

MODEL = {"icache_isolated": "yes", "icache_replacement": "fifo", "fetch_ahead_lines": "1",
         "fetch_stray_lines": "0", "itlb_keeps_page": "yes", "icache_blocking": "yes",
         "time_untrapped": "yes"}


def shape_of(sets=256, ways=2, line=64, leave=(), plain=(), **kw):
    """Write a shape and a model; without the properties `leave`, without evidence for `plain`."""
    size = sets * ways * line if isinstance(sets, int) else "unknown"
    with open(f"{tmp}/shape", "w") as f:
        f.write(f"line_bytes={line}\nR0.icache_sets={sets}\nR0.icache_ways={ways}\n"
                f"R0.icache_size={size}\n")
    put("model", "property value evidence_id source",
        *[(k, v, "-" if v == "unknown" or k in plain else "T", "made up")
          for k, v in {**MODEL, **kw}.items() if k not in leave])
    return "--cache-shape", "shape", "--cache-model", "model"


def refill(rng, ways, lines, order, cuts, stray, lru):
    """Misses of a run over `lines` of one set, from any state, with cuts and stray fills."""
    held = rng.sample([*lines, "a", "b", "c", "d"], ways)
    misses = 0

    def use(x):
        nonlocal misses
        if x in held:
            if lru:
                held.append(held.pop(held.index(x)))
            return
        misses += 1
        held.pop(0)
        held.append(x)
    for n, x in enumerate(order):
        if n in cuts:
            held[:] = rng.sample([*lines, "e", "f", "g", "h"], ways)
        for _ in range(stray.count(n)):
            use(f"stray{rng.random()}")
        use(x)
    return misses


def cache(one, costs):
    rng, worst, over = random.Random(1), {}, 0
    for n in range(60000):
        ways, lru = rng.choice((1, 2, 4)), n % 2
        lines = [f"l{k}" for k in range(rng.randint(1, ways))]
        order = [rng.choice(lines) for _ in range(rng.randint(1, 30))]
        cuts = rng.sample(range(30), rng.choice((0, 0, 1, 2)))
        stray = [rng.randrange(len(order)) for _ in range(rng.choice((0, 0, 1, 2)))]
        got = refill(rng, ways, lines, order, cuts, stray, lru)
        limit = len(lines) * (1 + len(cuts)) + len(stray) * (1 + ways)
        over += got > limit
        worst[bool(cuts), bool(stray)] = max(worst.get((bool(cuts), bool(stray)), 0), got / limit)
    ck("fetch: a set that fits misses no more often than charged, in 60,000 random runs",
       not over and worst[False, False] == worst[True, False] == 1, (over, worst))
    got = refill(random.Random(1), 2, ["a1", "a2", "a3"], ["a1", "a2", "a3"] * 9, (), (), 0)
    ck("fetch: one line too many, and every access can miss", got > 3, got)

    # start is 7 instructions in one line of 64 bytes, and a wrong path gets one line on.
    costs(miss=100)
    rc, out, b = one("start", more=shape_of())
    # 279, both lines once, and twice (a timer, the measured interrupt) both and 2 more
    ck("fetch: resident lines miss once, and once more for each cut", rc == 0 and
       (b[0]["bound"], b[0]["model"]) == ("1279", "lines+resident+pages") and
       "T=7" in b[0]["assumptions"], (out, b))
    fine = int(b[0]["bound"])
    # Both lines in the only way of the only set. Of 4 turns of 5: entry 1, heads 4 + 20, after
    # the inner branch 4, after the outer 1; wrong paths 2 lines each: 20 + 4 + 1 branches. A fill
    # that can come late evicts the line in use, which is a second miss.
    for times, late in ((1, "yes"), (2, "unknown")):
        rc, out, b = one("start", more=shape_of(sets=1, ways=1, icache_blocking=late))
        ck(f"fetch: a set with too many lines has rule `lines` only, blocking {late}", rc == 0 and
           b[0]["bound"] == str(279 + 100 * (30 + times * 50 + 2 * (1 + 2))), (out, b))
    rc, out, b = one("start")
    plain = b[0]["bound"]  # every one of 1 + 4 + 20 + 20 + 4 + 4 + 1 fetches
    ck("fetch: without the options every fetch misses", plain == str(279 + 5400) and
       b[0]["model"] == "pessimistic" and fine < int(plain), b)
    for name, kw in {"isolation": dict(icache_isolated="unknown", itlb_keeps_page="unknown"),
                     "the wrong paths": dict(fetch_ahead_lines="unknown"),
                     "stray fetches, by leaving them out": dict(leave=("fetch_stray_lines",)),
                     "the line": dict(line="unknown", sets="unknown")}.items():
        rc, out, b = one("start", more=shape_of(**kw))
        ck(f"fetch: nothing known of {name}: the pessimistic bound", rc == 0 and
           (b[0]["bound"], b[0]["model"]) == (plain, "pessimistic") and "is not used" in out,
           (out, b))
    for name, kw in {"replacement": dict(icache_replacement="unknown"),
                     "the sets": dict(sets="unknown")}.items():
        rc, out, b = one("start", more=shape_of(**kw))
        ck(f"fetch: nothing known of {name}: no line is resident", rc == 0 and
           b[0]["model"] == "lines+pages" and int(b[0]["bound"]) > fine, (out, b))
    got = [one("clock", more=shape_of(time_untrapped=x)) for x in ("yes", "unknown")]
    # the whole function is in one line, and a wrong return path may get the next: a cut is 2 + 2
    ck("fetch: a read of time is a cut unless it is known not to trap", [x[0] for x in got] ==
       [0, 0] and int(got[1][2][0]["bound"]) - int(got[0][2][0]["bound"]) == 400 and
       "counts as a trap" in got[1][1] and "counts as a trap" not in got[0][1], got)
    rc, out, b = one("start", more=shape_of(fetch_stray_lines="2"))
    ck("fetch: stray lines cost more", rc == 0 and  # one return: 2 * (1 + 2 ways)
       int(b[0]["bound"]) == fine + 600, (out, b))
    for name, kw in {"random replacement": dict(icache_replacement="random"),
                     "a value without evidence": dict(plain=("icache_isolated",)),
                     "an unknown property": dict(magic="yes"),
                     "a negative count": dict(fetch_ahead_lines="-1"),
                     "a line of 48 bytes": dict(line=48),
                     "3 ways": dict(ways=3)}.items():
        rc, out, _ = one("start", more=shape_of(**kw))
        ck(f"fetch: {name}: exit 2", rc == 2, out)
    ck("fetch: a shape without a model: exit 2", one("start", more=shape_of()[:2])[0] == 2)
    costs(walk=100)
    # The 25 visits of the three labels, where a call could come in from another page, and 2 a cut.
    rc, out, b = one("start", more=shape_of())
    ck("fetch: no walk within a page", rc == 0 and b[0]["bound"] == str(279 + 100 * (25 + 4)),
       (out, b))

    # A sweep: a tick of `start` every 20,000 cycles delays `start`.
    tick = [("*", "irq.tick.burst", 1), ("*", "irq.tick.spacing", 20000),
            ("*", "irq.tick.cost", "@s"), ("*", "irq.tick.delays", "rt"),
            ("L0", "horizon", 10 ** 7)]
    ends, sweep = {}, (0, 100, 300, 500, 1500, 3000, 4000)
    for miss in sweep:
        costs(miss=miss)
        for name, more in (("plain", ()), ("model", shape_of())):
            rc, out, b = one("start", more=more, params=tick)
            ends[name, miss] = b[0]["endpoint"]
            if (rc == 0) != (b[0]["endpoint"] == "rt") or (rc == 1) != ("horizon" in out):
                ends[name, miss] = (rc, out)
    # The tick costs 279 + 54 misses, or 279 + 2 misses and a cut of 4.
    ck("fetch: a sweep converges as long as the ticks cost less than their spacing, no longer",
       ends == {("plain", m): "rt" if 279 + 54 * m < 20000 else "rt-none" for m in
                sweep} | {
                    ("model", m): "rt" if 279 + 6 * m < 20000 else "rt-none" for m in
                    sweep}, ends)
    costs()


# ---- predict.py

def predict():
    res = "config load metric variant test build status unit p50 mad_p50 mad_p50_kind"
    base = [("R0", "L0", "M1", "count", "message", "plain", "ok", "operations", 1000, 0.001, "rel"),
            ("R0", "L0", "M1", "count", "basic", "plain", "ok", "operations", 5000, 0.001, "rel"),
            ("R0", "L0", "M5", "sem", "pair", "plain", "ok", "cycle", 900, 0.02, "rel"),
            ("R0", "L0", "M7", "spin", "count", "plain", "ok", "interrupts", 60, 0, "rel"),
            ("R0", "L0", "M7", "spin", "cycles", "plain", "ok", "cycle", "NA", "-", "-")]
    put("base", res, *base)
    put("plan", "config load metric variant test build applicable",
        *[r[:6] + ("yes",) for r in base], ("R0", "L1", "M1", "-", "-", "-", "no"))
    put("calib", "class median", ("fast", 40), ("fast", 50))
    parts = [("L0", "M1", "count", "message", "lock", 4, 100),
             ("L0", "M1", "count", "message", "rest", 1, 600),
             ("L0", "M1", "count", "basic", "body", 1, 100),
             ("L0", "M5", "sem", "pair", "lock", 2, 100), ("L0", "M7", "spin", "count", "tick", 60, 1)]

    def decomp(*configs):
        """The same rows for each, and a part that only TXM has."""
        put("decomp", "config load metric variant test component invocations cost",
            ("TXM", "L0", "M1", "count", "message", "check:object", 2, 500),
            *[(c, *r) for c in configs for r in parts])
    decomp("R0")
    d = "load metric variant test component d_invocations cost source"
    go = ["predict.py", "--baseline", "base", "--plan", "plan", "--decomposition", "decomp",
          "--costs", "calib", "--deltas", "deltas", "--out", "pred.tsv"]
    put("deltas", d, ("*", "*", "*", "*", "lock", 0, "calib:fast", "K"),
        ("L0", "M7", "spin", "count", "tick", -60, "-", "Q"))
    rc, out = run(*go)
    p = {(r["metric"], r["test"]): r for r in get("pred.tsv")} if rc == 0 else {}
    # message: 1000 * 1000 / (4 * 50 + 600) = 1250. pair: 900 - 2 * 50 = 800.
    ck("predict: throughput, latency, zero, unchanged", rc == 0 and
       [(p[k]["predicted"], p[k]["kind"]) for k in (
           ("M1", "message"), ("M5", "pair"), ("M7", "count"), ("M1", "basic"), ("M7", "cycles"))] ==
       [("1250", "change"), ("800", "change"), ("0", "zero"), ("5000", "unchanged"),
        ("NA", "unchanged")], (out, p))
    ck("predict: every applicable key has a row", len(p) == 5)

    # With the 1000 cycles of TXM's part it would be 1000 * 2000 / 1800 = 1111.
    decomp("TXM", "R0+i")
    rc, out = run(*go)
    ck("predict: the rows of other configurations are left out, and +i is R0", rc == 0 and [
        r["predicted"] for r in get("pred.tsv") if r["test"] == "message"] == ["1250"], out)
    for name, configs, message in (("only other configurations", ("TXM", "R1+i"), "no rows of R0"),
                                   ("both builds", ("R0", "R0+i"), "both builds of R0")):
        decomp(*configs)
        rc, out = run(*go)
        ck(f"predict: a decomposition of {name}: exit 2", rc == 2 and message in out, out)
    decomp("R0")

    def seen(message=1240, pair=790, count=0, basic=5005):
        v = {"message": message, "pair": pair, "count": count, "basic": basic, "cycles": "NA"}
        put("matrix", "config load metric variant test build status p50",
            *[("R1",) + r[1:6] + ("ok", v[r[4]]) for r in base])
        return run("predict.py", "--check", "pred.tsv", "--matrix", "matrix", "--config", "R1",
                   "--out", "verdict")
    ck("predict --check: within 15 % of the change", seen()[0] == 0, seen())
    ck("predict --check: 20 % off: exit 1", seen(message=1200)[0] == 1)
    ck("predict --check: a predicted zero that is not: exit 1", seen(count=1)[0] == 1)
    ck("predict --check: an unchanged key that moved: exit 1", seen(basic=5100)[0] == 1)
    put("deltas", d, ("L0", "M5", "sem", "pair", "lock", 0, 90, "guess"))
    rc, out = run(*go)
    # 20 cycles against 2 * 0.02 * 900 = 36.
    ck("predict: a change within the noise is noise", rc == 0 and [
        r["kind"] for r in get("pred.tsv") if r["metric"] == "M5"] == ["noise"], out)
    for name, row in (("touches no key", ("L9", "*", "*", "*", "lock", 0, 1, "x")),
                      ("has no source", ("*", "*", "*", "*", "lock", 0, 1, "-")),
                      ("needs an unknown class", ("*", "*", "*", "*", "lock", 0, "calib:z", "x"))):
        put("deltas", d, row)
        ck(f"predict: a delta that {name}: exit 2", run(*go)[0] == 2)


# ---- validate.py

def validate(sha):
    cols = "config load metric variant test build profile status unit max elf_sha256"

    def go(t3=300, profile="bounded", elf=sha, unit="cycle", held=14, drop=False, rt=None,
           limits="good*.tsv", test="ist", name="3"):
        rows = [("R0", "L0", "M2", "ist", e, "+i", profile, "ok", unit, v, elf)
                for e, v in (("t1", 0), ("t2", 321), ("t3", t3))]
        rows.append(("R0", "L0", "M6", "irqoff", test, "+i", profile, "ok", "cycle", held, elf))
        if rt is not None:
            rows.append(("R0", "L0", "M4", "ipc", "round-trip", "+i", profile, "ok", unit, rt, elf))
        put("bounded.tsv", cols, *rows)
        put("irqoff.tsv", "config load metric variant test build profile boot class count max p99",
            *[("R0", "L0", "M6", "irqoff", test, "+i", profile, 1, c, 9, v, v)
              for c, v in ((name, 5), (name, held)) + ((("5", 1),) if drop else ())])
        if os.path.exists(f"{tmp}/v.tsv"):
            os.remove(f"{tmp}/v.tsv")
        rc, out = run("validate.py", "--matrix", "bounded.tsv", "--bounds", limits,
                      "--output", "v.tsv")
        return rc, out, {(r["path"], r["endpoint"], r["lock_class"]): r for r in get("v.tsv")} \
            if os.path.exists(f"{tmp}/v.tsv") else {}
    own = "irqoff", "irqoff", LOCK["3"]
    rc, out, v = go()
    ck("validate: maxima at or below the bounds of ipath.py", rc == 0 and
       (v["ist", "trap", "-"]["bound_over_observed"], v["ist", "service", "-"]["bound_over_observed"],
        v[own]["observed"], v[own]["test"]) == ("n/a", "1", "14", "ist"), (out, v))
    rc, out, v = go(t3=334)
    ck("validate: one cycle above: exit 1, and the row is kept", rc == 1 and
       (v["ist", "wake", "-"]["verdict"], v["ist", "wake", "-"]["bound"]) == ("ABOVE", "333"), out)
    ck("validate: a lock class above its bound: exit 1", go(held=15)[0] == 1)
    ck("validate: another ELF: exit 2", go(elf="f" * 64)[0] == 2)
    ck("validate: another unit: exit 2", go(unit="time tick")[0] == 2)
    rc, out, v = go(drop=True)
    ck("validate: a class without a bound: exit 2, and the others are compared", rc == 2 and
       "missing" in out and v[own]["verdict"] == "pass", (out, v))
    ck("validate: a class that is no number: exit 2", go(name="TURNSTILE_OWNER")[0] == 2)
    ck("validate: windows of another run than ist and chan: exit 2", go(test="ipc")[0] == 2)
    shutil.copy(f"{tmp}/good.tsv", f"{tmp}/good2.tsv")
    ck("validate: two bounds for one maximum: exit 2", go()[0] == 2)
    os.remove(f"{tmp}/good2.tsv")
    rc, out, v = go(t3=10 ** 9, profile="performance")
    ck("validate: the performance profile is listed, not compared", rc == 0 and
       {r["verdict"] for r in v.values()} == {"not compared"}, out)
    # partial.tsv: trap and the later stages are parts, class 4 has no bound, rt and class 3 have.
    rc, out, v = go(t3=0, rt=12, limits="partial.tsv")
    ck("validate: parts are incomplete, never passed, and whole bounds are compared", rc == 1 and {
        k: x["verdict"] for k, x in v.items()} == {
            ("ist", "trap", "-"): "incomplete", ("ist", "service", "-"): "incomplete",
            ("ist", "wake", "-"): "incomplete", ("M4", "rt", "-"): "pass", own: "pass"} and
       "W_off" in v["ist", "trap", "-"]["why"] and v["ist", "trap", "-"]["bound"] == "-", (out, v))
    rc, out, v = go(rt=13, limits="partial.tsv")
    ck("validate: M4 is measured as variant ipc, and can fail", rc == 1 and
       v["M4", "rt", "-"]["verdict"] == "ABOVE", (out, v))
    rc, out, v = go(name="4", limits="partial.tsv")
    ck("validate: a class whose bound could not be computed is incomplete", rc == 1 and
       v["irqoff", "irqoff", LOCK["4"]]["verdict"] == "incomplete", (out, v))
    # open.tsv: the only window of class 4 is open, so nothing of it was priced.
    rc, out, v = go(name="4", limits="open.tsv")
    ck("validate: a class with nothing but open windows is incomplete, not another ELF", rc == 1 and
       v["irqoff", "irqoff", LOCK["4"]]["verdict"] == "incomplete", (out, v))


# ---- the names that the scripts, the measurements and the kernel use

def names():
    docs = f"{ROOT}/docs/wcet"
    paths = t.read(f"{docs}/paths.tsv", PATHS.split())
    spec = importlib.util.spec_from_file_location("validate", f"{HERE}/validate.py")
    v = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v)
    with open(f"{ROOT}/kernel/include/lock.h", encoding="utf-8") as f:
        text = re.sub(r"/\*.*?\*/", "", f.read(), flags=re.S)
    enum = re.search(r"enum lock_class \{(.*?)\}", text, re.S)[1].replace("= 0", "").split(",")
    number = {x.strip().removeprefix("LOCK_CLASS_"): str(n) for n, x in enumerate(enum)}
    got = {(r["lock_class"], r["lock_number"]) for r in paths if r["endpoint"] == "irqoff"}
    ck("names: every window has the number of its lock class", len(got) > 15 and all(
        number.get(c, "-") == n and (c in number or c == "RAW") for c, n in got), got)
    ck("names: the two classes of this test", all(number[c] == n for n, c in LOCK.items()))
    stages = {(r["path"], r["endpoint"]) for r in paths}
    with open(f"{ROOT}/scripts/milkv-duo/metrics.tsv", encoding="utf-8") as f:
        keys = {(r["metric"], r["variant"], x) for r in csv.DictReader(
            (x for x in f if not x.startswith("#")), delimiter="\t")
            if "R0" in r["config"].split(",") and r["applicable"] == "yes"
            for x in r["test"].split(",")}
    mine = {k for k in keys if (k[0], k[2]) in v.END}
    ck("names: every test of M2 and M4 has its path and endpoint in paths.tsv", len(mine) >= 7 and
       all((v.PATH.get(k[:2]), v.END[k[0], k[2]]) in stages for k in mine), (mine, stages))
    ck("names: the runs that M6 is read from",
       {k[2] for k in keys if k[:2] == ("M6", "irqoff")} == set(v.IRQOFF), keys)
    with open(f"{docs}/README.md", encoding="utf-8") as f:
        text = f.read()
    _, helped = run("ipath.py", "--help")
    used = re.findall(r"(--[a-z-]+) docs/wcet/(\S+\.tsv)", text)
    ck("names: the documented call of ipath.py uses every table there is", {
        "--paths", "--loops", "--params", "--indirect", "--excluded", "--sites",
        "--cache-model"} == {o for o, _ in used} and all(
            o in helped and os.path.exists(f"{docs}/{f}") for o, f in used), used)
    at = t.read(f"{docs}/sites.tsv", ("elf", "address", "class"))
    with open(f"{docs}/calibration.md", encoding="utf-8") as f:
        text = f.read()
    ck("names: every device class is in the list of what to measure",
       at and all(r["class"] in text for r in at), at)
    try:
        fetch_rules.Shape(f"{tmp}/shape", f"{docs}/cache-model.tsv", "R0")
        ck("names: cache-model.tsv claims nothing without evidence", True)
    except t.Invalid as e:
        ck("names: cache-model.tsv claims nothing without evidence", False, e)
    ck("names: a number is written exactly, or rounded up", [
        t.show(Fraction(x)) for x in ("1/3", "22526135", "2/5")] == ["0.333334", "22526135", "0.4"])


# ---- tables.py loaded_sha() and what gen-tables.py --check makes of it

LOADED = """
    .text
    .globl start
start:
    li      a0, 1
    ret
    .section .rodata
rounds: .dword 4
    .asciz "{commit}"
note: .asciz "at {commit}"
    .data
word: .dword 7
    .bss
    .space {room}
    .section .note.test, "", @progbits
    .ascii "{note}"
"""


def loaded():
    spec = importlib.util.spec_from_file_location("gen_tables", f"{HERE}/gen-tables.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    commit, other = "0123456789ab", "ba9876543210"

    def build(where="a", text=0x10000, change=("", ""), debug="-g", **kw):
        d = f"{tmp}/loaded-{where}"
        os.makedirs(d, exist_ok=True)
        with open(f"{d}/y.S", "w") as f:
            f.write(LOADED.format(**{"commit": commit, "room": 64, "note": "x", **kw}).replace(*change))
        subprocess.run([CC, "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static", debug,
                        f"-Wl,-Ttext={text:#x},-e,start,--no-relax,--build-id=none",
                        "-o", "y.elf", f"{d}/y.S"], check=True, cwd=d)
        with open(f"{d}/y.elf", "rb") as f:
            return hashlib.sha256(f.read()).hexdigest(), gen.t.loaded_sha(
                f"{d}/y.elf", kw.get("commit", commit))

    def table(sha, lsha, entry="10000"):
        row = {c: "-" for c in gen.PATHS}
        return gen.tsv(["made"], gen.PATHS, [{**row, "entry": entry, "sha256": sha,
                                             "loaded_sha256": lsha}])
    first = build()
    same = {"another directory": dict(where="b"), "no debug information": dict(debug="-g0"),
            "a section that is not loaded": dict(note="y")}
    for name, kw in same.items():
        x = build(**kw)
        ck(f"loaded: {name}: another file, the same loaded parts",
           x[0] != first[0] and x[1] == first[1], (first, x))
        ck(f"loaded: {name}: --check says so", gen.compare(table(*first), table(*x)) == "loaded")
    x = build(change=(f'.asciz "{commit}"\nnote', f'.asciz "{other}"\nnote'))
    ck("loaded: a constant that is not this build's commit counts", x[1] != first[1])
    plain = (f'note: .asciz "at {commit}"', "")
    mine, its = build(change=plain), build(change=(f'note: .asciz "at {other}"', ""), commit=other)
    ck("loaded: another commit: the same loaded parts", mine[0] != its[0] and mine[1] == its[1], (mine, its))
    twice = [build(change=(plain[0], f'note: .asciz "{x}"'), commit=x)[1] for x in (commit, other)]
    ck("loaded: the commit in two places counts", twice[0] != twice[1])
    for name, a, b in (("writable data", "word: .dword 7", ".asciz"), ("code", "    ret", "ret\n.asciz")):
        x = [build(change=(a, f'{b} "{c}"\n.balign 8\n'), commit=c)[1] for c in (commit, other)]
        ck(f"loaded: the commit in {name} counts", x[0] != x[1])
    ck("loaded: the commit inside a longer string counts", build(commit=other)[1] != first[1])
    for name, kw in {
            "an instruction": dict(change=("a0, 1", "a0, 2")),
            "a constant": dict(change=("rounds: .dword 4", "rounds: .dword 5")),
            "initialised data": dict(change=("word: .dword 7", "word: .dword 8")),
            "the size of .bss": dict(room=128),
            "an address": dict(text=0x20000)}.items():
        x = build(**kw)
        ck(f"loaded: {name} counts", x[1] != first[1], (first, x))
        ck(f"loaded: {name}: --check fails", not gen.compare(table(*first), table(*x)))
    ck("loaded: the same file", gen.compare(table(*first), table(*first)) == "equal")
    ck("loaded: another address in the table: --check fails",
       not gen.compare(table(*first), table(*first, entry="10004")))
    ck("loaded: a table without the column: --check fails",
       not gen.compare(table(*first).replace("\tloaded_sha256", ""), table(*first)))
    with open(f"{tmp}/short.elf", "wb") as f:
        with open(f"{tmp}/loaded-a/y.elf", "rb") as g:
            f.write(g.read()[:200])
    for path, what in ((f"{tmp}/short.elf", "a cut"), (f"{tmp}/loaded-a/y.S", "no")):
        try:
            gen.t.loaded_sha(path)
            ck(f"loaded: {what} ELF file is refused", False)
        except gen.t.Invalid:
            ck(f"loaded: {what} ELF file is refused", True)
    image = f"{tmp}/image"
    os.makedirs(image)
    got = [gen.commit_of(image)]
    for rev in (commit + "0" * 28, commit + "0" * 28 + "-dirty", "none"):
        with open(f"{image}/build.txt", "w") as f:
            f.write(f"config=R0+i\nrtmux={rev}\n")
        got.append(gen.commit_of(image))
    ck("loaded: only a clean commit is looked for", got == ["", commit, "", ""], got)


WINDOWS = """
    .globl _start
_start:                     # interrupts are on here
    call    outer
    call    taken
    call    caller
    call    plain
    call    knot
    ret
outer:                      # a window, and a second csrci inside it
    addi    sp, sp, -16
    sd      ra, 8(sp)
outer_off:
    csrci   sstatus, 2
    call    lock
    call    inner
    call    unlock
    ld      ra, 8(sp)
    addi    sp, sp, 16
    ret
inner:
inner_off:
    csrci   sstatus, 2
    ret
lock:
    lla     a5, depth
    lbu     a4, 0(a5)
    addiw   a4, a4, 1
    sb      a4, 0(a5)
    ret
unlock:
    lla     a5, depth
    lbu     a4, 0(a5)
    addiw   a4, a4, -1
    zext.b  a4, a4
    sb      a4, 0(a5)
unlock_fork:
    bnez    a4, 1f
unlock_on:
    csrsi   sstatus, 2
unlock_end:
1:  ret
taken:                      # its address is a value, so interrupts can be on
taken_off:
    csrci   sstatus, 2
taken_on:
    csrsi   sstatus, 2
    ret
grab:                       # returns with interrupts off
grab_off:
    csrci   sstatus, 2
    ret
caller:
    mv      s1, ra
caller_call:
    jal     grab
caller_on:
    csrsi   sstatus, 2
    jr      s1
plain:                      # a store that the walk does not understand
    mv      s1, ra
plain_off:
    csrci   sstatus, 2
    lla     a5, depth
    sb      a0, 0(a5)
    call    unlock
    jr      s1
knot:                       # two functions that call each other, one turns interrupts on
    addi    sp, sp, -16
    sd      ra, 8(sp)
knot_off:
    csrci   sstatus, 2
    call    knot_a
    ld      ra, 8(sp)
    addi    sp, sp, 16
    ret
knot_a:
    addi    sp, sp, -16
    sd      ra, 8(sp)
    beqz    a0, 1f
    call    knot_b
1:
knot_on:
    csrsi   sstatus, 2
    ld      ra, 8(sp)
    addi    sp, sp, 16
    ret
knot_b:
    addi    sp, sp, -16
    sd      ra, 8(sp)
    beqz    a1, 1f
    call    knot_a
1:  ld      ra, 8(sp)
    addi    sp, sp, 16
    ret
sized:
    mv      s1, ra
    li      a2, 24
call_24:
    jal     fill
    beqz    a0, 1f
    li      a2, 40
call_40:
    jal     fill
1:  mv      a2, a3
call_any:
    jal     fill
    li      a2, -1
call_neg:
    jal     fill
    jr      s1
fill:
    ret
    .data
    .balign 8
pointer: .dword taken
depth:  .byte 0
"""


def windows():
    """Where a window begins and ends, in the generator."""
    spec = importlib.util.spec_from_file_location("gen_tables", f"{HERE}/gen-tables.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    with open(f"{tmp}/w.S", "w") as f:
        f.write(WINDOWS)
    subprocess.run([CC, "-march=rv64g", "-mabi=lp64d", "-nostdlib", "-static",
                    "-Wl,-Ttext=0x10000,--no-relax", "-o", f"{tmp}/w.elf", f"{tmp}/w.S"],
                   check=True)
    # no compressed instructions, like the kernel
    im = gen.Image(f"{tmp}/w.elf")
    at = im.data_symbols()
    fns = {"_start", "outer", "inner", "lock", "unlock", "taken", "grab", "caller", "plain",
           "knot", "knot_a", "knot_b", "sized", "fill"}
    im.starts = sorted(at[f] for f in fns)  # a label is no function
    pointers = gen.Tables.pointers(im)

    def window():
        w = gen.Window(im, at["depth"], gen.Finder(im.elf, {}))
        w.index(pointers)
        return w
    begins = window().outermost(pointers, set())
    ck("windows: only the one inside another begins none", begins == {
        at[x] for x in ("outer_off", "taken_off", "grab_off", "plain_off", "knot_off")},
       sorted(im.name(a) for a in begins))
    w = window()
    (entry, ends, ways), = (got := w.run(at["outer_off"]))[0]
    ck("windows: it ends at the outermost unlock, and the fork there goes one way",
       not got[1] and entry == at["outer_off"] and ends == {at["unlock_on"]} and
       ways == {(at["unlock_fork"], at["unlock_on"])}, got)
    holds, why, _ = w.run(at["grab_off"])
    ck("windows: one that returns goes on in the caller", not why and [x[:2] for x in holds] == [
        (at["grab_off"], set()), (at["caller_call"], {at["caller_on"]})], (holds, why))
    w.taken = w.taken | {at["grab"]}
    w.ups = {}
    ck("windows: but not when it can be called through a pointer", any(
        "through a pointer" in x for x in w.run(at["grab_off"])[1]))
    ck("windows: a depth that is not known leaves it open", any(
        "depth is not known" in x for x in w.run(at["plain_off"])[1]))
    for first in ("knot_a", "knot_b"):  # the second asks what the first one left behind
        w = window()
        got = [w.call(at[x], 0)[0] for x in (first, {"knot_a": "knot_b"}.get(first, "knot_a"))]
        ck(f"windows: recursion, {first} first: both see the end", got == [{at["knot_on"]}] * 2, got)
    tables = gen.Tables.__new__(gen.Tables)
    tables.before, tables.callers = {}, w.callers
    ask = {"size_at": [("w.S", 1, "-", "N")]}
    for name, calls, want in (("the largest constant", ("call_24", "call_40"), (40, set(), None)),
                              ("one that is not known", ("call_24", "call_any"), (0, set(), "call_any")),
                              ("a negative one", ("call_24", "call_neg"), (0, set(), "call_neg"))):
        im.frames.update({at[x]: [("sized", "w.S", 2)] for x in calls})
        got = tables.sizes(im, at["fill"], {at[x] for x in calls}, set(), ask)
        ck(f"windows: the length of a call: {name}", got == (*want[:2], at.get(want[2])), got)
    im.frames[at["call_any"]] = [("sized", "w.S", 1)]
    got = tables.sizes(im, at["fill"], {at["call_24"], at["call_any"]}, set(), ask)
    ck("windows: the length of a call: one that the source line names", got == (24, {"N"}, None), got)


def main():
    try:
        subprocess.run([CC, "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        print(f"wcet-test: no {CC}", file=sys.stderr)
        return 2
    try:
        calibrate()
        sha = ipath()
        predict()
        validate(sha)
        names()
        loaded()
        windows()
    finally:
        shutil.rmtree(tmp)
    return failed


if __name__ == "__main__":
    sys.exit(main())
