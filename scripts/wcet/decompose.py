#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Split the cycles of an operation into its parts, from traces (task L).

usage: decompose.py --input <dir> --output <decomposition.tsv>
                    [--untraced <dir>] [--tests basic,...] [--load L0]
       decompose.py --check-operations <TM_ROOT> [--threadx <THREADX_ROOT>]

--input: every *.log below it that holds a trace, of a Thread-Metric test (M1) or
of a metric fixture (M2 to M5, M7); docs/wcet/trace-format.md has the format.
Several logs of one configuration, load and test are its boots. If matrix.py wrote
the directory, all that its plan.tsv names has to be there.
--untraced: logs of the plain build, for the cycles that an operation takes
without the trace.

Written beside the table, whose rows predict.py reads (an operation is what the
test counts, or one sample of a fixture; invocations * cost its cycles): <name>.md
for people, and <name>-summary.tsv with the totals, the errors and the kernel
entries.

Exit 0 when every trace is whole. Exit 1 on a dropped record, a stack that does
not balance, or an id that is unmatched or doubled; and on the C906, when the
parts or the traced run are more than 5 % off. Under QEMU these two are printed
and never judged. Exit 2 on input that is missing, cut short or damaged.
"""

import argparse
import base64
import binascii
import importlib.util
import os
import re
import statistics
import struct

import tables as t

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../.."))
OPERATIONS = os.path.join(HERE, "../../docs/wcet/operations.tsv")

_spec = importlib.util.spec_from_file_location(
    "decode_samples", os.path.join(HERE, "../milkv-duo/decode-samples.py"))
ds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ds)

RECORD = struct.Struct("<QQIBBH")  # stamp value thread type class detail
BEGIN, JOIN, END, RELEASE = 1, 2, 3, 4
ENTER, EXIT, OUT, IN = 16, 17, 18, 19
TRAP, SERVICE = 1, 2
CLASSES = {1: "trap", 2: "service", 3: "sbi", 4: "lock", 5: "check"}
TIMER = 0x8005
HANDLER = 8
CAUSES = {0x8001: "s-software", 0x8005: "s-timer", 0x8009: "s-external", 8: "ecall-u"}
LIMIT = 0.05
# The word of a sample record that holds the span of an operation.
SPAN = {"t2": 2, "t3": 4, "late": 4, "round-trip": 4, "pair": 4, "cycles": 1}

TABLE = ("config", "load", "metric", "variant", "test", "component", "invocations", "cost")
SUMMARY = ("config", "load", "metric", "variant", "test", "board", "sample_every", "boots",
           "rounds", "counts_per_round", "cycles_per_op", "window_cycles_per_op", "parts_error",
           "untraced_cycles_per_op", "traced_error", "kernel_entries_per_op", "verdict",
           "measured_cycles_per_op", "all_samples_error")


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
        self.rate = self.timer = None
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
            elif line.startswith("TRACE rate "):
                f = fields(line)
                want(f, name, "cycles", "time_ticks")
                if not f["cycles"] or not f["time_ticks"]:
                    raise t.Invalid(f"{name}: a counter stood still: {line}")
                self.rate = f["cycles"] / f["time_ticks"]
            elif line.startswith("TRACE thread ") and " role=timer" in line:
                f = fields(line)
                want(f, name, "id")
                self.timer = f["id"]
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
        self.metric, self.load = self.run.get("metric", "M1"), self.run.get("load")
        m = re.search(r"^image: config=(\S+)", text, re.M)
        self.config = (m[1] if m else self.run["system"]).removesuffix("+t")
        self.totals = totals(text)
        self.samples = samples(text, name, self.metric) if self.metric != "M1" else None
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


def samples(text, name, metric):
    """(header, records) of the samples that a fixture took."""
    try:
        sets = [x for x in ds.decode(text, name) if x[0]["metric"] == metric]
        if len(sets) != 1:
            raise t.Invalid(f"{name}: {len(sets)} sets of samples of {metric}, not one")
        ds.check_sequence(sets[0][1], name)
        sets[0][0]["warmup"] = int(sets[0][0]["warmup"])
    except (ds.Invalid, ValueError) as e:
        raise t.Invalid(str(e)) from e
    return sets[0]


def spans(rows, test, ticks):
    """What the fixture measured; a lateness is in time ticks and may be negative."""
    out = [r[SPAN[test]] for r in rows]
    if ticks:
        return [x - (1 << 32) if x >> 31 else x for x in out]
    if ds.NONE in out:
        raise t.Invalid(f"a sample lacks the span {test}")
    return out


# The rounds.

class Round:
    def __init__(self, r):
        self.id, self.begin, self.context = r[1], r[0], r[5]
        self.end, self.joins = None, []     # joins: (stamp, context)


def rounds(trace, op):
    """Match the operation stream with operations.tsv: every id once and whole."""
    name = trace.name
    records = trace.streams["operation"][1]
    if op["kind"] == "release":
        # The release is known by the time ticks that went by since then.
        if not trace.rate:
            raise t.Invalid(f"{name}: no TRACE rate to turn time ticks into cycles")
        records = [(round(r[0] - r[2] * trace.rate), r[1], 0, BEGIN, 0, r[5])
                   if r[3] == RELEASE else r for r in records]
    # A preemption between taking a slot and the stamp leaves two out of order.
    records = sorted(records, key=lambda r: r[0])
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
WAIT = object()         # from a deadline to the trap of its interrupt


def walk(trace, op, rnd, records):
    """Go through the kernel records of one round.

    Returns pieces (thread, frame, cycles), where the thread is SWITCH between
    two threads, the frame None in the thread's own code and WAIT between a
    deadline and its interrupt; the thread of each
    context, None where it ran in a trap; the calls as (thread, frame, is an
    entry to the kernel), and the threads switched to. Every cycle from begin to
    end is in exactly one piece.
    """
    def bad(what):
        raise t.Failed(f"{trace.name}: id {rnd.id}: unbalanced stack: {what}")

    first = records[0][2] if records else 0
    cur, stack, parked = first, [], {}
    now, pieces, calls, switches = rnd.begin, [], [], []
    if op["kind"] in ("release", "trap"):
        # The hardware began the round, in whatever ran then, which may be nothing.
        if not records or records[0][3:6] != (ENTER, TRAP, TIMER):
            raise t.Failed(f"{trace.name}: id {rnd.id}: the round does not begin with the "
                           "timer interrupt")
        if op["kind"] == "trap" and records[0][0] != rnd.begin:
            raise t.Failed(f"{trace.name}: id {rnd.id}: the round begins "
                           f"{records[0][0] - rnd.begin} cycles before its trap")
        if records[0][0] > now:
            pieces.append((first, WAIT, records[0][0] - now))
            now = records[0][0]
        if not first:
            cur = SWITCH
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
    left = [TRAP] if op["kind"] == "trap" else []
    if op["end"] == op["begin"] or op["end"] in op["joins"]:
        home = cur == first
    else:
        # It was handed to a thread that is known from the other rounds.
        home, where[op["end"]] = cur is not SWITCH, cur
    if not home or [f.kind for f in stack] != left:
        bad(f"the round ends in thread {'-' if cur is SWITCH else cur} with "
            f"{pack(stack):x} open")
    if op["timer"] and switches.count(trace.timer) != 1:
        raise t.Failed(f"{trace.name}: id {rnd.id}: the timer thread ran "
                       f"{switches.count(trace.timer)} times, not once")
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
    if op["timer"] and trace.timer is None:
        raise t.Invalid(f"{trace.name}: no TRACE thread has role=timer")
    found = rounds(trace, op)
    kernel, at, walked, where = trace.streams["kernel"][1], 0, [], {}
    for r in found:
        while at < len(kernel) and kernel[at][0] < r.begin:
            at += 1
        last = at
        while last < len(kernel) and kernel[last][0] <= r.end:
            last += 1
        # A round that the hardware begins does so before all that the kernel does.
        if last > at and (kernel[at][0] == r.begin and op["kind"] in ("mail", "message")
                          or kernel[last - 1][0] == r.end):
            raise t.Failed(f"{trace.name}: id {r.id}: its edge and a kernel event share a stamp")
        w = walk(trace, op, r, kernel[at:last])
        at = last
        # A round without a kernel event does not say which thread it ran in.
        for context, thread in w[1].items():
            if thread != 0 and where.setdefault(context, thread) != thread:
                raise t.Failed(f"{trace.name}: id {r.id}: context {context} moved from "
                               f"thread {where[context]} to {thread}")
        walked.append(w)
    mine = set(where.values()) - {None} | {0, SWITCH} | ({trace.timer} if op["timer"] else set())
    cycles, count, entries = {}, {}, 0
    for pieces, _, calls, switches in walked:
        for thread, frame, n in pieces:
            c = ("release" if frame is WAIT else "other-threads" if thread not in mine
                 else component(trace, frame) if frame else "switch" if thread is SWITCH
                 else "timer-thread" if op["timer"] and thread == trace.timer else "thread")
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
    if trace.samples:
        return {"cycles": cycles, "count": count, "entries": entries, "operations": operations,
                "rounds": len(found), **measured(trace, op, found)}
    window = (found[-1].end - found[0].begin) / ((found[-1].id - found[0].id + 1) * op["counts"])
    return {"cycles": cycles, "count": count, "entries": entries, "operations": operations,
            "rounds": len(found), "window": window}


def measured(trace, op, found):
    """What the fixture's own stamps say about the same rounds."""
    head, rows = trace.samples
    ticks = head["unit"] == "time"
    try:
        every = spans(rows, op["test"], ticks)
    except t.Invalid as e:
        raise t.Invalid(f"{trace.name}: {e}") from e
    if len(rows) + head["warmup"] != trace.head["rounds"]:
        raise t.Failed(f"{trace.name}: the fixture took {len(rows)} samples after "
                       f"{head['warmup']}, {trace.head['rounds']} rounds were run")
    at = [r.id - 1 - head["warmup"] for r in found]
    if at[0] < 0 or at[-1] >= len(every):
        raise t.Failed(f"{trace.name}: no sample belongs to id "
                       f"{found[0 if at[0] < 0 else -1].id}")
    rate = trace.rate if ticks else 1
    mine = [every[i] * rate for i in at]
    return {"measured": statistics.mean(mine), "median": statistics.median(mine),
            "median_all": statistics.median(every) * rate}


# The plain build.

def operation(ops, name, system, mode, **more):
    """The row of operations.tsv for what a log ran. A mode with several rows is
    told apart by the variant and the test, if the log has them."""
    rows = [o for o in ops if system in o["systems"] and o["mode"] == mode and
            all(o[k] == v for k, v in more.items() if v)]
    if len(rows) != 1:
        raise t.Invalid(f"{name}: {len(rows)} rows of operations.tsv are {system} {mode}, not one")
    return rows[0]


def plain_samples(name, text, config, ops):
    """The median of a fixture's samples without the trace: (key, unit, median)"""
    mode = re.search(r"^(?:ThreadX|RTMux) (m\d-\S+|\S+): BEGIN", text, re.M)
    head = re.search(r"^RECORDS begin metric=(\S+) variant=(\S+)", text, re.M)
    system = config if config in ("TX", "TXM") else "RTMUX"
    rows = [o for o in ops if mode and system in o["systems"] and o["mode"] == mode[1] and
            o["metric"] == head[1]]
    if len(rows) > 1:
        rows = [o for o in rows if o["variant"] == head[2]]
    if len(rows) != 1:
        return None         # not a metric that is traced
    h, recs = samples(text, name, head[1])
    load = re.search(r"^LOAD (L\d) ", text, re.M)
    try:
        xs = spans(recs, rows[0]["test"], h["unit"] == "time")
    except t.Invalid as e:
        raise t.Invalid(f"{name}: {e}") from e
    if not xs:
        raise t.Invalid(f"{name}: no samples")
    return ((config, load[1] if load else "L0") + tuple(rows[0][k] for k in KEY),
            h["unit"], statistics.median(xs))


def untraced(directory, ops, m1_load):
    """{key: [(ticks, count)]} for the tests, whose logs have no cycles, and
    {key: [(unit, median)]} for the fixtures."""
    out = {}
    for name, text in logs(directory):
        config = re.search(r"^image: config=(\S+)", text, re.M)
        mode = re.search(r"\btm-([a-z-]+): BEGIN", text)
        if config and "RECORDS begin " in text and "TRACE begin " not in text:
            got = plain_samples(name, text, config[1], ops)
            if got:
                out.setdefault(got[0], []).append(got[1:])
            continue
        if not config or not mode or "TRACE begin " in text:
            continue
        ticks = [int(x) for x in re.findall(r"^interval: time_ticks=(\d+)", text, re.M)]
        count = totals(text)
        if len(ticks) != len(count) or not all(count):
            raise t.Invalid(f"{name}: an interval is incomplete")
        out.setdefault((config[1], m1_load, "M1", "count", mode[1]), []).extend(zip(ticks, count))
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

KEY = ("metric", "variant", "test")
KINDS = ("mail", "message", "release", "trap")


def operations(path):
    out, seen = [], set()
    for r in t.read(path, KEY + ("systems", "mode", "kind", "source", "counts", "begin",
                                 "first_action", "end", "last_action", "joins", "contexts",
                                 "handoff")):
        what = f"{r['metric']} {r['test']}"
        joins = [] if r["joins"] == "-" else r["joins"].split(",")
        try:
            r.update(counts=int(r["counts"]), begin=int(r["begin"]), end=int(r["end"]),
                     systems=r["systems"].split(","), timer="timer" in joins,
                     joins=[int(x) for x in joins if x != "timer"],
                     contexts={int(k): v for k, v in
                               (x.split("=") for x in r["contexts"].split(","))})
        except ValueError as e:
            raise t.Invalid(f"{path}: {what}: {e}") from e
        if r["kind"] not in KINDS or r["metric"] != "M1" and r["test"] not in SPAN:
            raise t.Invalid(f"{path}: {what}: kind {r['kind']}")
        for s in r["systems"]:
            k = (s,) + tuple(r[c] for c in KEY)
            if k in seen:
                raise t.Invalid(f"{path}: {' '.join(k)} is there twice")
            seen.add(k)
        out.append(r)
    return out


def body_of(text, function):
    """From the brace that opens a function to the one that closes it, or None."""
    m = re.search(rf"\b{function}\([^()]*\) \{{", text)
    depth, i = 1, m.end() if m else 0
    while m and depth and i < len(text):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
    return text[m.end():i] if m and not depth else None


def due_marks(op):
    """(the marks that a source needs, as (context it is in, mark, arguments); the
    mark before first_action; that after last_action)"""
    b, e, joins = op["begin"], op["end"], op["joins"]
    if op["kind"] == "trap":
        return [(b, "END", b), (b, "BEGAN", b), (b, "ARM", b), (0, "ARM", b)], "ARM", b, "END"
    if op["kind"] == "release":
        return [(e, "ARM", e), (e, "END", e), (e, "RELEASE", b)], "ARM", e, "END"
    if op["kind"] == "message":
        return ([(b, "BEGIN", b), (e, "END", e)] + [(c, "POST", c) for c in joins] +
                [(e, "COLLECT", c) for c in joins]), "BEGIN", b, "END"
    handed = e != b and e not in joins
    chain, last = [b] + joins + [e] * handed, "ARRIVE" if handed else "END"
    return ([(b, "BEGIN", b), (e, last, e)] + [(c, "TAKE", c) for c in joins] +
            [(x, "PASS", f"{x}, {y}") for x, y in zip(chain, chain[1:])]), "BEGIN", b, last


def check_operations(ops, roots):
    """The marks in the sources are where the table says, and nowhere else."""
    for op in ops:
        def no(what):
            raise t.Failed(f"{op['metric']} {op['test']}: {op['source']}: {what}")

        text = ""
        for source in op["source"].split(","):
            tree, _, rest = source.partition("/")
            path = os.path.join(roots[tree], rest) if tree in roots else \
                os.path.join(roots["TM_ROOT"], source)
            with open(path, encoding="utf-8") as f:
                text += re.sub(r"/\*.*?\*/", " ", f.read(), flags=re.S)
        text = re.sub(r"\s+", " ", text).replace("TM_OPERATION_HANDLER", str(HANDLER))
        # A test has its finish in the port.
        if text.count("TM_OPERATION_FINISH()") != (op["metric"] != "M1"):
            no("the finish is not there once")
        text = text.replace("TM_OPERATION_FINISH()", "")
        body = {}
        for context, function in op["contexts"].items():
            body[context] = body_of(text, function)
            if body[context] is None:
                no(f"no function {function}")
        marks = [(c, m[1], f"{m[2]}, {m[3]}" if m[1] == "PASS" else m[2])
                 for c, b in body.items()
                 for m in re.finditer(r"TM_OPERATION_(\w+)\((\w+)(?:, ([^(),]+))?", b)]
        if len(marks) != text.count("TM_OPERATION_"):
            no("a mark outside the functions of the table")
        due, first, of, last = due_marks(op)
        due = [(c, m, str(a)) for c, m, a in due]
        if sorted(marks) != sorted(due):
            no(f"marks {sorted(marks)}, not {sorted(due)}")
        # A handoff may stand between the begin and the action that makes it.
        begins = next(c for c, m, a in due[::-1] if (m, a) == (first, str(of)))
        if not re.search(rf"TM_OPERATION_{first}\({of}\); (TM_OPERATION_PASS\([^)]*\); )?" +
                         re.escape(op["first_action"]), body[begins]):
            no(f"the begin is not just before {op['first_action']}")
        if f"{op['last_action']} TM_OPERATION_{last}({op['end']});" not in body[op["end"]]:
            no(f"the end is not right after {op['last_action']}")


# The tables.

def off(a, b):
    return abs(a - b) / b


def percent(x):
    return "-" if x is None else f"{100 * x:.2f}%"


def planned(directory):
    """{key: (boots, sample_every)} of the plan of matrix.py --trace, or None."""
    path = os.path.join(directory, "plan.tsv")
    if not os.path.exists(path):
        return None
    out = {}
    for r in t.read(path, ("config", "load") + KEY + ("build", "boots", "applicable",
                                                      "sample_every")):
        if r["applicable"] == "yes":
            config = r["config"] + ("+i" if r["build"] == "+i" else "")
            out[(config, r["load"]) + tuple(r[k] for k in KEY)] = (int(r["boots"]),
                                                                   int(r["sample_every"]))
    return out


def report(a, ops):
    found, rows_of = {}, {}
    for name, text in logs(a.input):
        if "TRACE begin " not in text:
            if re.search(r"^image: config=\S+\+t ", text, re.M):
                raise t.Invalid(f"{name}: a traced image that printed no trace")
            continue
        trace = Trace(text, name)
        op = operation(ops, name, trace.run["system"], trace.run["mode"], metric=trace.metric,
                       variant=trace.run.get("variant"), test=trace.run.get("test"))
        key = (trace.config, trace.load or a.load) + tuple(op[k] for k in KEY)
        found.setdefault(key, []).append(trace)
        rows_of[key] = op
    if not found:
        raise t.Invalid(f"{a.input}: no trace")
    tests, plan = a.tests.split(",") if a.tests else None, planned(a.input)
    order = {k: i for i, k in enumerate(tuple(o[c] for c in KEY) for o in ops)}
    if plan is not None:
        keys = [k for k in plan if not tests or k[4] in tests]
        if set(found) - set(plan):
            extra = " ".join(min(set(found) - set(plan)))
            raise t.Invalid(f"{a.input}: {extra} is not in its plan")
    else:
        # All tests of Thread-Metric are expected, and of the fixtures what is there.
        keys = [k for k in found if k[2] != "M1" and (not tests or k[4] in tests)]
        for config, load in {k[:2] for k in found if k[2] == "M1"}:
            keys += [(config, load) + tuple(o[c] for c in KEY) for o in ops
                     if o["metric"] == "M1" and (not tests or o["test"] in tests)]
    keys.sort(key=lambda k: (k[2] != "M1", k[0], k[2], k[1], order[k[2:]]))
    plain = untraced(a.untraced, ops, a.load) if a.untraced else {}
    rows, summary, late = [], [], []
    for k in keys:
        what, traces = " ".join((k[0], k[1], k[4]) if k[2] == "M1" else k), found.get(k)
        if not traces:
            raise t.Invalid(f"{a.input}: no trace of {what}")
        if len({(x.head["sample_every"], x.run["board"]) for x in traces}) != 1:
            raise t.Invalid(f"{what}: the boots differ in board or --sample-every")
        if plan and plan[k] != (len(traces), traces[0].head["sample_every"]):
            raise t.Invalid(f"{what}: {len(traces)} boots at --sample-every "
                            f"{traces[0].head['sample_every']}, planned were {plan[k][0]} "
                            f"at {plan[k][1]}")
        op, first = rows_of[k], traces[0]
        parts = [decompose(x, op) for x in traces]
        n = sum(p["operations"] for p in parts)
        key = dict(zip(("config", "load") + KEY, k))
        total = 0
        for c in sorted({c for p in parts for c in p["cycles"]}):
            cycles = sum(p["cycles"].get(c, 0) for p in parts) / n
            calls = sum(p["count"].get(c, 0) for p in parts) / n
            total += cycles
            # The thread's own code is not called; nor is what began before the round.
            rows.append({**key, "component": c, "invocations": float(calls or 1),
                         "cost": float(cycles / (calls or 1))})
        s = {**key, "board": first.run["board"], "sample_every": first.head["sample_every"],
             "boots": len(parts), "rounds": sum(p["rounds"] for p in parts),
             "counts_per_round": op["counts"], "cycles_per_op": float(total),
             "traced_error": None, "verdict": "unverified",
             "kernel_entries_per_op": float(sum(p["entries"] for p in parts) / n)}
        base = plain.get(k)
        if k[2] == "M1":
            window = statistics.median(p["window"] for p in parts)
            s.update(window_cycles_per_op=float(window), parts_error=off(total, window))
            if base:
                rate = statistics.median(x.head["cycles"] / x.head["time_ticks"] for x in traces)
                s["untraced_cycles_per_op"] = statistics.median(x * rate / c for x, c in base)
                s["traced_error"] = off(window, s["untraced_cycles_per_op"])
        else:
            # Against the fixture's own stamps of the same rounds.
            span = statistics.mean(p["measured"] for p in parts)
            s.update(measured_cycles_per_op=float(span), parts_error=off(total, span))
            if base:
                rate = statistics.median(x.rate for x in traces) if base[0][0] == "time" else 1
                s["untraced_cycles_per_op"] = float(statistics.median(x for _, x in base) * rate)
                s["traced_error"], s["all_samples_error"] = (
                    off(statistics.median(p[m] for p in parts), s["untraced_cycles_per_op"])
                    for m in ("median", "median_all"))
        if not base and (a.untraced or first.run["board"] == "c906"):
            raise t.Invalid(f"{what}: no untraced run to compare with (--untraced)")
        if first.run["board"] == "c906":
            s["verdict"] = "pass"
            for which, e in (("the parts", s["parts_error"]),
                             ("the traced run", s["traced_error"])):
                if e > LIMIT:
                    s["verdict"] = "fail"
                    late.append(f"{what}: {which} {percent(e)} off")
        summary.append(s)
    stem = a.output.removesuffix(".tsv")
    t.write(a.output, TABLE, rows)
    t.write(stem + "-summary.tsv", SUMMARY,
            [{**s, **{c: percent(s.get(c)) for c in ("parts_error", "traced_error",
                                                     "all_samples_error")}} for s in summary])
    markdown(stem + ".md", rows, summary)
    for s in summary:
        print(f"{title(s)}: {s['rounds']} rounds, {t.show(s['cycles_per_op'])} "
              f"cycles per operation, parts {percent(s['parts_error'])} off, traced "
              f"{percent(s['traced_error'])} off, {s['verdict']}")
    if late:
        raise t.Failed("; ".join(late) + "; if the traced run is, double --sample-every")


def title(s):
    return " ".join([s["config"], s["load"]] + [s[k] for k in KEY if s["metric"] != "M1" or
                                                k == "test"])


def markdown(path, rows, summary):
    with open(path, "w", encoding="utf-8") as f:
        print("# Decomposition of the traced operations\n", file=f)
        print("Written by `scripts/wcet/decompose.py`; `docs/wcet/trace-format.md` says what "
              "each part covers.\nAn operation is what a Thread-Metric test counts, or one sample "
              "of a metric fixture.", file=f)
        if any(s["board"] == "virt" for s in summary):
            print("\n**Rows of board `virt` were taken in QEMU. They show that the trace is "
                  "whole. Their cycles say\nnothing about the C906, and the two 5 % criteria "
                  "are unverified.**", file=f)
        for s in summary:
            print(f"\n## {title(s)} ({s['board']})\n", file=f)
            print(f"{s['rounds']} rounds of {s['counts_per_round']}, {s['boots']} boot(s), "
                  f"`--sample-every {s['sample_every']}`, "
                  f"{t.show(s['kernel_entries_per_op'])} kernel entries per operation.\n", file=f)
            print("| Part | Times | Cycles each | Cycles | Share |\n|---|---|---|---|---|", file=f)
            for r in rows:
                if all(r[k] == s[k] for k in ("config", "load") + KEY):
                    c = r["invocations"] * r["cost"]
                    print(f"| {r['component']} | {r['invocations']:.3f} | {r['cost']:.1f} | "
                          f"{c:.1f} | {100 * c / s['cycles_per_op']:.1f}% |", file=f)
            print(f"| sum | | | {s['cycles_per_op']:.1f} | |", file=f)
            if s["metric"] == "M1":
                print("\nMeasured over the traced window: "
                      f"{s['window_cycles_per_op']:.1f} ({percent(s['parts_error'])} off).", file=f)
            else:
                print("\nMeasured by the fixture in the same rounds: "
                      f"{s['measured_cycles_per_op']:.1f} "
                      f"({percent(s['parts_error'])} off).", file=f)
            if s["traced_error"] is not None:
                more = "" if s["metric"] == "M1" else \
                    f"; the median of all samples {percent(s['all_samples_error'])}"
                print(f"Untraced: {s['untraced_cycles_per_op']:.1f} "
                      f"({percent(s['traced_error'])} off{more}).", file=f)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input")
    ap.add_argument("--output")
    ap.add_argument("--untraced")
    ap.add_argument("--tests")
    ap.add_argument("--load", default="L0", choices=("L0", "L1", "L2"),
                    help="of the traces that do not say it, those of M1")
    ap.add_argument("--operations", default=OPERATIONS)
    ap.add_argument("--check-operations", metavar="TM_ROOT")
    ap.add_argument("--threadx", metavar="THREADX_ROOT", default=os.environ.get(
        "THREADX_ROOT", os.path.join(ROOT, "../threadx")))
    a = ap.parse_args()
    ops = operations(a.operations)
    if a.check_operations:
        check_operations(ops, {"TM_ROOT": a.check_operations, "THREADX_ROOT": a.threadx,
                               "RTMUX_DIR": ROOT})
        print(f"decompose: {len(ops)} operations match the sources")
    elif not a.input or not a.output:
        ap.error("give --input and --output, or --check-operations")
    else:
        report(a, ops)
    return 0


if __name__ == "__main__":
    t.run(main)
