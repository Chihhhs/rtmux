#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test decompose.py with hand-made logs.

Two rounds of the interrupt-preemption test, as TX and as TXM make them, and two
of the cooperative test are written out event by event, with cycles that can be
added up by hand, and so are two of each metric fixture. Every other case breaks one
thing in them.
"""

import base64
import binascii
import csv
import os
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp()
failed = 0

BEGIN, JOIN, END, RELEASE, ENTER, EXIT, OUT, IN = 1, 2, 3, 4, 16, 17, 18, 19
TRAP, SERVICE, SBI, CHECK = 1, 2, 3, 5
T0, T1, REPORT, IRQ = 0x1000, 0x2000, 0x3000, 0x4000    # the thread ids of the kernel
TIMER, EXTERNAL, ECALL = 0x8005, 0x8009, 8


def preemption(at, rid):
    """One round of interrupt-preemption, 1000 cycles; thread 1 runs at first.

    The thread's own code 100 + 60 + 20 + 10, the external trap 100 + 100 around
    the resume, 100; the switches 60 + 40 + 10, the suspend 10 + 90, the timer trap
    40 + 20 around set_timer, 40; the reporting thread 200.
    """
    return ([(at, BEGIN, rid, 1), (at + 150, JOIN, rid, 8), (at + 480, JOIN, rid, 0),
             (at + 995, JOIN, rid, 1), (at + 1000, END, rid, 1)],
            [(at + 100, ENTER, T1, TRAP, EXTERNAL),
             (at + 200, ENTER, T1, SERVICE, 1), (at + 300, EXIT, T1, SERVICE, 1),
             (at + 400, EXIT, T1, TRAP, EXTERNAL), (at + 400, OUT, T1),
             (at + 460, IN, T0, (SERVICE,)),        # it came to rest in its suspend
             (at + 470, EXIT, T0, SERVICE, 2),
             (at + 530, ENTER, T0, SERVICE, 2),
             (at + 620, OUT, T0),
             (at + 660, IN, REPORT, ()),
             (at + 700, ENTER, REPORT, SERVICE, 1), (at + 750, EXIT, REPORT, SERVICE, 1),
             (at + 860, OUT, REPORT),
             (at + 870, IN, T1, ()),
             (at + 890, ENTER, T1, TRAP, TIMER),
             (at + 930, ENTER, T1, SBI, 1), (at + 970, EXIT, T1, SBI, 1),
             (at + 990, EXIT, T1, TRAP, TIMER)])


EXPECTED = {"thread": 190, "trap:s-external": 200, "service:resume": 100, "switch": 110,
            "service:suspend": 100, "trap:s-timer": 60, "sbi:set_timer": 40,
            "other-threads": 200}


def modules(at, rid):
    """The same round on TXM, 1000 cycles; the handler is a thread of the module.

    Three requests are three traps, each with the dispatcher in it and the checks
    and the service in that. Two threads come back into a request that they made
    in the round before.
    """
    waits = (TRAP, SERVICE, SERVICE)
    return ([(at, BEGIN, rid, 1), (at + 360, JOIN, rid, 8), (at + 650, JOIN, rid, 0),
             (at + 900, JOIN, rid, 1), (at + 1000, END, rid, 1)],
            [(at + s, *e) for s, *e in (
                (100, ENTER, T1, TRAP, EXTERNAL),
                (150, ENTER, T1, SERVICE, 4), (200, EXIT, T1, SERVICE, 4),
                (250, EXIT, T1, TRAP, EXTERNAL), (250, OUT, T1),
                (300, IN, IRQ, waits), (320, EXIT, IRQ, SERVICE, 5),
                (330, EXIT, IRQ, SERVICE, 6), (350, EXIT, IRQ, TRAP, ECALL),
                (400, ENTER, IRQ, TRAP, ECALL), (420, ENTER, IRQ, SERVICE, 6),
                (430, ENTER, IRQ, CHECK, 1), (460, EXIT, IRQ, CHECK, 1),
                (470, ENTER, IRQ, SERVICE, 1), (500, EXIT, IRQ, SERVICE, 1),
                (510, EXIT, IRQ, SERVICE, 6), (520, EXIT, IRQ, TRAP, ECALL),
                (540, ENTER, IRQ, TRAP, ECALL), (550, ENTER, IRQ, SERVICE, 6),
                (560, ENTER, IRQ, SERVICE, 5), (580, OUT, IRQ),
                (600, IN, T0, waits), (610, EXIT, T0, SERVICE, 2),
                (620, EXIT, T0, SERVICE, 6), (630, EXIT, T0, TRAP, ECALL),
                (700, ENTER, T0, TRAP, ECALL), (720, ENTER, T0, SERVICE, 6),
                (740, ENTER, T0, CHECK, 1), (760, EXIT, T0, CHECK, 1),
                (770, ENTER, T0, SERVICE, 2), (800, OUT, T0), (850, IN, T1, ()))])


# 100 + 50 + 20 + 70 + 150; 10 + 10 + 10 + 10 + 10 + 10 + 20 + 10; 20 + 20 + 10 + 10 + 10 + 20
MODULES = {"thread": 390, "service:module_dispatch": 90, "trap:ecall-u": 90,
           "trap:s-external": 100, "service:put": 50, "service:get": 40, "service:resume": 30,
           "service:suspend": 40, "check:object": 50, "switch": 120}


def cooperative(at, rid):
    """One round of 500 cycles: five relinquishes, each 20 in, 30 switch, 30 out."""
    op, k = [(at, BEGIN, rid, 0)], []
    for i in range(5):
        here, there, s = 0x100 * (i + 1), 0x100 * ((i + 1) % 5 + 1), at + 100 * i
        k += [(s + 10, ENTER, here, SERVICE, 3), (s + 30, OUT, here),
              (s + 60, IN, there, (SERVICE,)), (s + 90, EXIT, there, SERVICE, 3)]
        op.append((s + 95, JOIN, rid, (i + 1) % 5))
    return op + [(at + 500, END, rid, 0)], k


# One round of each metric fixture; the ids of its threads are T0 and T1, and KTIMER
# is the one in which ThreadX wakes the sleepers. The fixture measured SPANS.
KTIMER, LOAD = 0x5000, 0x6000
RATE = 40               # cycles to the time tick


def m2(at, rid):
    return ([(at, BEGIN, rid, 0), (at + 150, JOIN, rid, 8), (at + 400, END, rid, 1)],
            [(at + 100, ENTER, T0, TRAP, EXTERNAL),
             (at + 200, ENTER, T0, SERVICE, 4), (at + 260, EXIT, T0, SERVICE, 4),
             (at + 300, EXIT, T0, TRAP, EXTERNAL), (at + 300, OUT, T0),
             (at + 350, IN, T1, (SERVICE,)), (at + 370, EXIT, T1, SERVICE, 5)])


def m3(at, rid, runs=0):
    """Nothing runs at the deadline, or load L1 does. The release is filed after the
    end, 20 time ticks later."""
    return ([(at + 720, END, rid, 0), (at + 800, RELEASE, rid, 8, 800 // RATE)],
            [(at + 200, ENTER, runs, TRAP, TIMER),
             (at + 240, ENTER, runs, SBI, 1), (at + 300, EXIT, runs, SBI, 1),
             (at + 360, EXIT, runs, TRAP, TIMER)] + [(at + 360, OUT, runs)] * (runs != 0) +
            [(at + 400, IN, KTIMER, ()), (at + 500, OUT, KTIMER),
             (at + 560, IN, T0, (SERVICE,)), (at + 600, EXIT, T0, SERVICE, 2)])


def m3_loaded(at, rid):
    return m3(at, rid, LOAD)


def m4(at, rid):
    return ([(at, BEGIN, rid, 0), (at + 130, JOIN, rid, 1), (at + 370, END, rid, 0)],
            [(at + 20, ENTER, T0, SERVICE, 4), (at + 60, OUT, T0),
             (at + 100, IN, T1, (SERVICE,)), (at + 120, EXIT, T1, SERVICE, 5),
             (at + 150, ENTER, T1, SERVICE, 4), (at + 200, EXIT, T1, SERVICE, 4),
             (at + 210, ENTER, T1, SERVICE, 5), (at + 240, OUT, T1),
             (at + 280, IN, T0, ()), (at + 300, EXIT, T0, SERVICE, 4),
             (at + 320, ENTER, T0, SERVICE, 5), (at + 350, EXIT, T0, SERVICE, 5)])


def m5(at, rid):
    return ([(at, BEGIN, rid, 0), (at + 200, END, rid, 0)],
            [(at + 20, ENTER, T0, SERVICE, 5), (at + 90, EXIT, T0, SERVICE, 5),
             (at + 110, ENTER, T0, SERVICE, 4), (at + 190, EXIT, T0, SERVICE, 4)])


def m7(at, rid):
    """The begin has the stamp of the trap entry."""
    return ([(at, BEGIN, rid, 8), (at + 150, END, rid, 8)],
            [(at, ENTER, T0, TRAP, TIMER),
             (at + 40, ENTER, T0, SBI, 1), (at + 100, EXIT, T0, SBI, 1),
             (at + 180, EXIT, T0, TRAP, TIMER)])


# mode: the round, metric, variant, test, the word of a sample, what it holds, parts
WAKE = {"release": 200, "trap:s-timer": 100, "sbi:set_timer": 60, "switch": 100,
        "timer-thread": 100, "service:suspend": 40, "thread": 120}
FIXTURES = {
    "m2-gpio": (m2, "M2", "isr", "t3", 4, 400,
                {"thread": 130, "trap:s-external": 140, "service:put": 60, "switch": 50,
                 "service:get": 20}),
    "m3-wake": (m3, "M3", "wake", "late", 4, 720 // RATE, WAKE),
    "m4-ipc": (m4, "M4", "ipc", "round-trip", 4, 370,
               {"thread": 20 + 30 + 10 + 20 + 20, "service:put": 40 + 50 + 20,
                "service:get": 20 + 30 + 30, "switch": 80}),
    "m5-sem": (m5, "M5", "sem", "pair", 4, 200,
               {"thread": 50, "service:get": 70, "service:put": 80}),
    "m7-spin": (m7, "M7", "spin", "cycles", 1, 150, {"trap:s-timer": 90, "sbi:set_timer": 60}),
}


def encode(kernel):
    """The value of a record is what its context had open before it."""
    out, stack, parked = [], [], {}
    for e in kernel:
        stamp, kind, thread = e[:3]
        cls, detail = e[3:5] if kind in (ENTER, EXIT) else (0, 0)
        if kind == IN:
            stack = list(parked.get(thread, e[3]))
        value = int.from_bytes(bytes(stack), "big")
        if kind == ENTER:
            stack.append(cls)
        elif kind == EXIT and stack:
            stack.pop()
        elif kind == OUT:
            parked[thread], stack = stack, []
        out.append([stamp, value, thread, kind, cls, detail])
    return out


def log(test, op, kernel, totals, *, board="virt", every=1, sampled=None, rounds=None,
        dropped=(0, 0), unbalanced=0, config="TX+t", cycles=40000, more="", extra=(),
        records=(), prefix="tm-"):
    n = len([r for r in op if r[1] == END]) if sampled is None else sampled
    streams = (("operation", [(s, i, sum(x), k, 0, c) for s, k, i, c, *x in op], dropped[0], 0),
               ("kernel", kernel, dropped[1], unbalanced))
    out = [f"image: config={config} build=x", f"ThreadX {prefix}{test}: BEGIN"]
    out += [f"Time Period Total:  {x}" for x in totals]
    out += [f"TRACE begin format=1 sample_every={every} warmup=64 operations={n} sampled={n} "
            f"rounds={rounds if rounds is not None else 100} cycles={cycles} time_ticks=1000",
            f"TRACE run system={config[:-2]} board={board} clock=cycle mode={prefix}{test}{more}",
            *extra,
            "TRACE name class=2 detail=1 name=resume", "TRACE name class=2 detail=2 name=suspend",
            "TRACE name class=2 detail=3 name=relinquish",
            "TRACE name class=2 detail=4 name=put", "TRACE name class=2 detail=5 name=get",
            "TRACE name class=2 detail=6 name=module_dispatch",
            "TRACE name class=5 detail=1 name=object",
            "TRACE name class=3 detail=1 name=set_timer"]
    for name, entries, lost, bad in streams:
        out.append(f"TRACE stream name={name} hart=0 records={len(entries)} capacity=4096 "
                   f"dropped={lost} unbalanced={bad}")
        blocks = 0
        for i in range(0, len(entries), 170):
            part = b"".join(struct.pack("<QQIBBH", *r) for r in entries[i:i + 170])
            out += ["R " + base64.b64encode(part[j:j + 57]).decode()
                    for j in range(0, len(part), 57)]
            out.append(f"C {blocks} {binascii.crc32(part):08x}")
            blocks += 1
        out.append(f"TRACE stream-end name={name} blocks={blocks}")
    return out + ["TRACE end", *records, f"ThreadX {prefix}{test}: PASS", ""]


def rounds_of(make, period, ids=(65, 66)):
    op, kernel = [], []
    for i, rid in enumerate(ids):
        o, k = make(5000 + i * period, rid)
        op += o
        kernel += k
    return op, kernel


def preemption_log(change=None, make=preemption, **kw):
    """The log of two good rounds, after change(op, kernel) on the records."""
    op, kernel = rounds_of(make, kw.pop("period", 1000), kw.pop("ids", (65, 66)))
    kernel = encode(kernel)
    if change:
        change(op, kernel)
    kw.setdefault("sampled", 2)
    return log("interrupt-preemption", op, kernel, [100], **kw)


def samples(metric, word, values, unit="cycle", warmup=1, variant="-"):
    """What a fixture prints after its loop: one sample for each round after warmup."""
    rows = [[i] + [0xffffffff] * 4 for i in range(len(values))]
    for r, v in zip(rows, values):
        r[word] = v & 0xffffffff
    part = b"".join(struct.pack("<5I", *r) for r in rows)
    return [f"RECORDS begin metric={metric} variant={variant} count={len(rows)} warmup={warmup} "
            f"unit={unit}"] + \
        ["R " + base64.b64encode(part[j:j + 57]).decode() for j in range(0, len(part), 57)] + \
        [f"C 0 {binascii.crc32(part):08x}", f"RECORDS end metric={metric} blocks=1"]


TIMER_THREAD = f"TRACE thread id={KTIMER} priority=0 role=timer"
TICKS = f"TRACE rate cycles={RATE * 1000} time_ticks=1000"


def fixture(mode, change=None, *, load="L0", values=None, make=None, ids=(3, 4), count=4,
            extra=(TIMER_THREAD, TICKS), **kw):
    """The log of rounds 3 and 4 of a fixture, whose samples 0 to 3 are rounds 2 to 5."""
    round_of, metric, _, _, word, span, _ = FIXTURES[mode]
    op, kernel = rounds_of(make or round_of, kw.pop("period", 1000), ids)
    kernel = encode(kernel)
    if change:
        change(op, kernel)
    kw.setdefault("sampled", 2)
    kw.setdefault("rounds", 5)
    kw.setdefault("records", samples(metric, word, values or [span] * count,
                                     "time" if metric == "M3" else "cycle"))
    return log(mode, op, kernel, [], more=f" metric={metric} load={load}", prefix="", extra=extra,
               **kw)


def plain(name, mode, value, load="L0"):
    """The log of the same fixture without a trace, in <tmp>/<name>."""
    _, metric, variant, _, word, _, _ = FIXTURES[mode]
    os.makedirs(f"{tmp}/{name}", exist_ok=True)
    with open(f"{tmp}/{name}/{mode}-{load}.log", "w") as f:
        f.write("\n".join(["image: config=TX build=x", f"ThreadX {mode}: BEGIN"] +
                          [f"LOAD {load} instret=5"] * (load != "L0") +
                          samples(metric, word, [value] * 3, "time" if metric == "M3" else "cycle",
                                  variant=variant) + [f"ThreadX {mode}: PASS", ""]))
    return "--untraced", f"{tmp}/{name}"


def case(name, code, message, lines, *args, test="interrupt-preemption", plan=None):
    """lines: a log, or several."""
    global failed
    shutil.rmtree(f"{tmp}/in", ignore_errors=True)
    os.makedirs(f"{tmp}/in/boot")
    for i, each in enumerate(lines if isinstance(lines[0], list) else [lines]):
        with open(f"{tmp}/in/boot/{i}.log", "w") as f:
            f.write("\n".join(each))
    if plan:
        with open(f"{tmp}/in/plan.tsv", "w") as f:
            f.write("config load metric variant test build boots applicable sample_every\n"
                    .replace(" ", "\t") + "".join("\t".join(x.split()) + "\n" for x in plan))
    r = subprocess.run([sys.executable, "-B", f"{HERE}/decompose.py", "--input", f"{tmp}/in",
                        "--output", f"{tmp}/d.tsv", *(("--tests", test) if test else ()), *args],
                       capture_output=True, text=True, check=False)
    out = r.stdout + r.stderr
    ok = r.returncode == code and message in out
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(f"exit {r.returncode}, not {code} with '{message}'\n{out[-1500:]}")
    return ok


def check(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(detail)


def table(name="d.tsv"):
    with open(f"{tmp}/{name}", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def metrics():
    with open(f"{HERE}/../milkv-duo/metrics.tsv", newline="") as f:
        return list(csv.DictReader((x for x in f if x[0] != "#"), delimiter="\t"))


def good():
    case("a whole trace", 0, "unverified", preemption_log())
    got = {r["component"]: round(float(r["invocations"]) * float(r["cost"]), 2) for r in table()}
    check("every cycle is in the part it belongs to",
          got == EXPECTED and sum(got.values()) == 1000, got)
    calls = {r["component"]: float(r["invocations"]) for r in table()}
    check("calls, without those of other threads",
          calls == {"thread": 1, "trap:s-external": 1, "service:resume": 1, "switch": 3,
                    "service:suspend": 1, "trap:s-timer": 1, "sbi:set_timer": 1,
                    "other-threads": 1}, calls)
    s = table("d-summary.tsv")[0]
    check("kernel entries: two traps and a suspend, not the resume in the handler",
          s["kernel_entries_per_op"] == "3" and s["cycles_per_op"] == "1000", s)
    planned = {(m, v) for r in metrics() for m in [r["metric"]] for v in r["variant"].split(",")}
    check("metrics.tsv has the metric and the variant, or predict.py would find no key",
          {(r["metric"], r["variant"]) for r in table()} <= planned, table()[0])
    case("a whole trace of the modules", 0, "TXM L0 interrupt-preemption",
         preemption_log(make=modules, config="TXM+t"))
    got = {r["component"]: round(float(r["invocations"]) * float(r["cost"]), 2) for r in table()}
    check("requests, dispatcher, checks and services", got == MODULES and
          sum(got.values()) == 1000, got)
    s = table("d-summary.tsv")[0]
    check("kernel entries: three requests and a trap, not what is inside them",
          (s["config"], s["kernel_entries_per_op"]) == ("TXM", "4"), s)
    op, kernel = rounds_of(cooperative, 520)
    case("a service that was entered before the round", 0, "",
         log("cooperative", op, encode(kernel), [500]), test="cooperative")
    got = {r["component"]: (float(r["invocations"]), float(r["cost"])) for r in table()}
    check("a round of five counts is divided by five",
          got == {"thread": (1, 20), "service:relinquish": (1, 50), "switch": (1, 30)}, got)
    check("the window holds the time between rounds",
          table("d-summary.tsv")[0]["window_cycles_per_op"] == "102", table("d-summary.tsv"))

    def swap(op, _):
        op[1], op[2] = op[2], op[1]
    case("two records in the slots of each other", 0, "", preemption_log(swap))
    case("sampling every 64th round", 0, "", preemption_log(ids=(128, 192), every=64))


def dropped():
    case("a dropped kernel record", 1, "1 records of the kernel stream were dropped",
         preemption_log(dropped=(0, 1)))
    case("a dropped operation record", 1, "3 records of the operation stream were dropped",
         preemption_log(dropped=(3, 0)))


def unbalanced():
    case("frames that the target found unbalanced", 1, "counted 2 unbalanced",
         preemption_log(unbalanced=2))
    for i, e in enumerate(preemption(0, 0)[1]):
        kind = {ENTER: "enter", EXIT: "exit", OUT: "switch out", IN: "switch in"}[e[1]]
        case(f"kernel record {i} is missing, {kind}", 1, "unbalanced stack",
             preemption_log(lambda _, k, i=i: k.pop(i)))
    for i, e in enumerate(modules(0, 0)[1]):
        kind = {ENTER: "enter", EXIT: "exit", OUT: "switch out", IN: "switch in"}[e[1]]
        case(f"modules: kernel record {i} is missing, {kind}", 1, "unbalanced stack",
             preemption_log(lambda _, k, i=i: k.pop(i), make=modules))

    def other(field, value, i):
        def change(_, k):
            k[i][field] = value
        return change
    case("an exit from another class", 1, "unbalanced stack", preemption_log(other(4, SBI, 2)))
    case("an exit from another service", 1, "service 1 exits as 2", preemption_log(other(5, 2, 2)))
    case("an event of the wrong thread", 1, "unbalanced stack", preemption_log(other(2, T0, 1)))
    # Thread 1 left with nothing open in this round.
    case("a thread that comes back with other frames", 1, "came back with 2",
         preemption_log(other(1, SERVICE, 13)))
    case("a stamp that goes back", 1, "goes back", preemption_log(other(0, 4000, 3)))

    def leave_open(op, k):
        k.append([op[-1][0] - 2, 0, T1, ENTER, SERVICE, 1])
    case("a frame still open at the end", 1, "unbalanced stack", preemption_log(leave_open))


def ids():
    def drop(i):
        return lambda op, _: op.pop(i)

    def put(i, *r):
        return lambda op, _: op.insert(i, r)
    case("an id that never ends", 1, "65 is unmatched: 66 begins before", preemption_log(drop(4)))
    case("the last id never ends", 1, "66 is unmatched: it never ends", preemption_log(drop(9)))
    case("an id that never begins", 1, "65 is unmatched: it joins", preemption_log(drop(0)))
    case("a handoff that got lost", 1, "65 is unmatched: it passed through contexts [8, 1]",
         preemption_log(drop(2)))
    case("an id that begins twice", 1, "65 is doubled: it begins twice",
         preemption_log(put(1, 5005, BEGIN, 65, 1)))
    case("an id that comes back later", 1, "65 is doubled: it begins twice",
         preemption_log(ids=(65, 65)))
    case("a handoff that came twice", 1, "65 is doubled: it joins context 0 twice",
         preemption_log(put(3, 5500, JOIN, 65, 0)))
    case("an id that ends twice", 1, "65 is doubled: it ends while no id",
         preemption_log(put(5, 6000, END, 65, 1), period=1100))
    case("an id of another round", 1, "77 is unmatched", preemption_log(put(3, 5500, JOIN, 77, 0)))
    case("an id left out", 1, "66 is unmatched: 67 follows 65", preemption_log(ids=(65, 67)))
    case("fewer rounds than asked for", 1, "2 whole rounds", preemption_log(sampled=3))
    case("rounds that the test did not count", 1, "the test counted 100",
         preemption_log(rounds=102))


def damaged():
    whole = preemption_log()
    case("a log that is cut short", 2, "cut short", whole[:-3])
    case("a line of a block is missing", 2, "is damaged",
         [x for i, x in enumerate(whole) if i != whole.index("TRACE end") - 4])
    case("a flipped character", 2, "is damaged",
         [x.replace("R iB", "R iC", 1) if x.startswith("R iB") else x for x in whole])
    case("no trace of a test", 2, "no trace of TX L0 basic", whole, test="interrupt-preemption,basic")
    case("a traced image without a trace", 2, "printed no trace", whole[:3])
    i = whole.index("TRACE end")
    case("a run that failed", 1, "CASE x FAIL", whole[:i + 1] + ["CASE x FAIL"] + whole[i + 1:])


def parts_of(rows):
    return {r["component"]: round(float(r["invocations"]) * float(r["cost"]), 2) for r in rows}


def fixtures():
    """M2 to M5 and M7: whole traces, and one that breaks each rule of theirs."""
    for mode, (_, metric, variant, test, _, span, parts) in FIXTURES.items():
        cycles = span * RATE if metric == "M3" else span
        case(f"{mode}: a whole trace", 0, "parts 0.00% off", fixture(mode), test=test)
        rows, s = table(), table("d-summary.tsv")[0]
        check(f"{mode}: every cycle is in the part it belongs to",
              parts_of(rows) == parts and sum(parts.values()) == cycles, parts_of(rows))
        check(f"{mode}: the key is that of metrics.tsv, and the fixture's stamps agree",
              {(r["load"], r["metric"], r["variant"], r["test"]) for r in rows} ==
              {("L0", metric, variant, test)} and s["measured_cycles_per_op"] == str(cycles) and
              any(metric == r["metric"] and variant in r["variant"].split(",") and
                  test in r["test"].split(",") and "TX" in r["config"].split(",")
                  for r in metrics()), s)
        case(f"{mode}: the last id never ends", 1, "4 is unmatched",
             fixture(mode, lambda op, _: op.remove([x for x in op if x[1] == END][1])), test=test)
        case(f"{mode}: a kernel record is missing", 1,
             "timer interrupt" if metric in ("M3", "M7") else "unbalanced",
             fixture(mode, lambda _, k: k.pop(0)), test=test)
        case(f"{mode}: a dropped record", 1, "were dropped", fixture(mode, dropped=(0, 1)),
             test=test)
        case(f"{mode}: more rounds than samples", 1, "4 samples after 1, 6 rounds",
             fixture(mode, rounds=6), test=test)
    case("m3-wake: load L1 runs at the deadline", 0, "TX L1 M3",
         fixture("m3-wake", make=m3_loaded, load="L1"), test="late")
    check("the interrupt of the load is a part, and not another thread's",
          parts_of(table()) == WAKE, parts_of(table()))

    def put(i, *r):
        return lambda op, _: op.insert(i, r)

    def drop(i):
        return lambda op, _: op.pop(i)

    def replace(stream, i, **kw):
        names = ("stamp", "kind", "id", "context", "ticks") if stream == 0 else \
            ("stamp", "value", "thread", "kind", "class", "detail")

        def change(*streams):
            r = list(streams[stream][i])
            for k, v in kw.items():
                r[names.index(k)] = v
            streams[stream][i] = type(streams[stream][i])(r)
        return change

    def wrong(name, mode, message, change=None, code=1, **kw):
        case(f"{mode}: {name}", code, message, fixture(mode, change, **kw),
             test=FIXTURES[mode][3])
    # A round that is handed on and does not come back.
    wrong("the ISR did not get the id", "m2-gpio", "3 is unmatched: it passed through contexts []",
          drop(1))
    wrong("it ends in the context that began it", "m2-gpio", "ends in context 0, not 1",
          replace(0, 2, context=0))

    def other_thread(_, k):
        for i in (12, 13):
            k[i][2] = REPORT
    wrong("it ends in another thread than before", "m2-gpio", "context 1 moved", other_thread)
    # A round that begins at a deadline.
    wrong("the deadline is after its interrupt", "m3-wake",
          "3: the round does not begin with the timer interrupt", replace(0, 1, ticks=10))
    wrong("a deadline that was not filed", "m3-wake", "3 is unmatched: it ends while no id",
          drop(1))
    wrong("a deadline that was filed twice", "m3-wake", "3 is doubled: it begins twice",
          put(2, 5900, RELEASE, 3, 8, 22))
    wrong("another interrupt comes first", "m3-wake", "does not begin with the timer interrupt",
          replace(1, 0, detail=EXTERNAL))
    wrong("no rate", "m3-wake", "no TRACE rate", code=2, extra=(TIMER_THREAD,))
    wrong("a counter that stood still", "m3-wake", "stood still", code=2,
          extra=(TIMER_THREAD, "TRACE rate cycles=0 time_ticks=1000"))
    wrong("the timer thread is not named", "m3-wake", "role=timer", code=2, extra=(TICKS,))

    def no_timer(_, k):
        del k[4:6]
    wrong("the timer thread did not run", "m3-wake", "the timer thread ran 0 times", no_timer)
    # An id that travels in the message.
    wrong("the server did not post", "m4-ipc", "3 is unmatched: it passed through contexts []",
          drop(1))
    wrong("the server posted twice", "m4-ipc", "3 is doubled: it joins context 1 twice",
          put(2, 5140, JOIN, 3, 1))
    wrong("the server got another message", "m4-ipc", "9 is unmatched: it joins",
          replace(0, 1, id=9))
    # A round that is one interrupt.
    wrong("the begin is before the trap", "m7-spin", "begins 10 cycles before its trap",
          replace(0, 0, stamp=4990))
    wrong("the interrupt of another source", "m7-spin", "does not begin with the timer interrupt",
          replace(1, 0, detail=EXTERNAL))

    def late_end(op, _):
        op[1] = (5190, END, 3, 8)
    wrong("it ends after its trap", "m7-spin", "unbalanced stack: the round ends", late_end)
    wrong("a deadline in a round that has none", "m5-sem", "record type 4", code=2,
          change=put(2, 5300, RELEASE, 3, 8, 1))
    # The samples that belong to the rounds.
    wrong("a round of the warm-up was traced", "m5-sem", "no sample belongs to id 1", ids=(1, 2))
    wrong("no samples", "m5-sem", "0 sets of samples", code=2, records=())
    wrong("a sample without the span", "m5-sem", "lacks the span pair", code=2,
          values=[200, 0xffffffff, 200, 200])

    def both(a, b):
        return [fixture("m3-wake"), fixture("m3-wake", make=m3_loaded, load="L1"),
                fixture("m5-sem", every=a, ids=(4, 4 + a)),
                fixture("m5-sem", every=b, ids=(4, 4 + b))]
    case("two loads and two densities in one directory", 2, "boots differ in board or --sample-every",
         both(1, 2), test=None)
    case("two loads are two keys", 0, "TX L1 M3", both(1, 1), test=None)
    check("each with its own rows", {r["load"] for r in table() if r["metric"] == "M3"} ==
          {"L0", "L1"} and len(table("d-summary.tsv")) == 3, table("d-summary.tsv"))
    plan = ["TX L0 M3 wake late +t 1 yes 1", "TX L0 M5 sem pair +t 1 yes 1",
            "TX L0 M5 sem get +t 1 no 1"]
    logs = [fixture("m3-wake"), fixture("m5-sem")]
    case("all that the plan names", 0, "TX L0 M5", logs, test=None, plan=plan)
    case("a key of the plan has no trace", 2, "no trace of TX L0 M5", logs[:1], test=None,
         plan=plan)
    case("a boot of the plan is missing", 2, "planned were 2 at 1", logs, test=None,
         plan=[plan[0], "TX L0 M5 sem pair +t 2 yes 1"])
    case("another density than planned", 2, "planned were 1 at 8", logs, test=None,
         plan=[plan[0], "TX L0 M5 sem pair +t 1 yes 8"])
    case("a trace that the plan does not have", 2, "is not in its plan", logs, test=None,
         plan=plan[:1])


def fixture_criteria():
    def board(mode, name, code, message, traced, *args, **kw):
        case(f"C906 {mode}: {name}", code, message, fixture(mode, board="c906", **traced), *args,
             test=FIXTURES[mode][3], **kw)
    for mode, f in FIXTURES.items():
        board(mode, "both within 5 %", 0, "pass", {}, *plain(f"p-{mode}", mode, f[5]))
    board("m5-sem", "the parts are 9 % above the fixture's stamps", 1, "the parts 8.70% off",
          {"values": [184] * 4}, *plain("p1", "m5-sem", 184))
    board("m5-sem", "the traced rounds are 11 % slow", 1, "the traced run 11.11% off", {},
          *plain("p2", "m5-sem", 180))
    # The rounds in between are fast; that must not hide the traced ones.
    slow = {"values": [180] + [200] * 2 + [180] * 6, "rounds": 10}
    board("m5-sem", "slow traced rounds among fast ones", 1, "the traced run 11.11% off", slow,
          *plain("p2", "m5-sem", 180))
    check("the median of all samples is in the summary",
          table("d-summary.tsv")[0]["all_samples_error"] == "0.00%", table("d-summary.tsv"))
    board("m3-wake", "the plain run of another load is not taken", 2, "no untraced run",
          {"make": m3_loaded, "load": "L1"}, *plain("p3", "m3-wake", 18))
    plain("p3", "m3-wake", 30, "L1")
    board("m3-wake", "the plain run of the load", 1, "the traced run 40.00% off",
          {"make": m3_loaded, "load": "L1"}, "--untraced", f"{tmp}/p3")


def criteria():
    def plain(count):
        os.makedirs(f"{tmp}/plain", exist_ok=True)
        with open(f"{tmp}/plain/a.log", "w") as f:      # 40 cycles to the tick
            f.write("image: config=TX build=x\nThreadX tm-interrupt-preemption: BEGIN\n"
                    f"interval: time_ticks=1000000\nTime Period Total:  {count}\n")
        return "--untraced", f"{tmp}/plain"
    case("C906, both within 5 %", 0, "pass", preemption_log(board="c906"), *plain(40000))
    case("C906, the parts are 9 % short", 1, "the parts 9.09% off",
         preemption_log(board="c906", period=1200), *plain(37000))
    case("C906, the traced run is 11 % slow", 1, "double --sample-every",
         preemption_log(board="c906"), *plain(44444))
    case("C906 without the plain run", 2, "no untraced run", preemption_log(board="c906"))
    case("QEMU is printed and not judged", 0, "unverified", preemption_log(period=1200),
         *plain(80000))


SOURCE = """
void first(void)
{
    while (1) {
        TM_OPERATION_BEGIN(0);
        TM_OPERATION_PASS(0, 1);

        /* The first action. */
        go(1);
        count++;
        TM_OPERATION_END(0);
    }
}

void second(void)
{
    TM_OPERATION_TAKE(1);
    stop();
}
"""


FIXTURE_SOURCE = """
#ifdef TM_TRACE
static struct tm_operation_box box;
#endif

static void done(unsigned long cause)
{
    if (cause)
        return;
    sample[n].d1 = span(rdcycle() - entry);
    TM_OPERATION_END(TM_OPERATION_HANDLER);
    TM_OPERATION_BEGAN(TM_OPERATION_HANDLER, entry);
    TM_OPERATION_ARM(TM_OPERATION_HANDLER);
}

static VOID spin(ULONG input)
{
    TM_OPERATION_ARM(TM_OPERATION_HANDLER);
    trap_done = done;
    if (TM_OPERATION_FINISH())
        stop(1);
}
"""
SERVER_SOURCE = """
static VOID client(ULONG input)
{
    for (;;)
    {
        TM_OPERATION_BEGIN(0);
        t0 = rdcycle();
        send();
        t3 = rdcycle();
        TM_OPERATION_END(0);
        TM_OPERATION_COLLECT(1, &box);
    }
    if (TM_OPERATION_FINISH())
        stop(1);
}
static VOID server(ULONG input)
{
    TM_OPERATION_POST(1, &box, operation_of(m));
}
"""
HANDED_SOURCE = """
static void isr(void)
{
    TM_OPERATION_TAKE(TM_OPERATION_HANDLER);
    TM_OPERATION_PASS(TM_OPERATION_HANDLER, 1);
    put();
}
static VOID woken(ULONG input)
{
    t3 = rdcycle();
    TM_OPERATION_ARRIVE(1);
}
static VOID fire(ULONG input)
{
    TM_OPERATION_BEGIN(0);
    TM_OPERATION_PASS(0, TM_OPERATION_HANDLER);
    t0 = rdcycle();
    if (TM_OPERATION_FINISH())
        stop(1);
}
"""
SLEEP_SOURCE = """
static VOID wake(ULONG input)
{
    TM_OPERATION_ARM(0);
    sleep(1);
    now = rdtime();
    TM_OPERATION_END(0);
    TM_OPERATION_RELEASE(TM_OPERATION_HANDLER, due());
    if (TM_OPERATION_FINISH())
        stop(1);
}
"""
COLUMNS = ("metric", "variant", "test", "systems", "mode", "kind", "source", "counts", "begin",
           "first_action", "end", "last_action", "joins", "contexts", "handoff")


def fixture_sources():
    """A mark of a fixture that is missing or stands elsewhere."""
    os.makedirs(f"{tmp}/tx", exist_ok=True)
    handed = ("M2", "isr", "t3", "TX", "m", "mail", "THREADX_ROOT/f.c", 1, 0, "t0 = rdcycle();", 1,
              "t3 = rdcycle();", "8", "0=fire,8=isr,1=woken", "-")
    sleep = ("M3", "wake", "late", "TX", "m", "release", "THREADX_ROOT/f.c", 1, 8, "sleep(1);", 0,
             "now = rdtime();", "timer", "0=wake", "-")
    message = ("M4", "ipc", "round-trip", "TX", "m", "message", "THREADX_ROOT/f.c", 1, 0,
               "t0 = rdcycle();", 0, "t3 = rdcycle();", "1", "0=client,1=server", "-")
    trap = ("M7", "spin", "cycles", "TX", "m", "trap", "THREADX_ROOT/f.c", 1, 8,
            "trap_done = done;", 8, "sample[n].d1 = span(rdcycle() - entry);", "-",
            "8=done,0=spin", "-")
    for name, code, row, source, old, new in (
            ("handed on", 0, handed, HANDED_SOURCE, "", ""),
            ("handed on, without the arrival", 1, handed, HANDED_SOURCE,
             "    TM_OPERATION_ARRIVE(1);\n", ""),
            ("handed on, the end before the stamp", 1, handed, HANDED_SOURCE,
             "    t3 = rdcycle();\n    TM_OPERATION_ARRIVE(1);\n",
             "    TM_OPERATION_ARRIVE(1);\n    t3 = rdcycle();\n"),
            ("a deadline", 0, sleep, SLEEP_SOURCE, "", ""),
            ("a deadline that is not filed", 1, sleep, SLEEP_SOURCE,
             "    TM_OPERATION_RELEASE(TM_OPERATION_HANDLER, due());\n", ""),
            ("a deadline, armed too late", 1, sleep, SLEEP_SOURCE,
             "    TM_OPERATION_ARM(0);\n    sleep(1);\n",
             "    sleep(1);\n    TM_OPERATION_ARM(0);\n"),
            ("a message", 0, message, SERVER_SOURCE, "", ""),
            ("a message that is not posted", 1, message, SERVER_SOURCE,
             "    TM_OPERATION_POST(1, &box, operation_of(m));\n", ""),
            ("a message that is not collected", 1, message, SERVER_SOURCE,
             "        TM_OPERATION_COLLECT(1, &box);\n", ""),
            ("an interrupt", 0, trap, FIXTURE_SOURCE, "", ""),
            ("an interrupt, not armed for the next", 1, trap, FIXTURE_SOURCE,
             "entry);\n    TM_OPERATION_ARM(TM_OPERATION_HANDLER);\n", "entry);\n"),
            ("an interrupt without its begin", 1, trap, FIXTURE_SOURCE,
             "    TM_OPERATION_BEGAN(TM_OPERATION_HANDLER, entry);\n", ""),
            ("a trace that is never finished", 1, trap, FIXTURE_SOURCE,
             "    if (TM_OPERATION_FINISH())\n        stop(1);\n", ""),
            ("a kind that does not exist", 2, trap[:5] + ("x",) + trap[6:], FIXTURE_SOURCE,
             "", "")):
        assert old in source
        with open(f"{tmp}/ops.tsv", "w") as f:
            print(*COLUMNS, sep="\t", file=f)
            print(*row, sep="\t", file=f)
        with open(f"{tmp}/tx/f.c", "w") as f:
            f.write(source.replace(old, new, 1))
        r = subprocess.run([sys.executable, "-B", f"{HERE}/decompose.py", "--operations",
                            f"{tmp}/ops.tsv", "--check-operations", tmp, "--threadx", f"{tmp}/tx"],
                           capture_output=True, text=True, check=False)
        check("fixture sources: " + name, r.returncode == code, r.stdout + r.stderr)


def sources():
    with open(f"{tmp}/ops.tsv", "w") as f:
        print(*COLUMNS, sep="\t", file=f)
        print("M1", "count", "x", "TX", "tm-x", "mail", "x.c", 1, 0, "go(1);", 0, "count++;", "1",
              "0=first,1=second", "-", sep="\t", file=f)
    for name, code, old, new in (
            ("the marks are where the table says", 0, "", ""),
            ("an action before the begin", 1, "        TM_OPERATION_BEGIN(0);\n",
             "        go(0);\n        TM_OPERATION_BEGIN(0);\n        stop();\n"),
            ("something between the counter and the end", 1, "count++;",
             "count++;\n        stop();"),
            ("a take in the wrong function", 1, "TAKE(1)", "TAKE(0)"),
            ("a context without its take", 1, "    TM_OPERATION_TAKE(1);\n", ""),
            ("a mark outside the contexts", 1, "void first",
             "void other(void)\n{\n    TM_OPERATION_END(0);\n}\n\nvoid first")):
        with open(f"{tmp}/x.c", "w") as f:
            f.write(SOURCE.replace(old, new, 1))
        r = subprocess.run([sys.executable, "-B", f"{HERE}/decompose.py", "--operations",
                            f"{tmp}/ops.tsv", "--check-operations", tmp], capture_output=True, text=True, check=False)
        check("sources: " + name, r.returncode == code, r.stdout + r.stderr)


if __name__ == "__main__":
    try:
        for part in (good, dropped, unbalanced, ids, damaged, criteria, fixtures, fixture_criteria,
                     sources, fixture_sources):
            part()
    finally:
        shutil.rmtree(tmp)
    print("decompose-test: " + ("FAIL" if failed else "ok"))
    sys.exit(failed)
