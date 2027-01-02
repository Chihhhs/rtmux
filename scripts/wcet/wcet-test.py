#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test calibrate.py, ipath.py, predict.py and validate.py on made-up numbers.

Every expected figure is worked out by hand in the comment beside it. Needs a
RISC-V GCC (CROSS_COMPILE). Nothing here says anything about the board.
"""

import base64
import binascii
import csv
import hashlib
import importlib.util
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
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
    .globl start, outer, inner, callee, part, twice, again, table, odd, mid, panic, stop, held, held2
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
"""
COSTS = {"alu": 1, "load": 1000, "store": 1000, "branch": 10, "mul": 100, "div": 10 ** 6,
         "csr": 7, "csr:sepc": 5, "sret": 3, "miss": 0, "wb": 0, "walk": 0, "hw": 40}
PATHS = ("config build path segment endpoint lock_class entry exit elf sha256 load irq symbol")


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
    loops = [("x.elf", "outer", "n - 1", "x.S", "-", "A1", "Asserted"),
             ("x.elf", "inner", "n", "x.S", "x.c", "P1", "Proven")]

    def tables(*paths, params=(), loop=loops, indirect=(), sites=(), cache=(), ids=()):
        put("paths", PATHS, *[("R0", "+i") + p + ("-",) * (11 - len(p)) for p in paths])
        put("loops", "elf address bound source evidence_file evidence_id status", *loop)
        rows = ("*", "horizon", 100000), ("*", "n", 1), ("L0", "n", 4), *params
        put("params", "load name value" + " evidence_id" * bool(ids),
            *[r + ((dict(ids).get(r[1], "-"),) if ids else ()) for r in rows])
        put("indirect", "elf address targets", *indirect)
        put("sites", "elf address class", *sites)
        put("cache", "elf address access drops argument", *cache)

    def go():
        rc, out = run("ipath.py", "--config", "R0+i", "--out", "bounds-R0.tsv", "--interference",
                      "steps", *[x for n in ("paths", "loops", "params", "costs", "indirect",
                                             "sites", "cache") for x in (f"--{n}", n)])
        return rc, out, get("bounds-R0.tsv") if rc == 0 else []

    def one(entry, leave="ret", **kw):
        tables(("p", "s", "rt", "-", entry, leave, "x.elf", kw.pop("sha", sha), "L0", "off"), **kw)
        return go()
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
    ck("ipath: a bound over an unknown parameter: exit 2", rc == 2, out)

    irq = [("*", "irq.tick.burst", 1), ("*", "irq.tick.spacing", 200),
           ("*", "irq.tick.cost", "@tick"), ("*", "irq.tick.delays", "ist:service,ist:wake")]
    part = ("x.elf", sha, "L0", "off")
    rows = [("ist", "C_hw", "trap", "-", "calib:hw", "-") + part,
            ("ist", "W_off", "trap", "-", "leaf", "ret") + part,
            ("ist", "W_off", "trap", "-", "callee", "ret") + part,
            ("ist", "C_claim", "service", "-", "stop", "sret") + part,
            ("ist", "C_ready", "wake", "-", "leaf", "ret") + part,
            ("tick", "tick", "source", "-", "leaf", "ret") + part,
            ("ist", "hold", "irqoff", "3", "held", "held_end") + part,
            ("ist", "hold", "irqoff", "4", "held2", "held2_end") + part]
    tables(*rows, params=irq)
    rc, out, b = go()
    got = {x["endpoint"]: x["bound"] for x in b if x["lock_class"] != "4"}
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
                ("ist", "hold", "irqoff", "4", "open:why", "-", "x.elf", sha, "L0", "off", "held2")],
             {"3": "irqoff", "4": "irqoff-part"}),
            ("an open window beside one that is analyzed", rows + [
                ("ist", "hold", "irqoff", "4", "open:why", "-", "x.elf", sha, "L0", "off", "held2")],
             {"3": "irqoff", "4": "irqoff-part"})):
        tables(*use, params=irq)
        rc, out, b = go()
        ck(f"ipath: {name}: a part, no bound", rc == 0 and {
            x["lock_class"]: x["endpoint"] for x in b if x["lock_class"] != "-"} == want, (out, b))
    tables(*rows[:3], ("ist", "W_x", "service", "-", "open:why", "-") + part, *rows[3:], params=irq)
    rc, out, b = go()
    ck("ipath: what is open stays open in the later endpoints", rc == 0 and [
        x["endpoint"] for x in b if x["lock_class"] == "-"] == [
            "trap", "service-part", "wake-part"], (out, b))
    tables(*rows, params=irq[:1] + [("*", "irq.tick.spacing", 12)] + irq[2:])
    rc, out, _ = go()
    ck("ipath: a source that never lets go: exit 1", rc == 1 and "horizon" in out, out)
    return sha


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

    def go(t3=300, profile="bounded", elf=sha, unit="cycle", held=14, drop=False):
        rows = [("R0", "L0", "M2", "ist", e, "+i", profile, "ok", unit, v, elf)
                for e, v in (("t1", 0), ("t2", 321), ("t3", t3))]
        rows.append(("R0", "L0", "M6", "irqoff", "ist", "+i", profile, "ok", "cycle", held, elf))
        put("bounded.tsv", cols, *rows)
        put("irqoff.tsv", "config load metric variant test build profile class max",
            *[("R0", "L0", "M6", "irqoff", "ist", "+i", profile, c, v)
              for c, v in ((3, 5), (3, held)) + (((5, 1),) if drop else ())])
        rc, out = run("validate.py", "--matrix", "bounded.tsv", "--bounds", "good*.tsv",
                      "--output", "v.tsv")
        return rc, out
    rc, out = go()
    v = {r["endpoint"]: r for r in get("v.tsv")} if rc == 0 else {}
    ck("validate: maxima at or below the bounds of ipath.py", rc == 0 and
       (v["trap"]["bound_over_observed"], v["service"]["bound_over_observed"],
        v["irqoff"]["observed"]) == ("n/a", "1", "14"), (out, v))
    rc, out = go(t3=334)
    ck("validate: one cycle above: exit 1, and the row is kept", rc == 1 and any(
        r["verdict"] == "ABOVE" and r["bound"] == "333" for r in get("v.tsv")), out)
    ck("validate: a lock class above its bound: exit 1", go(held=15)[0] == 1)
    ck("validate: another ELF: exit 2", go(elf="f" * 64)[0] == 2)
    ck("validate: another unit: exit 2", go(unit="time tick")[0] == 2)
    rc, out = go(drop=True)
    ck("validate: a class without a bound: exit 2", rc == 2 and "0 bounds" in out, out)
    shutil.copy(f"{tmp}/good.tsv", f"{tmp}/good2.tsv")
    ck("validate: two bounds for one maximum: exit 2", go()[0] == 2)
    os.remove(f"{tmp}/good2.tsv")
    rc, out = go(t3=10 ** 9, profile="performance")
    ck("validate: the performance profile is listed, not compared", rc == 0 and
       {r["verdict"] for r in get("v.tsv")} == {"not compared"}, out)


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
        loaded()
    finally:
        shutil.rmtree(tmp)
    return failed


if __name__ == "__main__":
    sys.exit(main())
