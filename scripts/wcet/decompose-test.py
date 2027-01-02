#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test decompose.py with hand-made logs.

Two rounds of the interrupt-preemption test, as TX and as TXM make them, and two
of the cooperative test are written out event by event, with cycles that can be added up by hand. Every other
case breaks one thing in them.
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

BEGIN, JOIN, END, ENTER, EXIT, OUT, IN = 1, 2, 3, 16, 17, 18, 19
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
        dropped=(0, 0), unbalanced=0, config="TX+t", cycles=40000):
    n = len([r for r in op if r[1] == END]) if sampled is None else sampled
    streams = (("operation", [(s, i, 0, k, 0, c) for s, k, i, c in op], dropped[0], 0),
               ("kernel", kernel, dropped[1], unbalanced))
    out = [f"image: config={config} build=x", f"ThreadX tm-{test}: BEGIN"]
    out += [f"Time Period Total:  {x}" for x in totals]
    out += [f"TRACE begin format=1 sample_every={every} warmup=64 operations={n} sampled={n} "
            f"rounds={rounds if rounds is not None else 100} cycles={cycles} time_ticks=1000",
            f"TRACE run system=TX board={board} clock=cycle mode=tm-{test}",
            "TRACE name class=2 detail=1 name=resume", "TRACE name class=2 detail=2 name=suspend",
            "TRACE name class=2 detail=3 name=relinquish",
            "TRACE name class=2 detail=4 name=put", "TRACE name class=2 detail=5 name=get",
            "TRACE name class=2 detail=6 name=module_dispatch",
            "TRACE name class=5 detail=1 name=object",
            "TRACE name class=3 detail=1 name=set_timer"]
    for name, records, lost, bad in streams:
        out.append(f"TRACE stream name={name} hart=0 records={len(records)} capacity=4096 "
                   f"dropped={lost} unbalanced={bad}")
        blocks = 0
        for i in range(0, len(records), 170):
            part = b"".join(struct.pack("<QQIBBH", *r) for r in records[i:i + 170])
            out += ["R " + base64.b64encode(part[j:j + 57]).decode()
                    for j in range(0, len(part), 57)]
            out.append(f"C {blocks} {binascii.crc32(part):08x}")
            blocks += 1
        out.append(f"TRACE stream-end name={name} blocks={blocks}")
    return out + ["TRACE end", f"ThreadX tm-{test}: PASS", ""]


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


def case(name, code, message, lines, *args, test="interrupt-preemption"):
    global failed
    shutil.rmtree(f"{tmp}/in", ignore_errors=True)
    os.makedirs(f"{tmp}/in/boot")
    with open(f"{tmp}/in/boot/a.log", "w") as f:
        f.write("\n".join(lines))
    r = subprocess.run([sys.executable, "-B", f"{HERE}/decompose.py", "--input", f"{tmp}/in",
                        "--output", f"{tmp}/d.tsv", "--tests", test, *args],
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
    case("a whole trace of the modules", 0, "TXM interrupt-preemption",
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
    case("no trace of a test", 2, "no trace of TX basic", whole, test="interrupt-preemption,basic")
    case("a traced image without a trace", 2, "printed no trace", whole[:3])
    i = whole.index("TRACE end")
    case("a run that failed", 1, "CASE x FAIL", whole[:i + 1] + ["CASE x FAIL"] + whole[i + 1:])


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


def sources():
    with open(f"{tmp}/ops.tsv", "w") as f:
        print("test", "source", "counts", "begin", "first_action", "end", "counter", "joins",
              "contexts", "handoff", sep="\t", file=f)
        print("x", "x.c", 1, 0, "go(1);", 0, "count++;", "1", "0=first,1=second", "-",
              sep="\t", file=f)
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
        for part in (good, dropped, unbalanced, ids, damaged, criteria, sources):
            part()
    finally:
        shutil.rmtree(tmp)
    print("decompose-test: " + ("FAIL" if failed else "ok"))
    sys.exit(failed)
