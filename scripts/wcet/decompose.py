#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Split the cycles of an operation into its parts, from traces (task L).

usage: decompose.py --input <dir> --output <decomposition.tsv>
                    [--untraced <dir>] [--tests basic,...] [--load L0]
       decompose.py --check-operations <TM_ROOT>

--input: every *.log below it that holds a trace; docs/wcet/trace-format.md has
the format. Several logs of one configuration and test are its boots.
--untraced: logs of the plain build, for the cycles that an operation takes
without the trace.

Written beside the table, whose rows predict.py reads (an operation is what the
test counts, invocations * cost its cycles): <name>.md for people, and
<name>-summary.tsv with the totals, the errors and the kernel entries.

Exit 0 when every trace is whole. Exit 1 on a dropped record, a stack that does
not balance, or an id that is unmatched or doubled; and on the C906, when the
parts or the traced run are more than 5 % off. Under QEMU these two are printed
and never judged. Exit 2 on input that is missing, cut short or damaged.
"""

import argparse
import base64
import binascii
import os
import re
import statistics
import struct

import tables as t

HERE = os.path.dirname(os.path.abspath(__file__))
OPERATIONS = os.path.join(HERE, "../../docs/wcet/operations.tsv")

RECORD = struct.Struct("<QQIBBH")  # stamp value thread type class detail
BEGIN, JOIN, END = 1, 2, 3
ENTER, EXIT, OUT, IN = 16, 17, 18, 19
TRAP, SERVICE = 1, 2
CLASSES = {1: "trap", 2: "service", 3: "sbi", 4: "lock", 5: "check"}
CAUSES = {0x8001: "s-software", 0x8005: "s-timer", 0x8009: "s-external", 8: "ecall-u"}
LIMIT = 0.05

TABLE = ("config", "load", "metric", "variant", "test", "component", "invocations", "cost")
SUMMARY = ("config", "load", "metric", "variant", "test", "board", "sample_every", "boots",
           "rounds", "counts_per_round", "cycles_per_op", "window_cycles_per_op", "parts_error",
           "untraced_cycles_per_op", "traced_error", "kernel_entries_per_op", "verdict")


# The log.

def fields(line):
    return dict(x.split("=", 1) for x in line.split() if "=" in x)


def want(head, name, *keys):
    for k in keys:
        if k not in head:
            raise t.Invalid(f"{name}: no {k} in the trace")
        if not re.fullmatch(r"\d+", head[k]):
            raise t.Invalid(f"{name}: {k}={head[k]} is not a number")
        head[k] = int(head[k])


class Trace:
    """One log: head, run, names, and the records of both streams."""

    def __init__(self, text, name):
        self.name, self.head, self.run = name, None, {}
        self.names, self.streams, done = {}, {}, False
        stream = data = part = None
        blocks = 0
        for line in text.replace("\r", "").split("\n"):
            if line.startswith("TRACE begin "):
                if self.head:
                    raise t.Invalid(f"{name}: two traces")
                self.head = fields(line)
                want(self.head, name, "format", "sample_every", "warmup", "operations",
                     "sampled", "rounds", "cycles", "time_ticks")
                if self.head["format"] != 1:
                    raise t.Invalid(f"{name}: format {self.head['format']}, not 1")
            elif not self.head or done:
                continue
            elif line.startswith("TRACE run "):
                self.run = fields(line)
            elif line.startswith("TRACE name "):
                f = fields(line)
                want(f, name, "class", "detail")
                self.names[f["class"], f["detail"]] = f.get("name", "")
            elif line.startswith("TRACE stream "):
                if stream:
                    raise t.Invalid(f"{name}: {stream['name']} has no end")
                stream = fields(line)
                want(stream, name, "hart", "records", "dropped", "unbalanced")
                if stream.get("name") in self.streams:
                    raise t.Invalid(f"{name}: {stream['name']} came twice")
                data, part, blocks = bytearray(), bytearray(), 0
            elif stream and re.fullmatch(r"R [A-Za-z0-9+/]+={0,2}", line):
                try:
                    part += base64.b64decode(line[2:], validate=True)
                except binascii.Error as e:
                    raise t.Invalid(f"{name}: block {blocks}: {e}") from e
            elif stream and (m := re.fullmatch(r"C (\d+) ([0-9a-f]{8})", line)):
                if int(m[1]) != blocks or binascii.crc32(part) != int(m[2], 16):
                    raise t.Invalid(f"{name}: {stream['name']}: block {blocks} is damaged")
                data += part
                part, blocks = bytearray(), blocks + 1
            elif line.startswith("TRACE stream-end "):
                f = fields(line)
                want(f, name, "blocks")
                if not stream or f.get("name") != stream["name"] or f["blocks"] != blocks or \
                        part or len(data) != stream["records"] * RECORD.size:
                    raise t.Invalid(f"{name}: a stream does not have the records it announced")
                self.streams[stream["name"]] = (stream, list(RECORD.iter_unpack(data)))
                stream = None
            elif line == "TRACE end":
                done = True
        if not self.head:
            raise t.Invalid(f"{name}: no trace")
        if not done or stream:
            raise t.Invalid(f"{name}: the trace is cut short")
        if set(self.streams) != {"operation", "kernel"}:
            raise t.Invalid(f"{name}: streams {', '.join(self.streams)}, "
                            "not one of operation and one of kernel")
        for k in ("system", "board", "clock", "mode"):
            if k not in self.run:
                raise t.Invalid(f"{name}: no {k} in the trace")
        if self.run["board"] not in ("virt", "c906") or self.run["clock"] != "cycle":
            raise t.Invalid(f"{name}: board={self.run['board']} clock={self.run['clock']}")
        self.test = self.run["mode"].removeprefix("tm-")
        m = re.search(r"^image: config=(\S+)", text, re.M)
        self.config = (m[1] if m else self.run["system"]).removesuffix("+t")
        self.totals = totals(text)
        self.bad = re.search(r"^CASE .* FAIL.*|^.*: FAIL\b.*|^ERROR.*", text, re.M)

    def check_streams(self):
        for what, (s, _) in self.streams.items():
            if s["dropped"]:
                raise t.Failed(f"{self.name}: {s['dropped']} records of the {what} stream "
                               "were dropped; the buffer was full")
            if s["unbalanced"]:
                raise t.Failed(f"{self.name}: the tracer counted {s['unbalanced']} "
                               "unbalanced frames")
        last = 0
        for r in self.streams["kernel"][1]:
            if r[0] < last:
                raise t.Failed(f"{self.name}: a kernel stamp goes back, from {last} to {r[0]}")
            last = r[0]


def totals(text):
    return [int(x) for x in re.findall(r"^Time Period Total:\s+(\d+)", text, re.M)]


# The rounds.

class Round:
    def __init__(self, r):
        self.id, self.begin, self.context = r[1], r[0], r[5]
        self.end, self.joins = None, []     # joins: (stamp, context)


def rounds(trace, op):
    """Match the operation stream with operations.tsv: every id once and whole."""
    name = trace.name
    # A preemption between taking a slot and the stamp leaves two out of order.
    records = sorted(trace.streams["operation"][1], key=lambda r: r[0])
    out, seen, cur = [], set(), None
    for r in records:
        stamp, rid, _, kind, _, context = r
        if kind == BEGIN:
            if rid in seen:
                raise t.Failed(f"{name}: id {rid} is doubled: it begins twice")
            if cur:
                raise t.Failed(f"{name}: id {cur.id} is unmatched: {rid} begins before it ends")
            if context != op["begin"]:
                raise t.Failed(f"{name}: id {rid} begins in context {context}, not {op['begin']}")
            seen.add(rid)
            cur = Round(r)
            continue
        if kind not in (JOIN, END):
            raise t.Invalid(f"{name}: record type {kind} in the operation stream")
        what = "ends" if kind == END else f"joins context {context}"
        if not cur or cur.id != rid:
            how = "doubled" if rid in seen else "unmatched"
            raise t.Failed(f"{name}: id {rid} is {how}: it {what} while "
                           f"{cur.id if cur else 'no id'} is open")
        if kind == JOIN:
            if context in (c for _, c in cur.joins):
                raise t.Failed(f"{name}: id {rid} is doubled: it {what} twice")
            cur.joins.append((stamp, context))
            continue
        got = [c for _, c in cur.joins]
        if got != op["joins"]:
            raise t.Failed(f"{name}: id {rid} is unmatched: it passed through contexts "
                           f"{got}, not {op['joins']}")
        if context != op["end"]:
            raise t.Failed(f"{name}: id {rid} ends in context {context}, not {op['end']}")
        cur.end = stamp
        out.append(cur)
        cur = None
    if cur:
        raise t.Failed(f"{name}: id {cur.id} is unmatched: it never ends")
    h = trace.head
    if len(out) != h["sampled"] or h["sampled"] != h["operations"]:
        raise t.Failed(f"{name}: {len(out)} whole rounds, {h['sampled']} sampled, "
                       f"{h['operations']} asked for")
    for a, b in zip(out, out[1:]):
        if b.id - a.id != h["sample_every"]:
            raise t.Failed(f"{name}: id {a.id + h['sample_every']} is unmatched: "
                           f"{b.id} follows {a.id}")
    return out


# The stack.

class Frame:
    __slots__ = ("kind", "detail")

    def __init__(self, kind, detail=None):
        self.kind, self.detail = kind, detail   # None until the exit tells


def unpack(value):
    return [Frame(b) for b in value.to_bytes(8, "big") if b]


def pack(stack):
    v = 0
    for f in stack:
        v = v << 8 | f.kind
    return v


SWITCH = object()       # between two threads


def walk(trace, rnd, records):
    """Go through the kernel records of one round.

    Returns pieces (thread, frame, cycles), where the thread is SWITCH between
    two threads and the frame None in the thread's own code; the thread of each
    context, None where it ran in a trap; the calls as (thread, frame, is an
    entry to the kernel), and the threads switched to. Every cycle from begin to
    end is in exactly one piece.
    """
    def bad(what):
        raise t.Failed(f"{trace.name}: id {rnd.id}: unbalanced stack: {what}")

    first = records[0][2] if records else 0
    cur, stack, parked = first, [], {}
    now, pieces, calls, switches = rnd.begin, [], [], []
    where = {rnd.context: first}
    joins = list(rnd.joins)

    def advance(to):
        nonlocal now
        if to > now:
            pieces.append((cur, stack[-1] if stack else None, to - now))
            now = to

    def join_until(stamp):
        while joins and joins[0][0] <= stamp:
            at, context = joins.pop(0)
            if at == stamp:
                raise t.Failed(f"{trace.name}: id {rnd.id}: a join and a kernel event share "
                               "a stamp")
            if cur is SWITCH:
                bad(f"context {context} joined between two threads")
            where[context] = None if any(f.kind == TRAP for f in stack) else cur

    for stamp, value, thread, kind, cls, detail in records:
        join_until(stamp)
        advance(stamp)
        if kind != IN and value != pack(stack):
            bad(f"{pack(stack):x} here, {value:x} on the target")
        if kind != IN and thread != (0 if cur is SWITCH else cur):
            bad(f"an event of thread {thread} while {cur} runs")
        if kind in (ENTER, EXIT) and cls not in CLASSES:
            raise t.Invalid(f"{trace.name}: frame class {cls}")
        if kind == ENTER:
            entry = cls in (TRAP, SERVICE) and not any(f.kind in (TRAP, SERVICE) for f in stack)
            stack.append(Frame(cls, detail))
            calls.append((cur, stack[-1], entry))
        elif kind == EXIT:
            if not stack or stack[-1].kind != cls:
                bad(f"exit from a {CLASSES[cls]} that is not open")
            f = stack.pop()
            if f.detail not in (None, detail):
                bad(f"{CLASSES[cls]} {f.detail} exits as {detail}")
            f.detail = detail
        elif kind == OUT:
            if cur is SWITCH:
                bad("a second switch out")
            parked[cur] = stack
            cur, stack = SWITCH, []
        elif kind == IN:
            if cur is not SWITCH:
                bad("a switch in without a switch out")
            if stack:
                bad("a switch in from within a trap")
            cur = thread
            switches.append(thread)
            stack = parked.pop(thread, None)
            if stack is None:
                stack = unpack(value)
            elif pack(stack) != value:
                bad(f"thread {thread} left with {pack(stack):x} and came back with {value:x}")
        else:
            raise t.Invalid(f"{trace.name}: record type {kind} in the kernel stream")
    join_until(rnd.end - 1)
    advance(rnd.end)
    if joins:
        bad("a join after the end")
    if cur != first or stack:
        bad(f"the round ends in thread {cur} with {pack(stack):x} open")
    if sum(p[2] for p in pieces) != rnd.end - rnd.begin:
        raise t.Failed(f"{trace.name}: id {rnd.id}: the pieces do not add up")
    return pieces, where, calls, switches


def component(trace, frame):
    kind = CLASSES[frame.kind]
    if frame.detail is None:
        return f"{kind}:unknown"
    if frame.kind == TRAP:
        return f"trap:{CAUSES.get(frame.detail, f'cause-{frame.detail:x}')}"
    return f"{kind}:{trace.names.get((frame.kind, frame.detail), frame.detail)}"


def decompose(trace, op):
    """Cycles and calls per component, over all rounds of one log."""
    trace.check_streams()
    found = rounds(trace, op)
    kernel, at, walked, where = trace.streams["kernel"][1], 0, [], {}
    for r in found:
        while at < len(kernel) and kernel[at][0] < r.begin:
            at += 1
        last = at
        while last < len(kernel) and kernel[last][0] <= r.end:
            last += 1
        if last > at and (kernel[at][0] == r.begin or kernel[last - 1][0] == r.end):
            raise t.Failed(f"{trace.name}: id {r.id}: its edge and a kernel event share a stamp")
        w = walk(trace, r, kernel[at:last])
        at = last
        # A round without a kernel event does not say which thread it ran in.
        for context, thread in w[1].items():
            if thread != 0 and where.setdefault(context, thread) != thread:
                raise t.Failed(f"{trace.name}: id {r.id}: context {context} moved from "
                               f"thread {where[context]} to {thread}")
        walked.append(w)
    mine = set(where.values()) - {None} | {0, SWITCH}
    cycles, count, entries = {}, {}, 0
    for pieces, _, calls, switches in walked:
        for thread, frame, n in pieces:
            c = ("other-threads" if thread not in mine else component(trace, frame) if frame
                 else "switch" if thread is SWITCH else "thread")
            cycles[c] = cycles.get(c, 0) + n
        for thread, frame, entry in calls:
            if thread in mine:
                c = component(trace, frame)
                count[c] = count.get(c, 0) + 1
                entries += entry
        for thread in switches:
            c = "switch" if thread in mine else "other-threads"
            count[c] = count.get(c, 0) + 1
    # Going to another thread and back is two switches; both are the switch's.
    count["switch"] = count.get("switch", 0) + count.get("other-threads", 0)
    operations = len(found) * op["counts"]
    if trace.totals and abs(sum(trace.totals) - trace.head["rounds"] * op["counts"]) > op["counts"]:
        raise t.Failed(f"{trace.name}: the test counted {sum(trace.totals)}, "
                       f"{trace.head['rounds']} rounds are {trace.head['rounds'] * op['counts']}")
    if trace.bad:
        raise t.Failed(f"{trace.name}: {trace.bad[0]}")
    window = (found[-1].end - found[0].begin) / ((found[-1].id - found[0].id + 1) * op["counts"])
    return {"cycles": cycles, "count": count, "entries": entries, "operations": operations,
            "rounds": len(found), "window": window}


# The plain build.

def untraced(directory):
    """Cycles cannot be had from a plain log: {(config, test): [(ticks, count)]}."""
    out = {}
    for name, text in logs(directory):
        config = re.search(r"^image: config=(\S+)", text, re.M)
        mode = re.search(r"\btm-([a-z-]+): BEGIN", text)
        if not config or not mode or "TRACE begin " in text:
            continue
        ticks = [int(x) for x in re.findall(r"^interval: time_ticks=(\d+)", text, re.M)]
        count = totals(text)
        if len(ticks) != len(count) or not all(count):
            raise t.Invalid(f"{name}: an interval is incomplete")
        out.setdefault((config[1], mode[1]), []).extend(zip(ticks, count))
    return out


def logs(directory):
    if not os.path.isdir(directory):
        raise t.Invalid(f"no directory {directory}")
    for where, dirs, names in os.walk(directory):
        dirs.sort()
        for n in sorted(names):
            if n.endswith(".log"):
                path = os.path.join(where, n)
                with open(path, encoding="utf-8", errors="replace") as f:
                    yield path, f.read().replace("\r", "")


# operations.tsv.

def numbers(s):
    return [] if s == "-" else [int(x) for x in s.split(",")]


def operations(path):
    out = {}
    for r in t.read(path, ("test", "source", "counts", "begin", "first_action", "end",
                           "counter", "joins", "contexts", "handoff")):
        try:
            r.update(counts=int(r["counts"]), begin=int(r["begin"]), end=int(r["end"]),
                     joins=numbers(r["joins"]),
                     contexts={int(k): v for k, v in
                               (x.split("=") for x in r["contexts"].split(","))})
        except ValueError as e:
            raise t.Invalid(f"{path}: {r['test']}: {e}") from e
        if r["test"] in out:
            raise t.Invalid(f"{path}: {r['test']} is there twice")
        out[r["test"]] = r
    return out


def check_operations(ops, root):
    """The marks in the sources are where the table says, and nowhere else."""
    for test, op in ops.items():
        def no(what):
            raise t.Failed(f"{test}: {op['source']}: {what}")

        path = os.path.join(root, op["source"])
        with open(path, encoding="utf-8") as f:
            text = re.sub(r"/\*.*?\*/", " ", f.read(), flags=re.S)
        text = re.sub(r"\s+", " ", text).replace("TM_OPERATION_HANDLER", "8")
        body = {}
        for context, function in op["contexts"].items():
            m = re.search(rf"\bvoid {function}\(void\) \{{(.*?)(?=\bvoid \w+\(void\) \{{|$)", text)
            if not m:
                no(f"no function {function}")
            body[context] = m[1]
        marks = [(c, *m.groups()) for c, b in body.items()
                 for m in re.finditer(r"TM_OPERATION_(\w+)\(([^)]*)\);", b)]
        if len(marks) != text.count("TM_OPERATION_"):
            no("a mark outside the functions of the table")
        chain = [op["begin"]] + op["joins"]
        due = sorted([(op["begin"], "BEGIN", str(op["begin"])),
                      (op["end"], "END", str(op["end"]))] +
                     [(c, "TAKE", str(c)) for c in op["joins"]] +
                     [(a, "PASS", f"{a}, {b}") for a, b in zip(chain, chain[1:])])
        if sorted(marks) != due:
            no(f"marks {sorted(marks)}, not {due}")
        # A handoff may stand between the begin and the action that makes it.
        if not re.search(rf"TM_OPERATION_BEGIN\({op['begin']}\); (TM_OPERATION_PASS\([^)]*\); )?" +
                         re.escape(op["first_action"]), body[op["begin"]]):
            no(f"the begin is not just before {op['first_action']}")
        if f"{op['counter']} TM_OPERATION_END({op['end']});" not in body[op["end"]]:
            no(f"the end is not right after {op['counter']}")


# The tables.

def off(a, b):
    return abs(a - b) / b


def percent(x):
    return "-" if x is None else f"{100 * x:.2f}%"


def report(a, ops):
    found = {}
    for name, text in logs(a.input):
        if "TRACE begin " not in text:
            if re.search(r"^image: config=\S+\+t ", text, re.M):
                raise t.Invalid(f"{name}: a traced image that printed no trace")
            continue
        trace = Trace(text, name)
        if trace.test not in ops:
            raise t.Invalid(f"{name}: {trace.test} is not in operations.tsv")
        found.setdefault((trace.config, trace.test), []).append(trace)
    tests = a.tests.split(",") if a.tests else list(ops)
    configs = sorted({c for c, _ in found})
    if not configs:
        raise t.Invalid(f"{a.input}: no trace")
    plain = untraced(a.untraced) if a.untraced else {}
    rows, summary, late = [], [], []
    for config in configs:
        for test in tests:
            traces = found.get((config, test))
            if not traces:
                raise t.Invalid(f"{a.input}: no trace of {config} {test}")
            if len({(x.head["sample_every"], x.run["board"]) for x in traces}) != 1:
                raise t.Invalid(f"{config} {test}: the boots differ in board or --sample-every")
            op, first = ops[test], traces[0]
            parts = [decompose(x, op) for x in traces]
            n = sum(p["operations"] for p in parts)
            key = {"config": config, "load": a.load, "metric": "M1", "variant": "count",
                   "test": test}
            total = 0
            for c in sorted({c for p in parts for c in p["cycles"]}):
                cycles = sum(p["cycles"].get(c, 0) for p in parts) / n
                calls = sum(p["count"].get(c, 0) for p in parts) / n
                total += cycles
                # The thread's own code is not called; nor is what began before the round.
                rows.append({**key, "component": c, "invocations": float(calls or 1),
                             "cost": float(cycles / (calls or 1))})
            window = statistics.median(p["window"] for p in parts)
            s = {**key, "board": first.run["board"], "sample_every": first.head["sample_every"],
                 "boots": len(parts), "rounds": sum(p["rounds"] for p in parts),
                 "counts_per_round": op["counts"], "cycles_per_op": float(total),
                 "window_cycles_per_op": float(window), "parts_error": off(total, window),
                 "traced_error": None, "verdict": "unverified",
                 "kernel_entries_per_op": float(sum(p["entries"] for p in parts) / n)}
            base = plain.get((config, test))
            if base:
                rate = statistics.median(x.head["cycles"] / x.head["time_ticks"] for x in traces)
                s["untraced_cycles_per_op"] = statistics.median(x * rate / c for x, c in base)
                s["traced_error"] = off(window, s["untraced_cycles_per_op"])
            elif a.untraced or first.run["board"] == "c906":
                raise t.Invalid(f"{config} {test}: no untraced run to compare with (--untraced)")
            if first.run["board"] == "c906":
                s["verdict"] = "pass"
                for what, e in (("the parts", s["parts_error"]),
                                ("the traced run", s["traced_error"])):
                    if e > LIMIT:
                        s["verdict"] = "fail"
                        late.append(f"{config} {test}: {what} {percent(e)} off")
            summary.append(s)
    stem = a.output.removesuffix(".tsv")
    t.write(a.output, TABLE, rows)
    t.write(stem + "-summary.tsv", SUMMARY,
            [{**s, "parts_error": percent(s["parts_error"]),
              "traced_error": percent(s["traced_error"])} for s in summary])
    markdown(stem + ".md", rows, summary)
    for s in summary:
        print(f"{s['config']} {s['test']}: {s['rounds']} rounds, {t.show(s['cycles_per_op'])} "
              f"cycles per operation, parts {percent(s['parts_error'])} off, traced "
              f"{percent(s['traced_error'])} off, {s['verdict']}")
    if late:
        raise t.Failed("; ".join(late) + "; if the traced run is, double --sample-every")


def markdown(path, rows, summary):
    with open(path, "w", encoding="utf-8") as f:
        print("# Decomposition of the Thread-Metric operations\n", file=f)
        print("Written by `scripts/wcet/decompose.py`; `docs/wcet/trace-format.md` says what "
              "each part covers.\nAn operation is what the test counts.", file=f)
        if any(s["board"] == "virt" for s in summary):
            print("\n**Rows of board `virt` were taken in QEMU. They show that the trace is "
                  "whole. Their cycles say\nnothing about the C906, and the two 5 % criteria "
                  "are unverified.**", file=f)
        for s in summary:
            print(f"\n## {s['config']} {s['load']} {s['test']} ({s['board']})\n", file=f)
            print(f"{s['rounds']} rounds of {s['counts_per_round']}, {s['boots']} boot(s), "
                  f"`--sample-every {s['sample_every']}`, "
                  f"{t.show(s['kernel_entries_per_op'])} kernel entries per operation.\n", file=f)
            print("| Part | Times | Cycles each | Cycles | Share |\n|---|---|---|---|---|", file=f)
            for r in rows:
                if (r["config"], r["test"]) == (s["config"], s["test"]):
                    c = r["invocations"] * r["cost"]
                    print(f"| {r['component']} | {r['invocations']:.3f} | {r['cost']:.1f} | "
                          f"{c:.1f} | {100 * c / s['cycles_per_op']:.1f}% |", file=f)
            print(f"| sum | | | {s['cycles_per_op']:.1f} | |", file=f)
            print(f"\nMeasured over the traced window: {s['window_cycles_per_op']:.1f} "
                  f"({percent(s['parts_error'])} off).", file=f)
            if s["traced_error"] is not None:
                print(f"Untraced: {s['untraced_cycles_per_op']:.1f} "
                      f"({percent(s['traced_error'])} off).", file=f)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input")
    ap.add_argument("--output")
    ap.add_argument("--untraced")
    ap.add_argument("--tests")
    ap.add_argument("--load", default="L0", choices=("L0", "L1", "L2"))
    ap.add_argument("--operations", default=OPERATIONS)
    ap.add_argument("--check-operations", metavar="TM_ROOT")
    a = ap.parse_args()
    ops = operations(a.operations)
    if a.check_operations:
        check_operations(ops, a.check_operations)
        print(f"decompose: {len(ops)} operations match the sources")
    elif not a.input or not a.output:
        ap.error("give --input and --output, or --check-operations")
    else:
        report(a, ops)
    return 0


if __name__ == "__main__":
    t.run(main)
