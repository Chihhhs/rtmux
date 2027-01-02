#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Generate the static input tables of ipath.py from one build (task M).

usage: gen-tables.py --build <build dir> [--out docs/wcet] [--judgements paths.toml]
                     [--check [--exact]]

Writes paths.tsv, loops.tsv, excluded.tsv, indirect.tsv, sites.tsv, params.tsv and loops.md. Addresses,
hold exits, SHA-256 values and coverage counts come from the ELF files of <build
dir> (build/milkv-duo); what a person has to judge is in paths.toml, keyed by
function, source line and the text of that line.

--check writes nothing and fails when a table differs from what would be written.
One difference passes, with a note: the SHA-256 of an ELF file whose loaded_sha256
is the same. That one covers all that the ELF puts in memory, so the tables have
the right addresses and bounds, but they were made from another build of the same
code: in another directory, or at another commit. ipath.py takes only the very
file that sha256 names. Before bounds are computed for a measured image, generate
the tables from that image; --check --exact then fails on any other file.

The path search is that of ipath.py with unit costs: what it needs a bound or a
target set for is what the tables have to give. No cycle number that this script
computes is a bound, and none is printed.

How a judgement finds its address:
  loop      a loop whose header or latch belongs to the loop statement at
            file:line, or to a line listed in `at` when the statement has no code.
            bound is the number of rounds. `effects` lists lines with an effect
            that only a round has; where no pass from the header avoids them, the
            header begins a round each time it runs, and the back edges are one
            fewer than the rounds (Tables.turned)
            `on` gives a bound of its own for the paths it names
  region    an instruction of a cycle that has several entries
            A loop that got several nested headers keeps one bound for all of
            them (kind `within`): the outermost has the row, the others name it
  total     a branch that caps a count over nested loops (ipath.py, Paths.cap)
  count     the instructions of function `in` that belong to a line of `lines`,
            also those inlined there: how often each runs in one call of it
  indirect  the indirect jump that belongs to file:line
  site      the access to a device on file:line, in every copy of the line: its stores, and
            with `reads` its last load, after those that fetch the address. A line of
            `file` that matches the pattern of [device] has to be a site, or be listed
            there as `elsewhere`, which fails once a path meets it
  never     a function or a call that does not run; the branches that lead
            nowhere else are excluded (class Never)
Interrupts-off windows are not listed by a person. Every instruction that can
turn interrupts off starts one, and the walk (class Window) follows it to each
instruction that turns them on again. A window that cannot be followed gets a row
`open:<why>`, which keeps ipath.py from giving any lock class a bound.

Exit 0 written (or equal); 1 a key that does not match, a loop or an indirect
jump on a path without an entry, an entry that nothing uses, or a stale table;
2 an input that cannot be read.
"""

import argparse
import bisect
import collections
import io
import os
import re
import struct
import subprocess
import tomllib

import ipath
import tables as t

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SIE = "sstatus"
PATHS = ("config", "build", "path", "segment", "endpoint", "lock_class", "entry", "exit",
         "elf", "sha256", "loaded_sha256", "load", "irq", "symbol", "source", "lock_number",
         "stops", "ways", "rests")
LOOPS = ("elf", "address", "bound", "source", "evidence_file", "evidence_id", "status",
         "kind", "paths", "symbol")
EXCLUDED = ("elf", "address", "excluded", "source", "evidence_id", "status", "paths",
            "symbol")
INDIRECT = ("elf", "address", "targets", "source", "evidence_id")
SITES = ("elf", "address", "class", "source", "symbol")
PARAMS = ("load", "name", "value", "source", "evidence_id")


NEVER = "it runs only if a function runs that is said never to"


class Unit:
    """Every cost class costs one; the result only ranks paths."""

    def has(self, c):
        return ":" not in c

    def get(self, c, seen=()):
        return 1


class Source:
    """Lines of the source tree, and the check that a key still names its line."""

    def __init__(self):
        self.files = {}

    def lines(self, f):
        if f not in self.files:
            with open(os.path.join(ROOT, f), encoding="utf-8") as h:
                self.files[f] = h.read().split("\n")
        return self.files[f]

    def check(self, f, line, text):
        got = self.lines(f)[line - 1].strip() if line <= len(self.lines(f)) else ""
        if not text or not got.startswith(text):
            raise t.Failed(f"{f}:{line} is {got!r}, the key says {text!r}")

    def statement(self, f, line):
        """The lines of a loop statement's own header: up to its closing paren."""
        depth, seen, n = 0, False, line
        for n in range(line, line + 12):
            s = self.lines(f)[n - 1]
            depth += s.count("(") - s.count(")")
            seen |= "(" in s
            if not seen or depth <= 0:
                break
        return range(line, n + 1)


class Image:
    """An ELF with its source lines."""

    def __init__(self, path, commit=""):
        self.path = path
        self.elf = ipath.Elf(path)
        self.loaded = t.loaded_sha(path, commit)
        self.starts = sorted(self.elf.names)
        self.frames = {}
        self.targets = {}
        self.shapes, self.preds = {}, {}
        self.order = sorted(self.elf.insns)

    def start(self, a):
        return self.starts[bisect.bisect_right(self.starts, a) - 1]

    def name(self, a):
        s = self.start(a)
        return f"{self.elf.names[s]}+{a - s:#x}"

    def data_symbols(self):
        tool = os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + "nm"
        r = subprocess.run([tool, self.path], capture_output=True, text=True, check=True)
        return {x[2]: int(x[0], 16) for x in map(str.split, r.stdout.splitlines()) if len(x) == 3}

    def load_lines(self, addrs):
        """Inline frames of every address, innermost first: [(function, file, line)]."""
        addrs = sorted({a for a in addrs if a not in self.frames})
        if not addrs:
            return
        tool = os.environ.get("ADDR2LINE") or \
            os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + "addr2line"
        try:
            r = subprocess.run([tool, "-a", "-i", "-f", "-e", self.path],
                               input="\n".join(f"{a:x}" for a in addrs) + "\n",
                               capture_output=True, text=True, check=False)
        except OSError as e:
            raise t.Invalid(f"{tool}: {e.strerror}") from e
        if r.returncode:
            raise t.Invalid(f"{tool} {self.path}: {r.stderr.strip()}")
        now, fn = None, None
        for line in r.stdout.splitlines():
            if re.fullmatch(r"0x[0-9a-f]+", line):
                now, fn = self.frames.setdefault(int(line, 16), []), None
            elif fn is None:
                fn = line
            else:
                m = re.match(r"(.*):(\d+|\?)", line)
                f = os.path.normpath(m.group(1))
                if os.path.isabs(f):
                    f = os.path.relpath(f, ROOT)
                now.append((fn, f, int(m.group(2)) if m.group(2).isdigit() else 0))
                fn = None

    def lines(self, a):
        if a not in self.frames:
            self.load_lines([a])
        return self.frames[a]

    def next(self, a):
        """What can run after a in its function; nothing after a call that never returns."""
        f = self.start(a)
        if f not in self.shapes:
            p = Finder(self.elf, self.targets)
            p.settle(f)
            self.shapes[f] = {x: [n for n in k[0] if self.start(n) == f] if k and (
                not k[1] or any(c in p.returns for c in k[1])) else []
                for x, k in p.walk(f).items()}
        return self.shapes[f].get(a, [])

    def body(self, h, latches):
        """The natural loop of header h, calls taken to come back."""
        f, p = self.start(h), Finder(self.elf, self.targets)
        if f not in self.preds:
            pred = self.preds[f] = collections.defaultdict(list)
            for a in self.within(f):
                for n in p.flow(self.elf.insns[a])[0]:
                    pred[n].append(a)
        return ipath.reachable(latches, self.preds[f], {h}) | {h}

    def within(self, f):
        """The instructions of the function that begins at f."""
        k = bisect.bisect_right(self.starts, f)
        end = self.starts[k] if k < len(self.starts) else self.order[-1] + 1
        return self.order[bisect.bisect_left(self.order, f):bisect.bisect_left(self.order, end)]

    def reach(self, a):
        seen, queue = set(), [a]
        while queue:
            x = queue.pop()
            if x not in seen:
                seen.add(x)
                queue += self.next(x)
        return seen


class Finder(ipath.Paths):
    """ipath's search; a loop or an indirect jump without an entry is noted, not fatal."""

    def __init__(self, elf, targets, regions=(), cuts=None, totals=None, stops=(), ways=None):
        self.unknown, self.kept, self.met = set(), {}, set()
        regions = dict.fromkeys(regions, (1, "-"))
        super().__init__(elf, Unit(), {}, targets, {}, {}, regions, cuts, totals, stops=stops,
                         ways=ways)
        self.plain = Finder(elf, targets, stops=stops, ways=ways) if cuts else None
        # ipath.py itself, with every loop bounded: it has the last word, as an
        # unknown target can lead anywhere, also from code off the path.
        self.strict = ipath.Paths(elf, Unit(), Once(), targets, {}, {}, regions, cuts, totals,
                                  stops=stops, ways=ways)

    def narrowed(self, stops, ways):
        """The same search, for runs that end behind stops and whose branches go these ways."""
        out = Finder(self.elf, self.targets, self.regions, self.cuts, self.totals, stops,
                     dict(ways))
        # what one instruction does is the same for all of them
        for x, y in (out, self), (out.strict, self.strict), (out.plain, self.plain):
            if x and y:
                x.flows = y.flows
        out.unknown = self.unknown
        return out

    def forget(self):
        super().forget()
        self.latches, self.missing, self.heads = collections.defaultdict(set), set(), {}

    def longest(self, entry, goal, stack=()):
        """ipath's, but what a callee needs is kept from one path to the next."""
        if entry in stack:
            return super().longest(entry, goal, stack)
        key = entry, goal, self.charge_goal
        if key not in self.kept:
            outer = self.state()
            self.used, self.used_cuts, self.used_targets = set(), set(), set()
            self.latches, self.missing, self.heads = collections.defaultdict(set), set(), {}
            try:
                got = super().longest(entry, goal, stack)
                self.kept[key] = got, self.state()
            finally:
                mine = self.state()
                self.used, self.used_cuts, self.used_targets, self.latches, self.missing, \
                    self.heads = outer
                self.merge(mine)
            return got
        got, state = self.kept[key]
        self.merge(state)
        return got

    def state(self):
        return (self.used, self.used_cuts, self.used_targets, self.latches, self.missing,
                self.heads)

    def merge(self, state):
        self.used |= state[0]
        self.used_cuts |= state[1]
        self.used_targets |= state[2]
        for h, ls in state[3].items():
            self.latches[h] |= ls
        self.missing |= state[4]
        self.heads.update(state[5])

    def flow(self, i):
        try:
            return super().flow(i)
        except t.Failed:
            if i.addr not in self.targets:
                self.unknown.add(i.addr)
            jump = i.op == "jr" or i.args[0] in ("zero", "t1")  # t1: a PLT entry
            return ([] if jump else [i.addr + i.size]), [], jump

    def leads_to(self, a, goal):
        """Is there any way at all from a, which need not begin a function, to goal?"""
        for x, k in self.walk(a, goal).items():
            if x == goal or (k and ((k[2] and goal == "ret") or (
                    goal == "sret" and self.elf.insns[x].op == "sret") or (
                    goal != "ret" and any(self.can_reach(c, goal) for c in k[1])))):
                return True
        return False

    def unresolved(self, a):
        self.flow(self.elf.insns[a])
        return a in self.unknown

    def weight(self, i):  # asked for live code only
        self.met.add(i.addr)
        if i.addr in self.unknown:
            self.missing.add(i.addr)
        return super().weight(i)

    def turns(self, head, group, succ):
        self.used.add(head)
        self.latches[head] |= {a for a in group if head in succ[a]}
        return 1

    def arrivals(self, group, heads):
        if not any(a in group for a in self.regions):
            self.heads[heads[0]] = heads
            return {heads[0]: 1}
        return super().arrivals(group, heads)

    def all_once(self, nodes, succ, cost, entry):
        try:
            return super().all_once(nodes, succ, cost, entry)
        except t.Failed:
            if not self.heads:
                raise
            return ipath.ZERO  # the missing region row is reported


class Once(dict):
    """A bound of one turn for whatever loop is asked for."""

    def __missing__(self, head):
        return 1, "-"

    def __contains__(self, head):
        return True


class Never:
    """Which conditional branches go one way only, given functions that never run.

    Let N be the instructions that do not run. The calls of a function that is said
    never to run are in N, and so is an instruction when all that can follow it in
    its function is in N: it would have to be followed by one of them. Behind a call
    this holds only if the callee comes back, so not for one that can leave by
    `sret`; a crash in it ends the run before any endpoint. A function whose first
    instruction is in N is one more that never runs. A branch outside N with one
    successor in N is an excluded branch. Every step keeps the IDs it rests on.

    spared names callers from which a function does run: {function: callers}. Then
    only its other calls are in N.
    """

    def __init__(self, im, functions, calls, spared):
        p, e = Finder(im.elf, im.targets), im.elf
        self.functions, self.dead = dict(functions), {}
        flows, callers, pred = {}, collections.defaultdict(set), collections.defaultdict(set)
        for a, i in e.insns.items():
            flows[a] = nxt, to, _ = p.flow(i)
            for c in to:
                callers[c].add(a)
            for n in nxt:
                pred[n].add(a)
        queue = list(calls.items())
        for f, by in spared.items():
            ids = self.functions.pop(f)
            queue += [(a, ids) for a in callers[f] if im.start(a) not in by]
        fresh = list(self.functions)
        while queue or fresh:
            if fresh:
                f = fresh.pop()
                queue.append((f, self.functions[f]))
                for a in callers[f]:
                    to = flows[a][1]
                    if all(c in self.functions for c in to):
                        queue.append((a, frozenset().union(*(self.functions[c] for c in to))))
                continue
            d, ids = queue.pop()
            if d in self.dead:
                continue
            self.dead[d] = ids
            if d in e.names and d not in self.functions:
                self.functions[d] = ids
                fresh.append(d)
            for a in pred[d]:
                nxt, to, leaves = flows[a]
                if a in self.dead or leaves or not all(n in self.dead for n in nxt) or any(
                        not p.can_return(c) or p.can_reach(c, "sret") for c in to):
                    continue
                queue.append((a, frozenset().union(*(self.dead[n] for n in nxt))))
        self.cuts = {}
        for a, i in e.insns.items():
            if i.op in ipath.BRANCH and a not in self.dead:
                for n in flows[a][0]:
                    if n in self.dead:
                        self.cuts[a] = n


class Window:
    """Where an interrupts-off window ends: a walk that knows the nesting depth.

    kspinlock_unlock turns interrupts on again only at depth 0, so the code has a way
    past it with interrupts off. To see that an outermost hold does not take it, the
    walk starts at depth 0 and follows the depth byte, constants, the saved state of
    sstatus.SIE and the spill slots of the stack frame; whatever else is loaded is
    unknown. A value is (mask, bits): the bits of mask are known. Where ways meet,
    what differs becomes unknown. A way is dropped only if a branch on known bits
    cannot take it, or if it is an excluded branch; run returns these. Assumed: a store through a pointer that is not known does not
    write the depth byte or a spill slot.
    """

    FULL = 2 ** 64 - 1
    DEEP = 8  # nested locks; more, or less than none, is a way the walk got wrong
    SAVED = {"sp", "gp", "tp", *(f"s{k}" for k in range(12))}

    def __init__(self, im, depth, finder):
        self.im, self.ins, self.depth, self.p = im, im.elf.insns, depth, finder
        self.off = im.elf.irq_off_sites()
        self.memo, self.active, self.assumed = {}, [], set()
        self.leans = collections.defaultdict(set)  # {call: unfinished ones that it came to}
        self.ups = {}  # {(function, depth): what above() says}
        self.on = set()  # where a walk may go on with interrupts on, or got lost

    def outermost(self, pointers, traps):
        """Which instructions that turn interrupts off can run while they are on.

        Only these begin a window. Any other one runs with interrupts off already, so
        the window that turned them off goes on through it and its rows cover it.

        The set is the least one that is closed under this. Interrupts can be on where a
        function begins whose address is a value anywhere or that nobody calls, but for a
        trap vector; behind an instruction that can run with them on; in and behind what
        that one calls; and behind whatever ends a walk that began at one of the results. A
        walk that loses its way (a jump or a depth that is not known, recursion) makes the
        rest count as on. So what is left out of the set is left out because of the code
        alone: the excluded branches are not used. Assumed, as for every walk: a store
        through a pointer that is not known does not write the depth byte.
        """
        out, seen = set(), set()
        queue = [f for f in self.im.starts if f not in traps and (
            f in pointers or not any(self.callers[f]))]
        for f in traps:  # an exception can come with a lock held
            for depth in range(self.DEEP):
                self.walk(f, depth, {"sp": ("sp", 0)})
        while queue or self.on - seen:
            a = queue.pop() if queue else (self.on - seen).pop()
            if a in seen or a not in self.ins:
                continue
            seen.add(a)
            i = self.ins[a]
            nxt, calls, _ = self.p.flow(i)
            if a in self.off:
                out.add(a)
                regs = self.before(a)
                self.step(i, regs, 0, True)
                self.walk(a + i.size, 0, regs)
                if i.op == "csrrci":
                    continue
            queue += [*nxt, *calls]
            if a in self.p.unknown:
                queue += self.lost(a)
        return out

    def lost(self, a):
        """Where a jump or a call without known targets can go on in its function."""
        i = self.ins[a]
        return [a + i.size] if i.op == "jalr" and i.args[0] != "zero" else self.im.within(
            self.im.start(a))

    def run(self, at, trap=False):
        """([(entry, what turns interrupts on)], why not all, excluded branches)

        A window that returns to its caller with interrupts off goes on behind every call
        of the function, and so on up. Then the entry is the call, as a way from there
        through the function contains the window.
        """
        if trap:
            ends, _, why, met, ways = self.walk(at, 0, {"sp": ("sp", 0)})
            return [(at, ends, self.one(ways))], sorted(why), met
        regs = self.before(at)
        self.step(self.ins[at], regs, 0, True)
        ends, back, why, met, ways = self.walk(at + self.ins[at].size, 0, regs)
        holds, seen = [(at, ends, self.one(ways))], set()
        queue = [(self.im.start(at), d) for d in back]
        while queue:
            f, d = queue.pop()
            if (f, d) in seen:
                continue
            seen.add((f, d))
            more, lost, cuts, back = self.above(f, d)
            if lost:  # what the other callers do cannot close it any more
                why.add("it returns to its caller with interrupts off" + lost)
                break
            holds += more
            met |= cuts
            queue += back
        return holds, sorted(why), met

    @staticmethod
    def one(ways, without=()):
        """The branches that went one way only, whenever a walk came to them."""
        return frozenset((a, *to) for a, to in ways.items() if len(to) == 1 and a not in without)

    def above(self, f, depth):
        """What follows when f returns at this depth with interrupts off, for each call.

        ([(the call, what turns interrupts on, the ways of its branches)], why it is not known or "", excluded
        branches, [(the caller, depth)] of those that return with interrupts off, too)
        """
        if (f, depth) in self.ups:
            return self.ups[f, depth]
        calls, tails = self.callers[f]
        holds, lost, met = [], "", set()
        back = [(self.im.start(a), depth) for a in tails]
        if f in self.taken:
            lost = f"; `{self.im.elf.names[f]}` can be called through a pointer"
        inside = set() if lost else set().union(*(self.p.walk(g) for g in self.p.closure(f)))
        for a in () if lost else sorted(calls):
            ends, up, w, cuts, ways = self.walk(a + self.ins[a].size, depth, {"sp": ("sp", 0)})
            if w:
                lost = f"; the call at {where(self.im, a)}: {min(w)}"
            elif any(x == "sret" or x in inside for x in ends):
                # the way from the call could end there before the window begins
                lost = f"; it ends behind the call at {where(self.im, a)} in code that is shared"
            if lost:
                break
            # the function itself also runs from its start here, where other ways are open
            holds.append((a, ends, self.one(ways, inside)))
            met |= cuts
            back += [(self.im.start(a), x) for x in up]
        self.ups[f, depth] = holds, lost, met, back
        return self.ups[f, depth]

    def index(self, pointers):
        """Who calls and who jumps to each function, and whose address is a value."""
        self.callers = collections.defaultdict(lambda: (set(), set()))
        starts = set(self.im.starts)
        for a, i in self.ins.items():
            nxt, calls, _ = self.p.flow(i)
            for c in calls:
                self.callers[c][0].add(a)
            for n in nxt:
                if n in starts and self.im.start(a) != n and n != a + i.size:
                    self.callers[n][1].add(a)
                elif n in starts and n == a + i.size:  # it runs on into the next symbol
                    self.callers[n][1].add(a)
                elif self.im.start(n) != self.im.start(a):  # into the middle of a function
                    self.callers[self.im.start(n)][1].add(a)
        self.taken = starts & pointers

    def before(self, at):
        """What registers and stack slots hold when the window begins.

        The hold is an outermost one, so interrupts are on at the site. They were on
        at a read of sstatus, too, if nothing between could switch them: what was read
        is forgotten at a call and at a write of sstatus.
        """
        f, states = self.im.start(at), {}
        queue = [(f, {"sp": ("sp", 0)})]
        while queue:
            a, regs = queue.pop()
            if a in states:
                new = {k: m for k in states[a].keys() & regs.keys()
                       if (m := self.meet(states[a][k], regs[k]))}
                if new == states[a]:
                    continue
                regs = new
            states[a], regs = regs, dict(regs)
            i = self.ins.get(a)
            if not i or a == at:
                continue
            nxt, calls, _ = self.p.flow(i)
            self.step(i, regs, 0, True)
            if calls or (i.op.startswith("csr") and i.args[1] == SIE and i.args[2] != "zero"):
                regs = {k: v for k, v in regs.items() if k == "sp"}
            queue += [(n, regs) for n in nxt if self.im.start(n) == f]
        return dict(states.get(at, {"sp": ("sp", 0)}))

    def call(self, f, depth):
        """The same for a callee, and the depths it returns with."""
        key = f, depth
        if key in self.active:
            self.assumed.add(key)  # checked when the outer one is done
            self.lean([key])
            return set(), {depth}, set(), set(), {}
        if key not in self.memo:
            self.active.append(key)
            before = set(self.memo)
            got = self.walk(f, depth, {"sp": ("sp", 0)})
            self.active.pop()
            if key in self.assumed and got[1] - {depth}:
                # what was found inside on the wrong assumption is no longer clean
                why = f"recursion that changes the nesting depth in `{self.im.elf.names[f]}`"
                for x in [got] + [self.memo[k] for k in self.memo.keys() - before]:
                    x[2].add(why)
            self.memo[key] = got
            for k, on in self.leans.items():
                if key in on and k != key:  # what it got from this one was not there yet
                    on.remove(key)
                    for x, y in zip(self.memo[k], got, strict=True):
                        if x is self.memo[k][4]:
                            for b, to in y.items():
                                x.setdefault(b, set()).update(to)
                        elif x is not self.memo[k][1]:
                            x |= y
            self.leans[key].discard(key)
        self.lean(self.leans[key])
        return self.memo[f, depth]

    def lean(self, keys):
        """Every call that began after one of these, not finished itself, came to it."""
        for key in list(keys):
            for k in self.active[self.active.index(key) + 1:]:
                self.leans[k].add(key)

    def walk(self, start, depth, regs):
        ends, back, why, met, ways = set(), set(), set(), set(), {}
        states, queue = {(start, depth): regs}, [(start, depth)]

        def go(a, d, new):
            old = states.get((a, d))
            if old is not None:
                new = {k: m for k in old.keys() & new.keys() if (m := self.meet(old[k], new[k]))}
                if new == old:
                    return
            states[a, d] = new
            queue.append((a, d))

        while queue:
            a, d = queue.pop()
            regs, i = dict(states[a, d]), self.ins.get(a)
            if not i:
                why.add("it runs into no instruction")
                continue
            if i.op in ("csrrsi", "csrrs", "csrrw", "csrrwi") and i.args[1] == SIE and \
                    i.args[2] != "zero":
                if not (int(i.args[2], 0) & 2 if i.op.endswith("i") else self.known_on(i, regs)):
                    why.add(f"sstatus gets a value that is not known at {where(self.im, a)}")
                ends.add(a)
                self.on.add(a + i.size)
                continue
            if i.op == "sret":
                ends.add("sret")
                continue
            nxt, calls, leaves = self.p.flow(i)
            if a in self.p.unknown:
                why.add(f"indirect jump without a target set at {where(self.im, a)}")
                self.on.update(self.lost(a))
            if leaves:
                back.add(d)
            if calls:
                for c in calls:
                    if not self.p.can_return(c) and not self.p.can_reach(c, "sret"):
                        continue  # a crash
                    circle = (c, d) in self.active
                    e, after, w, cuts, more = self.call(c, d)
                    for b, to in more.items():
                        ways.setdefault(b, set()).update(to)
                    if e or circle or any(x.startswith("recursion") for x in w):
                        self.on.update(nxt)
                    ends |= e
                    why |= w
                    met |= cuts
                    for x in after:
                        keep = {k: v for k, v in regs.items()
                                if k in self.SAVED or isinstance(k, int)}
                        for n in nxt:
                            go(n, x, keep)
                continue
            if i.op in ipath.BRANCH:
                if a in self.p.cuts:
                    met.add(a)
                both = len(set(nxt)) == 2
                nxt = [n for n in self.choose(i, regs) if n in nxt]
                if both:
                    ways.setdefault(a, set()).update(nxt)
            new = self.step(i, regs, d, False)
            if new is None:
                why.add(f"the nesting depth is not known at {where(self.im, a)}")
                self.on.update(nxt)
                continue
            if new > self.DEEP:
                why.add(f"the nesting depth leaves 0 to {self.DEEP} at {where(self.im, a)}")
                self.on.update(nxt)
                continue
            for n in nxt:
                go(n, new, regs)
        return ends, back, why, met, ways

    def known_on(self, i, regs):
        v = regs.get(i.args[2])
        return bool(v) and v[0] != "sp" and v[0] & v[1] & 2

    @staticmethod
    def meet(x, y):
        if x == y:
            return x
        if "sp" in (x[0], y[0]):
            return None
        m = x[0] & y[0] & ~(x[1] ^ y[1])
        return (m, x[1] & m) if m else None

    def choose(self, i, regs):
        x, y = (self.value(regs, r) for r in i.args[:2])
        to, nxt = int(i.args[-1], 16), i.addr + i.size
        m = x[0] & y[0]
        if (x[1] ^ y[1]) & m and i.op in ("beq", "bne"):
            return [to if i.op == "bne" else nxt]
        if m != self.FULL:
            return [to, nxt]
        a, b = x[1], y[1]
        if i.op in ("blt", "bge"):
            a, b = (v - ((v >> 63) << 64) for v in (a, b))
        yes = {"beq": a == b, "bne": a != b, "blt": a < b, "bltu": a < b,
               "bge": a >= b, "bgeu": a >= b}[i.op]
        return [to if yes else nxt]

    def value(self, regs, r):
        v = (self.FULL, 0) if r == "zero" else regs.get(r)
        return v if v and v[0] != "sp" else (0, 0)

    def address(self, regs, operand):
        m = re.fullmatch(r"(-?\w+)\((\w+)\)", operand)
        if not m:
            return None
        v, off = regs.get(m.group(2)), int(m.group(1), 0)
        if v and v[0] == "sp":
            return "sp", v[1] + off
        v = self.value(regs, m.group(2))
        return (None, (v[1] + off) & self.FULL) if v[0] == self.FULL else None

    def step(self, i, regs, depth, on):
        """Run one instruction that is no jump; the new depth, None if unknown."""
        op, args = i.op, i.args
        if op in ipath.BRANCH or op in ("jal", "jalr", "jr", "j"):
            return depth
        if op in ipath.STORE:
            to = self.address(regs, args[1])
            if to and to[0] == "sp":
                old = {k for k in regs if isinstance(k, int) and abs(k - to[1]) < 8}
                for k in old:
                    del regs[k]
                if op == "sd" and args[0] in regs:
                    regs[to[1]] = regs[args[0]]
            elif to and to[1] == self.depth:
                v = self.value(regs, args[0])
                return v[1] & 255 if v[0] & 255 == 255 else None
            return depth
        rd = args[0]
        new = None
        if op in ipath.LOAD:
            at = self.address(regs, args[1])
            if at and at[0] == "sp" and op == "ld":
                new = regs.get(at[1])
            elif at and at[0] is None and at[1] == self.depth:
                new = (self.FULL, depth)
        elif op.startswith("csrr") and args[1] == SIE:
            new = (2, 2 if on else 0)
        elif op == "auipc":
            hi = int(args[1], 0)
            new = (self.FULL, (i.addr + ((hi - ((hi >> 19) << 20)) << 12)) & self.FULL)
        elif op == "lui":
            hi = int(args[1], 0)
            new = (self.FULL, ((hi - ((hi >> 19) << 20)) << 12) & self.FULL)
        elif op == "addi" and regs.get(args[1], (0,))[0] == "sp":
            new = ("sp", regs[args[1]][1] + int(args[2], 0))
        elif op == "addi" and int(args[2], 0) == 0:
            new = self.value(regs, args[1])
        elif op in ("addi", "addiw", "andi", "slli", "srli", "ori", "xori"):
            new = self.compute(op, self.value(regs, args[1]), (self.FULL, int(args[2], 0) & self.FULL))
        elif op in ("add", "and", "or", "sub", "addw", "xor"):
            new = self.compute(op, self.value(regs, args[1]), self.value(regs, args[2]))
        regs.pop(rd, None)
        if new and new[0] and rd != "zero":
            regs[rd] = new
        return depth

    def compute(self, op, x, y):
        full = self.FULL
        if op in ("addi", "add", "addiw", "addw", "sub"):
            if x[0] != full or y[0] != full:
                return None
            v = (x[1] - y[1] if op == "sub" else x[1] + y[1]) & full
            if op.endswith("w"):
                v &= 2 ** 32 - 1
                v = (v - ((v >> 31) << 32)) & full
            return full, v
        if op in ("andi", "and"):
            m = (x[0] & y[0]) | (x[0] & ~x[1]) | (y[0] & ~y[1])
            return m & full, x[1] & y[1] & m
        if op in ("ori", "or"):
            m = (x[0] & y[0]) | x[1] | y[1]
            return m, (x[1] | y[1]) & m
        if op in ("xori", "xor"):
            return x[0] & y[0], (x[1] ^ y[1]) & x[0] & y[0]
        n = y[1]
        if op == "slli":
            return ((x[0] << n) | (2 ** n - 1)) & full, (x[1] << n) & full
        return (x[0] >> n) | (full ^ (full >> n)), x[1] >> n


def where(im, a):
    f = im.lines(a)[0]
    return f"{f[1]}:{f[2]}" if f[2] else im.name(a)


class Tables:
    def __init__(self, a, j):
        self.j, self.src, self.bad = j, Source(), []
        self.out = os.path.abspath(a.out)
        self.images = {}
        for name, rel in j["elf"].items():
            p = os.path.join(a.build, rel)
            if not os.path.exists(p):
                raise t.Invalid(f"{p}: not built")
            self.images[name] = Image(p, commit_of(os.path.dirname(p)) if name == "kernel" else "")
        self.k = self.images["kernel"]
        self.data = self.k.data_symbols()
        self.assumed = {x["id"]: x for x in j["assumption"]}
        self.ids = collections.Counter()
        self.inside = []  # what turns interrupts off while they are off
        self.paths, self.found = [], {n: {} for n in self.images}
        self.used_cuts = collections.defaultdict(set)
        self.used_to = {n: set() for n in self.images}
        self.finders, self.never, self.narrow = {}, {}, {}
        self.sized, self.bounded = {}, set()  # loops over a length, and those with a bound
        self.before = {}  # what reaching() and constant() found, for a number of targets
        self.numbers = self.lock_numbers(*j["lock_class"]["numbers"])

    def fail(self, s):
        self.bad.append(s)

    def evidence(self, e, what):
        for i in e["id"].split(","):
            if i not in self.assumed:
                self.fail(f"{what}: no assumption {i}")
            self.ids[i] += 1
        if e.get("status", "Asserted") != "Asserted":
            self.fail(f"{what}: only Asserted is supported, no proof is run here")

    def lock_numbers(self, f, enum):
        """{class: its number} from the enum, which a measurement prints as a number."""
        text = re.sub(r"/\*.*?\*/", "", "\n".join(self.src.lines(f)), flags=re.S)
        m = re.search(rf"enum {enum} \{{(.*?)\}}", text, re.S)
        names = [x.strip() for x in m[1].split(",") if x.strip()] if m else []
        if not names or not names[0].endswith("= 0") or any("=" in x for x in names[1:]):
            raise t.Failed(f"{f}: enum {enum} does not count from 0")
        return {x.partition(" ")[0].removeprefix("LOCK_CLASS_"): n for n, x in enumerate(names)}

    def sites(self):
        """Rows for the instructions that access a device."""
        out = []
        for d in self.j["device"]:
            im, f = self.images[d.get("elf", "kernel")], d["file"]
            im.load_lines(im.elf.insns)
            code = collections.defaultdict(lambda: collections.defaultdict(list))
            for a in im.order:
                for g, n in {x[1:] for x in im.lines(a)}:
                    if g == f:  # apart for every chain of calls that it was inlined through
                        code[n][im.start(a), im.lines(a)[-1]].append(a)
            sites = {e["line"]: e for e in d["site"]}
            for n, text in enumerate(self.src.lines(f), 1):
                if re.search(d["pattern"], text) and not text.startswith("#") and \
                        n not in sites and n not in d["elsewhere"]:
                    self.fail(f"{f}:{n}: a device access that is no site")
            for n in d["elsewhere"]:
                if not re.search(d["pattern"], self.src.lines(f)[n - 1]):
                    self.fail(f"{f}:{n}: no device access")
                met = {a for (image, *_), s in [*self.finders.items(), *self.narrow.items()]
                       if self.images[image] is im
                       for a in s.met}
                if any(a in met for x in code[n].values() for a in x):
                    self.fail(f"{f}:{n}: a device access on a path that is no site")
            for n, e in sorted(sites.items()):
                self.src.check(f, n, e["text"])
                if not code[n]:
                    self.fail(f"{f}:{n}: the device access has no code")
                for at in code[n].values():
                    ops = {x: [a for a in at if im.elf.insns[a].op in y] for x, y in (
                        ("load", ipath.LOAD), ("store", ipath.STORE))}
                    got = ops["store"] + (ops["load"][-1:] if e.get("reads") else [])
                    if len(got) != e.get("reads", 0) + e.get("writes", 0):
                        self.fail(f"{f}:{n}: {len(got)} accesses in {where(im, at[0])}")
                    out += [dict(elf=im.elf.name, address=f"{a:x}", source=f"{f}:{n}",
                                 symbol=im.name(a), **{"class": e["class"]}) for a in sorted(got)]
        for x in self.j["build"]["device_tests"]:
            self.src.check(*x)
        # A driver that [[device]] does not list: its function reads where the device is.
        for name in self.j["build"]["device_base"]:
            im = self.images["kernel"]
            held = {im.start(int(x["address"], 16)) for x in out if x["elf"] == im.elf.name}
            met = {a for (image, *_), s in [*self.finders.items(), *self.narrow.items()]
                       if self.images[image] is im
                   for a in s.met}
            users = self.refers(im, im.data_symbols()[name])
            if not users:
                self.fail(f"no code reads {name}")
            tests = {tuple(x[:2]) for x in self.j["build"]["device_tests"]}
            for a in sorted(users & met):
                if im.start(a) not in held and not any(x[1:] in tests for x in im.lines(a)):
                    self.fail(f"{im.name(a)} on a path reads {name} and has no site")
        return out

    @staticmethod
    def refers(im, to):
        """The auipc instructions that form the address `to` with one of the next 8."""
        out = set()
        for n, a in enumerate(im.order):
            i = im.elf.insns[a]
            if i.op != "auipc":
                continue
            hi = (int(i.args[1], 0) ^ 0x80000) - 0x80000 << 12
            for b in im.order[n + 1:n + 9]:
                x = im.elf.insns[b]
                m = re.fullmatch(rf"(-?\d+)\({i.args[0]}\)", x.args[-1]) or \
                    x.op == "addi" and x.args[1] == i.args[0] and re.match(r"(-?\d+)", x.args[2])
                if m and (a + hi + int(m[1])) % 2 ** 64 == to:
                    out.add(a)
                if x.args[0] == i.args[0] and x.op not in ipath.STORE:
                    break  # another value
        return out

    # ---- indirect jumps

    def indirects(self):
        """Each jump of these lines goes to one of the targets of the entry."""
        for e in self.j["indirect"]:
            im = self.images[e.get("elf", "kernel")]
            e["_at"] = {}
            for x in e.get("at", ()):
                e["_at"][self.anchor(im, x)] = [self.symbol(im, y) for y in e["targets"]], x
            for fn, f, n, text in e.get("sites", ()):
                at = self.jumps(im, fn, f, n, text)
                for a in at:
                    e["_at"][a] = self.arms(im, a, e.get("cases")) if e.get("table") else \
                        [self.symbol(im, x) for x in e["targets"]], f"{f}:{n}"
            if "pointer" in e or e.get("table") == "all":
                self.many(im, e)
            im.targets.update({a: to for a, (to, _) in e["_at"].items()})
            self.evidence(e, f"indirect {e['why']}")

    def many(self, im, e):
        """Every jump of the image that no entry before this one names and that goes

        through the variable `pointer`, which has one value: a function, or the structure
        that the function `init` fills and whose fields have one value each; or
        for table = "all", to an entry of a jump table that can be read.
        """
        p = Finder(im.elf, im.targets)
        at = [a for a in im.order if im.elf.insns[a].op in ("jalr", "jr") and p.unresolved(a)]
        im.load_lines(at)
        if "pointer" in e:
            var = im.data_symbols()[e["pointer"]]
            fields = self.fields(im, e["init"], var) if "init" in e else {}
        for a in at:
            if "pointer" not in e:
                try:
                    to = sorted(set(self.jump_table(im, a)[0]))
                except t.Failed:
                    continue
            else:
                off = self.loaded(im, a, im.elf.insns[a].args[-1].partition("(")[2][:-1], var,
                                  "init" in e)
                if off is None:
                    continue
                if "init" in e and off not in fields:
                    self.fail(f"{im.name(a)}: {e['init']} does not set field {off}")
                    continue
                to = [fields[off]] if "init" in e else [self.symbol(im, x) for x in e["targets"]]
            e["_at"][a] = to, where(im, a)
        if not e["_at"]:
            self.fail(f"indirect {e['why']}: no jump")

    def loaded(self, im, at, reg, var, field):
        """The field of *var, or 0 for var itself, that reg holds at a jump; else None."""
        ins, got = im.elf.insns, set()
        for d in self.reaching(im, at, reg):
            m = d and ins[d].op == "ld" and re.fullmatch(r"(-?\d+)\((\w+)\)", ins[d].args[1])
            if not m:
                return None
            if field:
                got.add(int(m[1]) if self.loaded(im, d, m[2], var, False) == 0 else None)
            else:
                base = self.constant(im, d, m[2])
                got.add(0 if base is not None and (base + int(m[1])) % 2 ** 64 == var else None)
        return got.pop() if len(got) == 1 else None

    def fields(self, im, init, var):
        """{offset: function} of what init stores into the structure at variable var."""
        out = {}
        for a in im.within(self.symbol(im, init)):
            i = im.elf.insns[a]
            to = self.constant(im, a, i.args[0]) if i.op == "sd" else None
            if to is None or to % 2 ** 64 not in im.elf.names:
                continue
            off, _, base = i.args[1][:-1].partition("(")
            if self.loaded(im, a, base, var, False) != 0:
                continue
            if int(off) in out:
                raise t.Failed(f"{init} sets field {off} twice")
            out[int(off)] = to % 2 ** 64
        return out

    def jumps(self, im, fn, f, n, text):
        """The indirect jumps of function fn that belong to a source line."""
        self.src.check(f, n, text)
        lo, hi = self.extent(im, fn)
        js = [a for a in im.elf.insns if lo <= a < hi and im.elf.insns[a].op in ("jalr", "jr")]
        im.load_lines(js)
        p = Finder(im.elf, {})
        at = [a for a in js if any((g, k) == (f, n) for _, g, k in im.lines(a)) and
              p.unresolved(a)]
        if not at:
            self.fail(f"{f}:{n}: no indirect jump in {fn}")
        return at

    def exclude(self):
        """The branches that the functions which never run leave one way."""
        self.scopes = ["irqoff"] + list(dict.fromkeys(p["path"] for p in self.j["path"]))
        said = {(n, s): ({}, {}, {}) for n in self.images for s in self.scopes}
        for e in self.j["never"]:
            self.evidence(e, f"never {e['id']}")
            im = self.images[e.get("elf", "kernel")]
            for s in e.get("paths", self.scopes):
                fs, calls, spared = said[e.get("elf", "kernel"), s]
                if "except" in e:
                    by = {self.symbol(im, x) for x in e["except"]}
                    spared.update({self.symbol(im, x): by for x in e["functions"]})
                fs.update({self.symbol(im, x): frozenset([e["id"]])
                           for x in e.get("functions", ())})
                calls.update({self.anchor(im, x): frozenset([e["id"]])
                              for x in e.get("calls", ())})
                calls.update({a: frozenset([e["id"]]) for x in e.get("sites", ())
                              for a in self.jumps(im, *x)})
        self.live(said)
        same = {}  # scopes that exclude the same share one search
        for (n, s), (fs, calls, spared) in said.items():
            im = self.images[n]
            key = n, *(tuple(sorted(x.items())) for x in (fs, calls)), str(sorted(spared.items()))
            if key not in same:
                v = Never(im, fs, calls, spared) if fs or calls else None
                regions = [self.anchor(im, e["at"]) for e in self.j.get("region", [])
                           if e.get("elf", "kernel") == n]
                cuts = v.cuts if v else None
                totals = {self.anchor(im, e["at"]): (1, "-") for e in self.j.get("total", [])
                          if e.get("elf", "kernel") == n}
                same[key] = v, Finder(im.elf, im.targets, regions, cuts, totals)
            self.never[n, s], self.finders[n, s] = same[key]

    def live(self, said):
        """Leave the arms of a switch out that never run on the measured paths."""
        for e in self.j["indirect"]:
            if not e.get("live"):
                continue
            image = e.get("elf", "kernel")
            im, ids = self.images[image], {e["id"]}
            dead = [Never(im, *said[image, s]).dead for s in self.scopes if s != "irqoff"]
            for a, (to, at) in e["_at"].items():
                out = [x for x in to if all(x in d for d in dead)]
                ids.update(*(d[x] for d in dead for x in out))
                im.targets[a] = [x for x in to if x not in out]
                e["_at"][a] = im.targets[a], at
            e["id"] = ",".join(sorted(ids))

    @staticmethod
    def pointers(im):
        """Every value that code forms with auipc or data holds, whatever it is for."""
        out, regs = set(), {}
        for a in im.order:
            i = im.elf.insns[a]
            if a in im.elf.names or i.op in ipath.BRANCH or i.op in ("jal", "jalr", "jr", "j"):
                regs = {} if a in im.elf.names else regs
            if i.op == "auipc":
                regs[i.args[0]] = a + ((int(i.args[1], 0) ^ 0x80000) - 0x80000 << 12)
            elif i.op == "addi" and i.args[-2] in regs:
                out.add((regs[i.args[-2]] + int(i.args[-1], 0)) % 2 ** 64)
        for data in t.allocated(im.path):
            out.update(x[0] for x in struct.iter_unpack("<Q", data[:len(data) // 8 * 8]))
        return out

    def symbol(self, im, s):
        got = im.elf.symbols.get(s, [])
        if len(got) != 1:
            raise t.Failed(f"{im.elf.name}: {len(got)} symbols {s}")
        return got[0]

    def extent(self, im, s):
        a = self.symbol(im, s)
        k = bisect.bisect_right(im.starts, a)
        # a later symbol of the same address range is a label of the assembler
        return a, im.starts[k] if k < len(im.starts) else max(im.elf.insns) + 4

    def constant(self, im, at, reg, depth=0):
        """The one constant that reg holds before at, whichever way it is reached.

        None unless every definition that reaches at gives the same constant. A spilled
        value is that of every store to its slot.
        """
        key = im.path, len(im.targets), at, reg, depth
        if key not in self.before:
            self.before[key] = self.trace(im, at, reg, depth)
        return self.before[key]

    def trace(self, im, at, reg, depth):
        ins, got = im.elf.insns, set()
        f = im.within(im.start(at))
        for d in self.reaching(im, at, reg) if depth < 8 else {None}:
            i = ins.get(d)
            if i is None:
                return None
            if i.op == "auipc":
                hi = int(i.args[1], 0)
                got.add(d + ((hi - ((hi >> 19) << 20)) << 12))
            elif i.op == "addi":
                old = 0 if i.args[1] == "zero" else self.constant(im, d, i.args[1], depth + 1)
                got.add(None if old is None else old + int(i.args[2], 0))
            elif i.op == "ld" and i.args[1].endswith("(sp)"):
                got |= {self.constant(im, x, ins[x].args[0], depth + 1) for x in f
                        if ins[x].op == "sd" and ins[x].args[1] == i.args[1]} or {None}
            else:
                return None
        return got.pop() if len(got) == 1 else None

    def reaching(self, im, at, reg):
        """The definitions of reg that reach at; None for its value on entry or a call.

        What no instruction leads to is an arm of a switch that is not read yet.
        """
        ins, key = im.elf.insns, (im.path, im.start(at), len(im.targets))
        if key not in self.before:
            p = self.before.get((im.path, len(im.targets))) or Finder(im.elf, dict(im.targets))
            self.before[im.path, len(im.targets)] = p
            f, pred = im.within(im.start(at)), collections.defaultdict(set)
            for x in f:
                nxt, to, _ = p.flow(ins[x])
                for n in nxt if all(map(p.can_return, to)) else ():
                    pred[n].add(x)
            jumps = {x for x in f if p.unresolved(x) and ins[x].args[0] == "zero"}
            for x in f:
                if not pred[x]:
                    pred[x] = jumps - {x}
            self.before[key] = p, pred
        p, pred = self.before[key]
        defs, seen, queue = set(), set(), [at]
        while queue:
            x = queue.pop()
            if x == im.start(at):
                defs.add(None)
            for y in pred[x] - seen:
                seen.add(y)
                i = ins[y]
                if p.flow(i)[1] and not reg.startswith("s"):
                    defs.add(None)  # a callee may change it
                elif i.args and i.args[0] == reg and i.op not in ipath.BRANCH | ipath.STORE:
                    defs.add(y)
                else:
                    queue.append(y)
        return defs

    def arms(self, im, at, cases):
        """The targets of a switch, or those of the named values of an enum."""
        to, index = self.jump_table(im, at)
        if not cases:
            return sorted(set(to))
        f, names = cases[0], re.findall(r"^\s*(\w+)\s*(=.*)?,", "\n".join(
            x.split("/*")[0] for x in self.src.lines(cases[0])), re.M)
        if any(v for _, v in names):
            raise t.Failed(f"{f}: an enum with values of its own")
        number = {n: k for k, (n, _) in enumerate(names)}
        back = im.elf.order[at]  # the index has to be the value as it was loaded
        while im.elf.insns[back].op in ipath.BRANCH or im.elf.insns[back].args[0] != index:
            back = im.elf.order[back]
            if im.start(back) != im.start(at):
                raise t.Failed(f"{im.elf.where(at)}: the index of the switch is not found")
        if im.elf.insns[back].op not in ("lbu", "lw", "lwu"):
            raise t.Failed(f"{im.elf.where(at)}: the index of the switch is computed")
        return sorted({to[number[c]] for c in cases[1:]})

    def jump_table(self, im, at):
        """Targets of  bltu max,i,default; slli; add; lw; add base; jr  (GCC, medany).

        The address of the table may be set up between the range check and the slli.
        """
        ins, back = im.elf.insns, [at]
        while len(back) < 5:
            back.append(im.elf.order[back[-1]])
        add2, lw, add1, sh = (ins[x] for x in back[1:])
        while sh.op in ("auipc", "addi") and sh.args[0] in add1.args[1:]:  # the address
            back[-1] = im.elf.order[back[-1]]
            sh = ins[back[-1]]
        if sh.op == "srli" and sh.args[2] == "0x1e":  # slli 32, srli 30: a 32-bit index
            high = ins[im.elf.order[sh.addr]]
            if high.op == "slli" and high.args[2] == "0x20" and high.args[0] == sh.args[1]:
                back[-1] = high.addr
                sh = high._replace(args=[sh.args[0], high.args[1], "0x2"])
        both = set(add1.args[1:]) & set(add2.args[1:]) - {add1.args[0]}
        if (add2.op, lw.op, add1.op, sh.op) != ("add", "lw", "add", "slli") or \
                sh.args[2] != "0x2" or len(both) != 1:
            raise t.Failed(f"{im.elf.where(at)}: no jump table that is understood")
        base, x = both.pop(), im.elf.order[back[-1]]
        while ins[x].op in ("auipc", "addi") and ins[x].args[0] == base:
            x = im.elf.order[x]
        bound = ins[x]
        if bound.op != "bltu" or bound.args[1] != sh.args[1]:
            raise t.Failed(f"{im.elf.where(at)}: a jump table without a range check")
        limit, lo = bound.args[0], im.start(at)
        sizes = {self.constant(im, x, limit) for x in [bound.addr]}
        start = self.constant(im, at, base)
        if None in sizes or start is None:
            raise t.Failed(f"{im.elf.where(at)}: jump table base or size not found")
        size, table = sizes.pop(), start & (2 ** 64 - 1)
        offs = struct.unpack(f"<{size + 1}i", read_memory(im.path, table, 4 * (size + 1)))
        to = [(table + o) & (2 ** 64 - 1) for o in offs]
        if any(im.start(x) != lo or x not in ins for x in to):
            raise t.Failed(f"{im.elf.where(at)}: a jump table entry leaves the function")
        return to, sh.args[1]

    # ---- holds: the irqoff paths

    def off_sites(self):
        """Every outermost lock: (address, function, file, line, text, class or None)."""
        ins = self.k.elf.insns
        offs = sorted(a for a, i in ins.items() if i.op == "csrrci" and i.args[1] == SIE)
        self.k.load_lines(offs)
        out = []
        for a in offs:
            at = [x for x in self.k.lines(a)
                  if x[1] not in self.j["lock_class"]["helpers"]] or self.k.lines(a)[-1:]
            _, f, n = at[0]
            text = self.src.lines(f)[n - 1].strip()
            if re.search(self.j["lock_class"]["call"], text):
                c = next((c for p, c in self.j["lock_class"]["locks"] if p in text), None)
                if c is None:
                    raise t.Failed(f"{f}:{n}: {text!r} takes a lock of no known class")
            else:
                c = None
            out.append((a, self.k.elf.names[self.k.start(a)], f, n, text, c))
        return out

    def windows(self):
        """One irqoff row a site and exit, or an open row that says what is missing."""
        k = self.k
        depth = self.data["pcpu_array"] + self.j["lock_class"]["depth_offset"]
        w, self.cover = Window(k, depth, self.finders["kernel", "irqoff"]), collections.defaultdict(list)
        pointers = self.pointers(k)
        w.index(pointers)
        begins = self.outermost(k, depth, pointers)
        self.callers = w.callers
        sites = {a: (f"{f}:{n}", c) for a, _, f, n, _, c in self.off_sites()}
        for a in sorted(k.elf.irq_off_sites()):
            if a not in sites:
                sites[a] = where(k, a), None
        for a, (at, c) in sorted(sites.items()):
            if a not in begins:
                self.inside.append((at, k.name(a), c or "RAW"))
                self.paths.append(self.complete(dict(
                    path="irqoff", endpoint="irqoff", lock_class="RAW", irq="off",
                    load=self.j["build"]["loads"], source=at, segment="hold", exit="-",
                    entry="inside:interrupts are off already wherever this runs"), "kernel", a))
                continue
            for lock in self.j["lock_class"]["callers"][at] if c == "(the caller's)" else \
                    [c or "RAW"]:
                self.window(lock, a, at, *w.run(a))
        for e in self.j["window"]:
            a = self.anchor(k, e["entry"])
            if "open" in e:
                self.window(e["class"], a, where(k, a), [], (e["open"],), ())
            elif "exit" in e:
                self.window(e["class"], a, where(k, a), [], (), (), e.get("measured"),
                            self.anchor(k, e["exit"]))
            else:
                self.window(e["class"], a, where(k, a), *w.run(a, trap=True))

    def outermost(self, im, depth, pointers):
        """Window.outermost, without the targets that only the measured paths have."""
        few = {a for e in self.j["indirect"] if e.get("live") or e.get("measured")
               for a in e["_at"]}
        w = Window(im, depth, Finder(im.elf, {a: x for a, x in im.targets.items() if a not in few}))
        w.index(pointers)
        return w.outermost(pointers, {self.anchor(im, e["entry"]) for e in self.j["window"]
                                      if "exit" not in e and "open" not in e})

    def window(self, lock, a, at, holds, why, met, measured=False, leave=None):
        """The rows of a window: one for each place where interrupts can come on again.

        A way to one of them that passes another has left the window there, so the rows
        say where a way stops. They also name the excluded branches that no search for
        the longest way meets and that the ends were found with.
        """
        row = dict(path="irqoff", endpoint="irqoff", lock_class=lock, irq="off",
                   load=self.j["build"]["loads"], source=at, segment="hold",
                   rests=",".join(f"{x:x}" for x in sorted(met)) or "-")
        why, rows = list(why), [(a, leave, None)] if leave else []
        for entry, ends, ways in holds:
            stops = ends - {"sret"}
            to = {x if x == "sret" else x + self.k.elf.insns[x].size for x in ends}
            rows += [(entry, x, (frozenset(stops), ways)) for x in sorted(to, key=str)]
        for entry, x, narrow in rows:
            why += self.add(row, "kernel", entry, x, measured=measured, narrow=narrow, rests=met)
        why = list(dict.fromkeys(why))
        if why or not rows:
            why = why or ["no way turns interrupts on again"]
            text = "; ".join(why[:2]) + (f"; and {len(why) - 2} more" if len(why) > 2 else "")
            self.paths.append(self.complete(dict(
                row, rests="-", entry=f"open:{text}", exit="-"), "kernel", a))
        ids = set() if why else {i for _, x, narrow in rows for i in self.excuses(narrow, met)}
        self.cover[lock].append((at, self.k.name(a), why, ids))

    # ---- other segments

    def anchor(self, im, s):
        """An address of code, as

        f               function f
        f>op#n          the n-th instruction op of f; op csrrs:cycle is one that names cycle
        f->g, f->g:12   the jump of f to g, here the one of source line 12; /n for the
                        n-th when the compiler made copies
        ...+            what follows that instruction
        """
        m = re.fullmatch(r"([\w.@]+?)(?:>([\w.:]+)#(\d+)|->([\w.@]+)(?::(\d+))?(?:/(\d+))?)?(\+?)", s)
        if not m:
            raise t.Failed(f"{s!r} is no address")
        name, op, nth, callee, line, copy, after = m.groups()
        a, hi = self.extent(im, name)
        if op:
            op, _, arg = op.partition(":")
            got = [x for x in sorted(im.elf.insns) if a <= x < hi and
                   im.elf.insns[x].op == op and (not arg or arg in im.elf.insns[x].args)]
            if len(got) < int(nth):
                raise t.Failed(f"{s}: only {len(got)} such instructions")
            a = got[int(nth) - 1]
        elif callee:
            to, p = self.symbol(im, callee), Finder(im.elf, im.targets)
            got = [x for x in sorted(im.elf.insns) if a <= x < hi and
                   im.elf.insns[x].op in ("jal", "jalr", "j", "jr") and
                   to in sum(p.flow(im.elf.insns[x])[:2], [])]
            if line:
                got = [x for x in got if any(n == int(line) for _, _, n in im.lines(x))]
            if len(got) != 1 and not 0 < int(copy or 0) <= len(got):
                raise t.Failed(f"{s}: {len(got)} such jumps")
            a = got[int(copy or 1) - 1]
        return a + im.elf.insns[a].size if after else a

    def stages(self):
        for p in self.j["path"]:
            for step in p["steps"]:
                self.step(p, *step)

    def step(self, p, name, image, *rest):
        row = dict(path=p["path"], endpoint=p["endpoint"], lock_class="-",
                   irq=p.get("irq", "on"), load=p["load"])
        if image in ("calib", "longest"):
            self.paths.append(self.complete(dict(
                row, segment=name, entry=f"{image}:{rest[0]}", exit="-", source="-"), None, None))
            return
        if image == "open":
            self.paths.append(self.complete(dict(
                row, segment=name, entry=f"open:{rest[0]}", exit="-", source="-"), None, None))
            return
        if image == "call":
            body = self.kernel_call(*rest)
            trap = [f"strap_handler_c>jalr#{n}" for n in self.table_jumps()]
            for x in trap:
                if self.symbol(self.k, body) not in self.k.targets.get(self.anchor(self.k, x), ()):
                    self.fail(f"{name}: {body} is not among the targets at {x}")
            for sub, ways in (
                    ("trap", [("__strap_entry", f"after:{x}") for x in trap]),
                    ("body", [(body, "ret")]),
                    ("back", [(x + "+", y) for x in trap for y in ("kernel_exit", "ret")]),
                    ("exit", [("kernel_exit", "sret"), ("__strap_entry->strap_handler_c:80+",
                                                        "sret")])):
                for way in ways:
                    self.step(p, f"{name}-{sub}", "kernel", *way)
            return
        im, (entry, goal) = self.images[image], rest
        what = f"{p['path']} {p['endpoint']} {name}"
        a, after = self.anchor(im, entry), goal.startswith("after:")
        x = goal if goal in ("ret", "sret") else self.anchor(im, goal.removeprefix("after:"))
        for why in self.add(dict(row, segment=name, source=where(im, a)), image, a, x, after):
            self.fail(f"{what}: {entry} to {goal}: {why}")

    def table_jumps(self):
        """Which jalr of strap_handler_c call through ksys_call_table."""
        f, n, text = self.j["build"]["call_table"]
        self.src.check(f, n, text)
        lo, hi = self.extent(self.k, "strap_handler_c")
        js = [a for a in sorted(self.k.elf.insns) if lo <= a < hi and
              self.k.elf.insns[a].op == "jalr"]
        self.k.load_lines(js)
        got = [k for k, a in enumerate(js, 1) if (f, n) in {x[1:] for x in self.k.lines(a)} and
               Finder(self.k.elf, {}).unresolved(a)]
        if not got:
            raise t.Failed(f"{f}:{n}: no call through the table")
        return got

    def kernel_call(self, stub):
        """The function that ksys_call_table has for the number libc's stub loads."""
        im = self.images["libc"]
        e = self.anchor(im, f"{stub}>ecall#1")
        i = im.elf.insns[im.elf.order[e]]
        if i.op != "addi" or i.args[:2] != ["a7", "zero"]:
            raise t.Failed(f"{stub}: no call number before ecall")
        at = self.data["ksys_call_table"] + 8 * int(i.args[2], 0)
        f, = struct.unpack("<Q", read_memory(self.k.path, at, 8))
        return self.k.elf.names[f]

    def complete(self, row, image, a):
        row = {"stops": "-", "ways": "-", "rests": "-", "config": self.j["build"]["config"],
               "build": self.j["build"]["build"], **row}
        im = self.images.get(image)
        row.update(elf=os.path.relpath(im.path, self.out) if im else "-",
                   sha256=im.elf.sha if im else "-",
                   loaded_sha256=im.loaded if im else "-")
        name = im.name(a) if im else "-"
        if im and len(im.elf.symbols[name.partition("+")[0]]) != 1:
            name = f"{a:x}"
        row["symbol"] = name
        row["lock_number"] = self.numbers.get(row["lock_class"], "-")
        if row["lock_class"] not in ("-", "RAW", *self.numbers):
            raise t.Failed(f"lock class {row['lock_class']} is not in the enum")
        return row

    def excuses(self, narrow, met):
        """The IDs that say why some code never runs in a window."""
        cuts = self.finder("kernel", "irqoff", narrow).used_cuts | set(met)
        v = self.never["kernel", "irqoff"]
        return {i for c in cuts for x in v.dead[v.cuts[c]] for i in x.split(",")}

    def finder(self, image, path, narrow):
        if not narrow:
            return self.finders[image, path]
        key = image, path, narrow
        if key not in self.narrow:
            self.narrow[key] = self.finders[image, path].narrowed(*narrow)
        return self.narrow[key]

    def add(self, row, image, entry, goal, after=False, measured=False, narrow=None, rests=()):
        """Add the row, or say what ipath.py still needs for it."""
        im, s = self.images[image], self.finder(image, row["path"], narrow)
        s.forget()
        s.charge_goal = after
        try:
            got = s.longest(entry, goal)
        except t.Failed as e:
            return [short(str(e))]
        if got is None:
            return [NEVER if s.plain and s.plain.leads_to(entry, goal) else
                    "the exit is not reached"]
        why = [f"indirect jump without targets at {where(im, x)}" for x in sorted(s.missing - {goal})]
        why += [f"cycle with {len(h)} entries at {where(im, x)}" for x, h in s.heads.items()]
        heads = {h: s.latches[h] for h in s.used if h in s.latches}
        im.load_lines([a for h, ls in heads.items() for a in ls | {h}])
        measured, sized = measured or row["path"] != "irqoff", {}
        for h, ls in sorted(heads.items()):
            got = self.judged(im, image, h, ls)
            if len(got) == 1 and "size" in got[0] and not measured:
                f, unit, *through = got[0]["size"]
                n, names, lost = self.sizes(im, self.symbol(im, f), s.met,
                                            {self.symbol(im, x) for x in through}, got[0])
                if lost:
                    why.append(f"the length of a call of `{f}` is not known at {where(im, lost)}")
                sized[h] = n, names, unit
            elif len(got) != 1 or "bound" not in got[0] or got[0].get("measured") and not measured:
                f = im.lines(h)[0]
                why.append(f"loop without a bound at {f[1]}:{f[2]} in "
                           f"`{im.elf.names[im.start(h)]}` (latch {sorted({where(im, a) for a in ls})})")
        if why:
            return why
        s.strict.forget()
        s.strict.charge_goal = after
        try:
            s.strict.longest(entry, goal)
        except t.Failed as e:
            return [short(str(e))]
        # That something cannot reach the exit rests on branches and targets, too.
        s.used_cuts |= s.strict.used_cuts
        s.used_targets |= s.strict.used_targets
        if s.strict.used - heads.keys() - set(s.regions) - s.totals.keys():
            return ["a loop that only ipath.py meets, at " + ", ".join(
                where(im, x) for x in sorted(s.strict.used - heads.keys() - set(s.regions) - s.totals.keys()))]
        if row["path"] == "irqoff":
            why = [f"the targets at {where(im, a)} are those of the measured paths only"
                   for e in self.j["indirect"] if e.get("live") or e.get("measured") for a in
                   e["_at"].keys() & s.used_targets]
            if why:
                return why
        for h, ls in heads.items():
            self.found[image].setdefault(h, set()).update(ls)
            if h in sized:
                n, names, unit = self.sized.get((image, h), (0, set(), 1))
                self.sized[image, h] = max(n, sized[h][0]), names | sized[h][1], sized[h][2]
            else:
                self.bounded.add((image, h))
        for c in s.used_cuts | set(rests):
            v = self.never[image, row["path"]]
            self.used_cuts[image, c, v.cuts[c], ",".join(sorted(v.dead[v.cuts[c]]))].add(
                row["path"])
        self.used_to[image] |= s.used_targets
        if narrow:
            stops, ways = narrow
            row = dict(row, stops=",".join(f"{a:x}" for a in sorted(stops)) or "-",
                       ways=",".join(f"{a:x}:{x:x}" for a, x in sorted(ways)) or "-")
        x = goal if isinstance(goal, str) else f"{goal:x}"
        self.paths.append(self.complete(dict(
            row, entry=f"{entry:x}", exit=f"after:{x}" if after else x), image, entry))
        return []

    def sizes(self, im, f, met, through, e):
        """The third argument of the calls of f among met.

        (the largest constant, parameters that e has for a source line, a call for which
        nothing is known or None)
        """
        most, names = 0, set()
        known = {(g, n): x for g, n, _, x in e.get("size_at", ())}
        for a in sorted((self.callers[f][0] | self.callers[f][1]) & met):
            if im.start(a) in through and self.reaching(im, a, "a2") == {None}:
                n, more, lost = self.sizes(im, im.start(a), met, through, e)
                names |= more
                if lost:
                    return 0, names, lost
            elif (n := self.constant(im, a, "a2")) is None or n < 0:
                im.load_lines([a])
                here = [known[g, k] for _, g, k in im.lines(a) if (g, k) in known]
                if not here:
                    return 0, names, a
                n = 0
                names.add(here[0])
            most = max(most, n)
        return most, names, None

    def lengths(self, im, image, e):
        """Check the longest call that `on` gives a path: every one is a constant up to it."""
        for on in e["on"]:
            f, most = on.get("length", ("", 0))
            for p in on["paths"] if f else ():
                n, _, lost = self.sizes(im, self.symbol(im, f), self.finders[image, p].met, set(), {})
                if lost:
                    self.fail(f"{p}: the length of the call of {f} at {where(im, lost)} is not known")
                elif n > most:
                    self.fail(f"{p}: a call of {f} has length {n}, not {most}")

    def turned(self, im, e, h, latches):
        """The bound on the back edges to header h, for at most `bound` rounds.

        A back edge ends one round and begins the next look at the loop. A loop that
        tests at its top runs its header once more than it has rounds, so its back
        edges are as many as its rounds. When the compiler tests at the end, the
        header runs only once it is known that there is a round. That is so if no way
        from the header gets to a latch, or out of the loop and back to the caller,
        without an instruction that cannot be done ahead (a store, an atomic, a call,
        a branch on what the round has read) and belongs to a line that runs in a
        round only. Then the header runs once a round, and one back edge fewer.
        """
        if "effects" not in e:
            return e["bound"]
        f = im.start(h)
        im.next(h)
        succ = im.shapes[f]
        im.load_lines(succ)
        done = {a for a in succ if (im.elf.insns[a].op in ipath.STORE | ipath.BRANCH | {"jal", "jalr"} or
                                    im.elf.insns[a].op.startswith("amo")) and
                any(g == e["file"] and n in e["effects"] for _, g, n in im.lines(a))}
        free = ipath.reachable([h], succ, done)
        p = Finder(im.elf, im.targets)
        flow = {a: p.flow(im.elf.insns[a]) for a in free}
        ends = {a for a, x in flow.items() if x[2] or any(im.start(n) != f for n in x[0])}
        return e["bound"] if free & (set(latches) | ends) else f"max(1, {e['bound']}) - 1"

    def judged(self, im, image, h, latches, measured=True):
        """The loop entries that fit best, by latch or else by header.

        An entry may hold for what the fixtures do and not for every window.
        """
        best = self.match(im, image, latches) or self.match(im, image, {h})
        return [e for d, e in best if d == min(b[0] for b in best) and
                (measured or not e.get("measured"))]

    # ---- loops

    def keys(self):
        for e in self.j["loop"]:
            self.src.check(e["file"], e["line"], e["text"])
            e["_lines"] = set(self.src.statement(e["file"], e["line"])) | set(e.get("at", ()))
            e["_heads"] = []
            self.evidence(e, f"loop {e['file']}:{e['line']}")
            for f, n, text, *_ in [e[x] for x in ("limit",) if x in e] + e.get("size_at", []):
                self.src.check(f, n, text)

    def around(self, im, image, heads):
        """{header: the one around it} where both belong to one loop of the source.

        That is the same entry at the same place of the same inlined call. A back edge to
        either then ends a round of that loop, so its bound holds for all of them together.
        ipath.py looks at the nesting again and charges a header alone when it differs.
        """
        bodies, out = {}, {}
        for h, latches in heads.items():
            bodies[h] = im.body(h, latches)
        for h, latches in heads.items():
            e, = self.judged(im, image, h, latches)
            outer = [x for x in heads if h in bodies[x] and x not in bodies[h]]
            if outer:
                x = min(outer, key=lambda x: len(bodies[x]))
                same = self.judged(im, image, x, heads[x])[0] is e
                if same and self.inlined(im, e, {h, *latches}) & self.inlined(im, e, {x, *heads[x]}):
                    out[h] = x
        return out

    def inlined(self, im, e, addrs):
        """The chains of calls through which the lines of e got to addrs."""
        return {tuple(im.lines(a)[d + 1:]) for a in addrs for d, (_, f, n) in
                enumerate(im.lines(a)) if f == e["file"] and n in e["_lines"]}

    def counts(self):
        """Rows for the instructions of a function that belong to the lines of an entry."""
        for e in self.j.get("count", []):
            self.evidence(e, f"count {e['in']}")
            self.src.check(e["file"], e["lines"][0], e["text"])
            im = self.images[e.get("elf", "kernel")]
            f = self.symbol(im, e["in"])
            body = im.within(f)
            im.load_lines(body)
            e["_at"] = [a for a in body if any(
                g == e["file"] and n in e["lines"] for _, g, n in im.lines(a))]
            if not e["_at"]:
                self.fail(f"count {e['in']}: no instruction")
            for a in e["_at"]:
                self.rows.append(dict(
                    elf=im.elf.name, address=f"{a:x}", bound=e["bound"], source=where(im, a),
                    evidence_file="docs/wcet/loops.md", evidence_id=e["id"], status="Asserted",
                    kind="count", symbol=im.name(a)))
                self.scoped(e, f"count {e['in']}")

    def scoped(self, e, what, bound=lambda on: on["bound"]):
        """The last row again for each entry of `on`, with the bound of some paths."""
        for on in e.get("on", []):
            self.evidence(on, f"{what} on")
            self.rows.append(dict(self.rows[-1], bound=bound(on), evidence_id=on["id"],
                                  paths=",".join(on["paths"])))

    def loops(self):
        self.rows = []
        for image, heads in self.found.items():
            im = self.images[image]
            shared = self.around(im, image, heads)
            for h in sorted(heads):
                e, = self.judged(im, image, h, heads[h])
                e["_heads"].append((image, h))
                root = h
                while root in shared:
                    root = shared[root]
                one = h in shared or h in shared.values()
                if (image, h) in self.sized:
                    n, names, unit = self.sized[image, h]
                    n = f"max({', '.join([str(n), *sorted(names)])})" if names else str(n)
                    self.rows.append(dict(
                        elf=im.elf.name, address=f"{h:x}", bound=f"{n} // {unit}",
                        source=f"{e['file']}:{e['line']}", evidence_file="docs/wcet/loops.md",
                        evidence_id="E-SIZE", status="Asserted", kind="loop", paths="irqoff",
                        symbol=im.name(h)))
                if (image, h) not in self.bounded:
                    continue
                self.rows.append(dict(
                    elf=im.elf.name, address=f"{h:x}",
                    bound=e["bound"] if one else self.turned(im, e, h, heads[h]),
                    source=f"{e['file']}:{e['line']}",
                    evidence_file="{}:{}".format(*e["limit"][:2]) if "limit" in e
                    else "docs/wcet/loops.md",
                    evidence_id=e["id"], status="Asserted",
                    kind="loop" if root == h else f"within:{root:x}", symbol=im.name(h)))
                if "on" in e:  # a bound of its own for some paths
                    if one:
                        self.fail(f"loop {e['file']}:{e['line']}: `on` with several headers")
                    self.lengths(im, image, e)
                    at = im, h, heads[h]
                    self.scoped(e, f"loop {e['file']}:{e['line']}", lambda on, e=e, at=at:
                                self.turned(at[0], {**e, "bound": on["bound"]}, *at[1:]))
        self.counts()
        for e in self.j.get("region", []):
            self.evidence(e, f"region {e['at']}")
            im = self.images[e.get("elf", "kernel")]
            a = e["_at"] = self.anchor(im, e["at"])
            self.rows.append(dict(
                elf=im.elf.name, address=f"{a:x}", bound=e["bound"], source=where(im, a),
                evidence_file="docs/wcet/loops.md", evidence_id=e["id"], status="Asserted",
                kind="region", symbol=im.name(a)))
        for e in self.j.get("total", []):
            self.evidence(e, f"total {e['at']}")
            im = self.images[e.get("elf", "kernel")]
            a = e["_at"] = self.anchor(im, e["at"])
            self.rows.append(dict(
                elf=im.elf.name, address=f"{a:x}", bound=e["bound"], source=where(im, a),
                evidence_file="docs/wcet/loops.md", evidence_id=e["id"], status="Asserted",
                kind="total", symbol=im.name(a)))
            self.scoped(e, f"total {e['at']}")
        for e in self.j["loop"]:
            if not e["_heads"]:
                self.fail(f"loop {e['file']}:{e['line']}: on no path")
        for e in self.j["indirect"]:
            if not (e["_at"].keys() & self.used_to[e.get("elf", "kernel")] or "pointer" in e or
                    e.get("table") == "all" or e.get("open")):
                self.fail(f"indirect {e['why']}: on no path")
        self.cut_rows, rows = [], collections.defaultdict(dict)
        for (image, a, to, ids), paths in self.used_cuts.items():
            rows[image, a][to, ids] = paths
        for (image, a), ways in sorted(rows.items()):
            im = self.images[image]
            if len(ways) > 1:  # met for different reasons: every path gets all the IDs
                if len({to for to, _ in ways}) > 1:
                    raise t.Failed(f"{im.elf.where(a)}: excluded both ways")
            to = next(iter(ways))[0]
            ids = sorted({i for _, x in ways for i in x.split(",")})
            self.cut_rows.append(dict(
                elf=im.elf.name, address=f"{a:x}", excluded=f"{to:x}", source=where(im, a),
                evidence_id=",".join(ids), status="Asserted",
                paths=",".join(sorted(set().union(*ways.values()))), symbol=im.name(a)))
        met = {i for r in self.cut_rows for i in r["evidence_id"].split(",")}
        for e in self.j["never"]:
            if e["id"] not in met:
                self.fail(f"never {e['id']}: excludes no branch on a path")

    def match(self, im, image, addrs):
        """[(inline depth, entry)] of the loop entries that name a line of addrs"""
        out = []
        for e in self.j["loop"]:
            if e.get("elf", "kernel") != image:
                continue
            depth = [d for a in addrs for d, (_, f, n) in enumerate(im.lines(a))
                     if f == e["file"] and n in e["_lines"]]
            if depth:
                out.append((min(depth), e))
        return out

    # ---- parameters, inventory, blocked stages

    def params(self):
        out, self.values = [], {}
        with open(os.path.join(os.path.dirname(self.k.path), "config"), encoding="utf-8") as f:
            config = f.read()
        for p in self.j["param"]:
            name, load = p["name"], p.get("load", "*")
            if p.get("unset"):
                out.append((load, name, None, p["why"], "-"))
                continue
            if "config" in p:
                m = re.search(rf"^{p['config']}=(\d+)$", config, re.M)
                v, src = m and int(m.group(1)), f"{p['config']} of the build's config"
            elif "define" in p:
                f, sym = p["define"]
                v, n = self.define(f, sym)
                src = f"{f}:{n} {sym}"
            elif "data" in p:  # a word of initialized data, as the build has it
                sym, off = p["data"]
                v, = struct.unpack("<I", read_memory(self.k.path, self.data[sym] + off, 4))
                src = f"kernel.elf: {sym}+{off}"
            elif "pools" in p:  # the largest object of all pools, as the build has them
                tail, size, align, n = p["pools"]
                at = [x for s, x in self.data.items() if s.endswith(tail)]
                if len(at) != n:
                    raise t.Failed(f"{name}: {len(at)} pools, not {n}")
                v = max(struct.unpack("<I", read_memory(self.k.path, x + size, 4))[0] +
                        read_memory(self.k.path, x + align, 1)[0] for x in at)
                src = f"kernel.elf: *{tail}+{size}"
            elif "count" in p:
                f, first, last, pat = p["count"]
                v = sum(bool(re.search(pat, x)) for x in self.src.lines(f)[first - 1:last])
                src = f"{f}:{first}-{last}"
            else:
                v, src = p["value"], p["why"]
                if "at" in p:
                    f, n, text = p["at"]
                    self.src.check(f, n, text)
                    src = f"{f}:{n}: {src}"
                elif not p.get("confirmed"):
                    self.fail(f"param {name}: neither a source line nor confirmed")
                if p.get("confirmed"):
                    src = f"confirmed, docs/wcet/params-proposed.md; {src}"
            if v is None:
                self.fail(f"param {name}: {src} has no value")
                continue
            if "why" in p and not src.endswith(p["why"]):
                src += f": {p['why']}"
            self.values[name] = v
            if "id" in p:
                self.evidence(p, f"param {name}")
            out.append((load, name, v, src, p.get("id", "-")))
        names = {p["name"] for p in self.j["param"]}
        for e in self.j["loop"] + self.j.get("region", []) + self.j.get("total", []):
            for w in set(re.findall(r"[A-Za-z_]\w*", str(e.get("bound", 0)))) - {"min", "max"} - names:
                self.fail(f"{e.get('file', '')}:{e.get('line', e.get('at'))}: no parameter {w}")
        if not self.bad:  # ipath.py has to accept the expressions
            for e in self.j["loop"] + self.j.get("region", []) + self.j.get("total", []):
                ipath.evaluate(str(e.get("bound", 0)), {**dict.fromkeys(names, 1), **self.values},
                               e.get("file", e.get("at")))
        return out

    def define(self, f, sym):
        for n, s in enumerate(self.src.lines(f), 1):
            m = re.match(rf"\s*#define\s+{sym}\s+(.+?)\s*(?:/\*.*)?$", s)
            if m:
                return ipath.evaluate(m.group(1), {}, f"{f}:{n}"), n
        return None, 0

    def inventory(self):
        """Which irqoff loops of the preemption inventory have code in this kernel."""
        with open(os.path.join(ROOT, "scripts/preempt-inventory.txt"), encoding="utf-8") as f:
            want = collections.Counter(tuple(x.rstrip("\n").split("\t")[1:4])
                                       for x in f if x.startswith("irqoff\t"))
        have = collections.Counter()
        where = collections.defaultdict(list)
        self.k.load_lines(self.k.elf.insns)
        for a, fr in self.k.frames.items():
            for _, f, n in fr:
                where[f, n].append(a)
        covered = {(e["file"], e["line"]) for e in self.j["loop"] if e["_heads"]}
        self.inv = []
        for e in self.j["inventory"]:
            what = f"inventory {e['file']}:{e['line']}"
            self.src.check(e["file"], e["line"], e["text"])
            keys = [k for k in want if k[0] == e["file"] and k[1] == e["function"] and
                    squash(k[2]).startswith(squash(e["text"]))]
            if len(keys) != 1:
                self.fail(f"{what}: {len(keys)} inventory records")
                continue
            have[keys[0]] += 1
            code = [a for a in where[e["file"], e["at"]] if self.on_cycle(a)]
            if bool(code) == ("absent" in e):
                self.fail(f"{what}: line {e['at']} {'has' if code else 'has no'} code in a loop")
            if "absent" in e:
                f, n, text = e["absent"]
                self.src.check(f, n, text)
            where_ = sorted({self.k.elf.names[self.k.start(a)] for a in code})
            self.inv.append((e, where_, (e["file"], e["line"]) in covered))
        if have != want:
            self.fail(f"inventory: not the same records: {dict(want - have)} {dict(have - want)}")

    def on_cycle(self, a):
        return any(a in self.k.reach(n) for n in self.k.next(a))


def squash(s):
    return re.sub(r"\s+", "", s)


def short(s):
    """ipath's message without addresses, a recursion cut to its cycle."""
    s = re.sub(r"[\w.-]+:[0-9a-f]+ \(([^)]*)\)", r"\1", s)
    if s.startswith("recursion: "):
        c = [x.removesuffix("+0x0") for x in s[11:].split(" -> ")]
        c = c[c.index(c[-1]):]
        return "recursion " + " > ".join(c if len(c) < 6 else c[:3] + ["..."] + c[-2:])
    return s


def read_memory(path, addr, size):
    with open(path, "rb") as f:
        b = f.read()
    off, = struct.unpack_from("<Q", b, 0x20)
    ent, num = struct.unpack_from("<HH", b, 0x36)
    for k in range(num):
        kind, _, o, va, _, fs = struct.unpack_from("<IIQQQQ", b, off + k * ent)
        if kind == 1 and va <= addr and addr + size <= va + fs:
            return b[o + addr - va:o + addr - va + size]
    raise t.Failed(f"{path}: {addr:x} is in no segment")


def commit_of(image):
    """What scripts/gen-version.sh puts into a kernel, from the image's build.txt.

    Empty when that is not a clean commit: the kernel then has to be the same file."""
    try:
        with open(os.path.join(image, "build.txt"), encoding="utf-8") as f:
            m = re.search(r"^rtmux=([0-9a-f]{12})[0-9a-f]{28}$", f.read(), re.M)
    except FileNotFoundError:
        m = None
    return m.group(1) if m else ""


def compare(old, new):
    """How paths.tsv relates to the one this build gives: "equal", "loaded" when only
    the SHA-256 of files differs whose loaded parts are the same, or ""."""
    if old == new:
        return "equal"
    i = PATHS.index("sha256")
    a, b = ([x.split("\t") for x in text.split("\n")] for text in (old, new))
    return "loaded" if [x[:i] + x[i + 1:] for x in a] == [x[:i] + x[i + 1:] for x in b] else ""


def tsv(head, columns, rows):
    f = io.StringIO()
    for x in head:
        print("#", x, file=f)
    print(*columns, sep="\t", file=f)
    for r in rows:
        print(*(r[c] for c in columns), sep="\t", file=f)
    return f.getvalue()


def table(head, rows):
    esc = [[str(x).replace("|", "\\|") for x in r] for r in rows]
    return "\n".join(["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)] +
                     ["| " + " | ".join(r) + " |" for r in esc]) + "\n"


def cause(s):
    """A cause as (what, where): without the latch, and the lines apart."""
    s = re.sub(r" \(latch .*", "", s)
    m = re.fullmatch(r"(.*) at (\S+:\d+)(?: in (`.*`))?", s)
    if not m:
        return s, ""
    return f"{m[1]} in {m[3]}" if m[3] else m[1], m[2]


def causes(all_of_them):
    """Causes of one kind together, with their lines."""
    by = collections.defaultdict(set)
    for what, at in map(cause, all_of_them):
        by[what].add(at)
    return [what + (f" ({places(at)})" if at - {""} else "") for what, at in by.items()]


def places(at):
    """file:1, 2; other:3"""
    by = collections.defaultdict(set)
    for x in at - {""}:
        f, _, n = x.rpartition(":")
        by[f].add(int(n))
    return "; ".join(f"`{f}:{', '.join(map(str, sorted(ns)))}`" for f, ns in sorted(by.items()))


def document(g, params, ind, devices):
    j, out = g.j, []
    w = out.append
    w("<!-- Generated by scripts/wcet/gen-tables.py from scripts/wcet/paths.toml. "
      "Do not edit. -->\n")
    w("# Loop bounds and assumptions of the R0+i path tables\n")
    w(j["build"]["intro"].strip() + "\n")
    w("## Loops\n")
    w("`n` is the number of loop headers in the binary that the source line stands for. "
      "A bound counts how often the back edges are taken.\n")
    w(table(("Loop", "n", "Bound", "What limits it", "ID"),
            [(f"`{e['file']}:{e['line']}`", len(e["_heads"]), f"`{e['bound']}`",
              e["why"], e["id"]) for e in j["loop"] if "bound" in e] +
            [(f"`{e['file']}:{e['line']}` on irqoff", len(e["_heads"]), ", ".join(sorted(
                {f"`{r['bound']}`" for r in g.rows if r.get("paths") == "irqoff" and
                 r["source"] == f"{e['file']}:{e['line']}"})) or "not used",
              f"`{e['size'][0]}`: the largest length of a call, {e['size'][1]} bytes a turn",
              "E-SIZE") for e in j["loop"] if "size" in e] +
            [(f"`{e['file']}:{e['line']}` on {', '.join(x['paths'])}", len(e["_heads"]),
              f"`{x['bound']}`", x["why"], x["id"]) for e in j["loop"] for x in e.get("on", [])]))
    w("## Regions\n")
    w("A cycle with several entries has no single header. `ipath.py` charges the whole cycle "
      "as one piece; its docstring says why that covers every path.\n")
    w(table(("Region", "Bound", "What limits it", "ID"),
            [(f"`{g.images[e.get('elf', 'kernel')].name(e['_at'])}`", f"`{e['bound']}`",
              e["why"], e["id"]) for e in j.get("region", [])]))
    w("## Totals\n")
    w("How often a branch runs in one call of its function, over all loops around it. The cap "
      "is read from the code by `ipath.py` (`Paths.cap`), which refuses a branch that does not "
      "leave every loop.\n")
    w(table(("Branch", "Bound", "What limits it", "ID"),
            [(f"`{g.images[e.get('elf', 'kernel')].name(e['_at'])}`", f"`{e['bound']}`",
              e["why"], e["id"]) for e in j.get("total", [])] +
            [(f"`{g.images[e.get('elf', 'kernel')].name(e['_at'])}` on {', '.join(x['paths'])}",
              f"`{x['bound']}`", x["why"], x["id"])
             for e in j.get("total", []) for x in e.get("on", [])]))
    w("## Counts\n")
    w("How often each instruction of these lines runs in one call of the function, over all "
      "loops around it. `ipath.py` does not read this from the code.\n")
    w(table(("Function", "Lines", "n", "Bound", "What limits it", "ID"),
            [(f"`{e['in']}`", f"`{e['file']}:{','.join(map(str, e['lines']))}`", len(e["_at"]),
              f"`{e['bound']}`", e["why"], e["id"]) for e in j.get("count", [])] +
            [(f"`{e['in']}` on {', '.join(x['paths'])}",
              f"`{e['file']}:{','.join(map(str, e['lines']))}`", len(e["_at"]), f"`{x['bound']}`",
              x["why"], x["id"]) for e in j.get("count", []) for x in e.get("on", [])]))
    w("## Indirect jumps\n")
    why = collections.defaultdict(list)
    for e in j["indirect"]:
        to = f"the arms of {', '.join(e['cases'][1:])}" if "cases" in e else \
            "the jump table" if e.get("table") else \
            f"the value of each field in `{e['init']}`" if "init" in e else \
            ", ".join(f"`{x}`" for x in e["targets"])
        sites = list(dict.fromkeys(f"`{at}`" for a, (_, at) in sorted(e["_at"].items())
                                   if a in g.used_to[e.get("elf", "kernel")]))
        why[e["id"]].append((", ".join(sites) or "only in open windows", to, e["why"], e["id"]))
    w(table(("Sites", "Targets", "Why this set", "ID"), [x for v in why.values() for x in v]))
    w("## Device accesses\n")
    w("What `sites.tsv` gives a class of its own, and why the cost of an ordinary access does not "
      "do: " + j["build"]["device"].strip() + "\n")
    n = collections.Counter((x["source"], x["class"]) for x in devices)
    w(table(("Access", "Class", "Instructions"), [(f"`{x}`", f"`{c}`", k)
                                                  for (x, c), k in sorted(n.items())]))
    w("## Excluded branches\n")
    w("What is said never to run, and how many branches of `excluded.tsv` follow from it. "
      "A bound that leaves such a branch out carries the ID. `all` paths include `irqoff`.\n")
    cut = collections.Counter(i for x in g.cut_rows for i in x["evidence_id"].split(","))
    runs = collections.defaultdict(list)
    for e in j["never"]:
        what = [f"`{x}`" for x in [*e.get("functions", ()), *e.get("calls", ())] +
                [f"{f}:{n}" for _, f, n, _ in e.get("sites", ())]]
        what[-1] += " except from " + ", ".join(f"`{x}`" for x in e["except"]) \
            if "except" in e else ""
        runs[e["id"]].append(f"{', '.join(what)} ({', '.join(e['paths']) if 'paths' in e else 'all'})")
    w(table(("ID", "Branches", "Never runs (on these paths)"),
            [(i, cut[i], "; ".join(x)) for i, x in runs.items()]))
    w("## Assumptions\n")
    w("`E-` is enforced by the code but not proven, `A-` is enforced by nothing here. `Rows` "
      "counts the rows of the loop, excluded-branch, indirect and parameter tables that carry "
      "the ID; `-` is an assumption of the method, which every bound depends on.\n")
    used = collections.Counter(i for x in g.rows + g.cut_rows + ind +
                               [{"evidence_id": x[-1]} for x in params]
                               for i in x["evidence_id"].split(","))
    w(table(("ID", "Rows", "Statement", "Basis"),
            [(x["id"], used[x["id"]] or "-", x["statement"], x["basis"])
             for x in j["assumption"]]))
    w("## Parameters without a value\n")
    w("What needs one of them has no bound (`-none`). All others are in `params.tsv`, and "
      "`params-proposed.md` says where they come from.\n")
    w(table(("Name", "Load", "Why"), [(f"`{n}`", x, s) for x, n, v, s, _ in params if v is None]))
    w("## Coverage of the stages\n")
    rows = collections.Counter((x["path"], x["endpoint"], x["segment"]) for x in g.paths
                               if x["path"] != "irqoff" and not x["entry"].startswith("open:"))
    opened = [x for x in g.paths if x["path"] != "irqoff" and x["entry"].startswith("open:")]
    ends = list(dict.fromkeys((x["path"], x["endpoint"]) for x in g.paths
                              if x["path"] != "irqoff"))
    w(table(("Path", "Endpoint", "Rows", "Segments without a row"),
            [(p, e, sum(n for k, n in rows.items() if k[:2] == (p, e)),
              "; ".join(dict.fromkeys(f"`{x['segment']}`: {x['entry'][5:]}" for x in opened
                                      if (x["path"], x["endpoint"]) == (p, e))) or "none")
             for p, e in ends]))
    w("## Coverage of the interrupts-off windows\n")
    w("A window is covered when every way from its start to where interrupts are on again has "
      "a row. A class has a bound only when all its windows are covered **and** no window of "
      "the kernel is without a row; until then `ipath.py` prints `irqoff-part` for what is "
      "there, which bounds the listed holds and not the class.\n")
    every = [x for v in g.cover.values() for x in v]
    w(table(("Lock class", "Windows", "Covered", "Of these with excluded branches", "Open"),
            [(c, len(v), sum(not x[2] for x in v), sum(bool(x[3]) for x in v),
              sum(bool(x[2]) for x in v)) for c, v in [*sorted(g.cover.items()), ("**all**", every)]]))
    excuse = collections.Counter(i for x in every for i in x[3])
    w("**Covered is not the same as full coverage.** A covered window with excluded branches is "
      "covered only while their assumptions hold, and most of these describe the measured "
      "workload, not the kernel: " + ", ".join(f"`{i}` {n}" for i, n in excuse.most_common()) +
      " windows.\n")
    w(f"{len(g.inside)} more instructions turn interrupts off where they are off already, on "
      "every way through the code. No window begins there, and the window around them covers "
      "them; `paths.tsv` has them as `inside:`. No excluded branch is used to tell this.\n")
    w("### Why windows are open\n")
    w("A window can have several causes, so the counts do not add up.\n")
    found = collections.defaultdict(lambda: (set(), set(), set()))
    for c, v in g.cover.items():
        for _, n, why, _ in v:
            for what, at in map(cause, why):
                for x, y in zip(found[what], ((n, c), at, c), strict=True):
                    x.add(y)
    w(table(("Cause", "Windows", "Classes", "Where"),
            [(what, len(n), ", ".join(sorted(c)), places(at))
             for what, (n, at, c) in sorted(found.items(),
                                            key=lambda x: (-len(x[1][0]), x[0]))]))
    w("### What the trap bound of M2 still needs\n")
    w(j["build"]["trap"].strip() + "\n")
    w(table(("Raw window", "Starts at", "Still missing"),
            [(f"`{n}`", f"`{at}`", "; ".join(causes(x)))
             for at, n, x, _ in g.cover["RAW"] if x]))
    w("## Difference from the specification\n")
    w(j["build"]["difference"].strip() + "\n")
    w("## The irqoff loops of the preemption inventory\n")
    here = [x for x in g.inv if "absent" not in x[0]]
    w(f"{len(g.inv)} records; {len(here)} have code in this build, {len(g.inv) - len(here)} are "
      f"compiled out, and {sum(c for _, _, c in g.inv)} are on a path of `paths.tsv`.\n")
    w(table(("Loop", "In the binary", "On a path"),
            [(f"`{e['file']}:{e['line']}` {e['function']}",
              "no: `{}:{}` `{}`".format(*e["absent"]) if "absent" in e else
              ", ".join(f"`{x}`" for x in at), "yes" if c else "no") for e, at, c in g.inv]))
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    ap.add_argument("--build", required=True)
    ap.add_argument("--out", default=os.path.join(ROOT, "docs/wcet"))
    ap.add_argument("--judgements", default=os.path.join(HERE, "paths.toml"))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--exact", action="store_true")
    a = ap.parse_args()
    if a.exact and not a.check:
        ap.error("--exact goes with --check")
    try:
        with open(a.judgements, "rb") as f:
            j = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise t.Invalid(f"{a.judgements}: {e}") from e
    g = Tables(a, j)
    g.indirects()
    g.exclude()
    g.keys()
    g.stages()
    g.windows()
    g.loops()
    params = g.params()
    g.inventory()
    sites = g.sites()
    if g.bad:
        raise t.Failed("\n  ".join([f"{len(g.bad)} problems"] + g.bad))
    made = "generated by scripts/wcet/gen-tables.py from scripts/wcet/paths.toml; do not edit"
    ind = [dict(elf=g.images[e.get("elf", "kernel")].elf.name, address=f"{a:x}",
                targets=",".join(f"{x:x}" for x in to), source=at, evidence_id=e["id"])
           for e in j["indirect"] for a, (to, at) in sorted(e["_at"].items())
           if a in g.used_to[e.get("elf", "kernel")]]
    files = {
        "paths.tsv": tsv([made, "endpoint source: a part of a stage, checked, no bound"],
                         PATHS, g.paths),
        "loops.tsv": tsv([made, "what each ID says: loops.md"], LOOPS,
                         [{"paths": "-", **x} for x in g.rows]),
        "excluded.tsv": tsv([made, "what each ID says: loops.md"], EXCLUDED, g.cut_rows),
        "indirect.tsv": tsv([made], INDIRECT, ind),
        "sites.tsv": tsv([made, "mmio:<x> is a cost class, mmio where that one has no cost"],
                         SITES, sites),
        "params.tsv": tsv([made, "no value, so what needs it has no bound:"] +
                          [f"  {n} ({x}): {s}" for x, n, v, s, _ in params if v is None], PARAMS,
                          [dict(load=x, name=n, value=v, source=s, evidence_id=i)
                           for x, n, v, s, i in params if v is not None]),
        "loops.md": document(g, params, ind, sites),
    }
    stale, same = [], "equal"
    for name, text in files.items():
        p = os.path.join(a.out, name)
        if a.check:
            try:
                with open(p, encoding="utf-8") as f:
                    old = f.read()
            except FileNotFoundError:
                old = ""
            if old == text:
                continue
            if name == "paths.tsv" and not a.exact and compare(old, text):
                same = compare(old, text)
            else:
                stale.append(name)
        else:
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
    if stale:
        raise t.Failed(f"not what this build gives: {', '.join(stale)}")
    print(f"gen-tables: {len(g.paths)} path rows, {len(g.rows)} loops, {len(ind)} indirect, "
          f"{same if a.check else 'written'}")
    if same == "loaded":
        print("gen-tables: paths.tsv is of another build of the same code. ipath.py will refuse "
              "these files: generate the tables from the image that is measured")
    return 0


if __name__ == "__main__":
    t.run(main)
