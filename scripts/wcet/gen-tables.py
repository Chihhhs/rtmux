#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Generate the static input tables of ipath.py from one build (task M).

usage: gen-tables.py --build <build dir> [--out docs/wcet] [--judgements paths.toml]
                     [--check]

Writes paths.tsv, loops.tsv, indirect.tsv, params.tsv and loops.md. Addresses,
hold exits, SHA-256 values and coverage counts come from the ELF files of <build
dir> (build/milkv-duo); what a person has to judge is in paths.toml, keyed by
function, source line and the text of that line. --check writes nothing and
fails when a table differs from what would be written.

The path search is that of ipath.py, unchanged, with unit costs: what it needs a
bound or a target set for is what the tables have to give. No cycle number that
this script computes is a bound, and none is printed.

How a judgement finds its address:
  hold      the instruction that turns interrupts off and belongs to the lock
            call at file:line in function; its exits are the first instructions
            on every way from there that turn interrupts on again
  loop      a loop whose header or latch belongs to the loop statement at
            file:line, or to a line listed in `at` when the statement has no code
  indirect  the indirect jump that belongs to file:line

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
         "elf", "sha256", "load", "irq", "symbol", "source")
LOOPS = ("elf", "address", "bound", "source", "evidence_file", "evidence_id", "status",
         "symbol")
INDIRECT = ("elf", "address", "targets", "source", "evidence_id")
PARAMS = ("load", "name", "value", "source")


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

    def __init__(self, path):
        self.path = path
        self.elf = ipath.Elf(path)
        self.starts = sorted(self.elf.names)
        self.frames = {}
        self.stuck = set()
        self.stuck = self.never_return()

    def start(self, a):
        return self.starts[bisect.bisect_right(self.starts, a) - 1]

    def name(self, a):
        s = self.start(a)
        return f"{self.elf.names[s]}+{a - s:#x}"

    def load_lines(self, addrs):
        """Inline frames of every address, innermost first: [(function, file, line)]."""
        addrs = sorted(set(addrs) - set(self.frames))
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
        self.load_lines([a])
        return self.frames[a]

    def step(self, a):
        """(successors inside the function, can the function be left here?)

        What follows a call that never returns is not a successor: GCC puts the next
        function there.
        """
        i = self.elf.insns.get(a)
        if not i:
            return [], False
        try:
            ns, calls, leaves = FLOW.flow_of(self.elf, i)
        except t.Failed:
            leaves = i.op == "jr" or i.args[0] == "zero"
            return ([] if leaves else [a + i.size]), leaves
        if calls and all(c in self.stuck for c in calls):
            return [], False
        here = [n for n in ns if self.start(n) == self.start(a)]
        tails = [n for n in ns if n not in here]
        return here, leaves or any(self.start(n) not in self.stuck for n in tails)

    def next(self, a):
        return self.step(a)[0]

    def reach(self, a):
        seen, queue = set(), [a]
        while queue:
            x = queue.pop()
            if x not in seen:
                seen.add(x)
                queue += self.next(x)
        return seen

    def never_return(self):
        """The functions that never return: the largest set that is consistent."""
        self.stuck = set(self.starts)
        while True:
            out = {f for f in self.stuck if any(self.step(x)[1] for x in self.reach(f))}
            if not out:
                return self.stuck
            self.stuck -= out


class FLOW:
    @staticmethod
    def flow_of(elf, i):
        return ipath.Paths(elf, Unit(), {}, {}, {}, {}).flow(i)


class Finder(ipath.Paths):
    """ipath's search; a loop or indirect jump without an entry is noted, not fatal."""

    def __init__(self, elf, targets, bounds=None):
        super().__init__(elf, Unit(), dict(bounds or {}), targets, {}, {})
        self.latches, self.missing = collections.defaultdict(set), set()

    def flow(self, i):
        try:
            return super().flow(i)
        except t.Failed:
            self.missing.add(i.addr)
            jump = i.op == "jr" or i.args[0] == "zero"
            return ([] if jump else [i.addr + i.size]), [], jump

    def charge_loops(self, order, succ, back, cost):
        for a, h in back:
            self.latches[h].add(a)
            self.bounds.setdefault(h, (1, "-"))
        super().charge_loops(order, succ, back, cost)


class Tables:
    def __init__(self, a, j):
        self.j, self.src, self.bad = j, Source(), []
        self.out = os.path.abspath(a.out)
        self.images = {}
        for name, rel in j["elf"].items():
            p = os.path.join(a.build, rel)
            if not os.path.exists(p):
                raise t.Invalid(f"{p}: not built")
            self.images[name] = Image(p)
        self.k = self.images["kernel"]
        self.assumed = {x["id"]: x for x in j["assumption"]}
        self.ids = collections.Counter()
        self.targets, self.ind_rows = {n: {} for n in self.images}, {}
        self.paths, self.found = [], {n: {} for n in self.images}

    def fail(self, s):
        self.bad.append(s)

    def evidence(self, e, what):
        if e["id"] not in self.assumed:
            self.fail(f"{what}: no assumption {e['id']}")
        self.ids[e["id"]] += 1
        if e.get("status", "Asserted") != "Asserted":
            self.fail(f"{what}: only Asserted is supported, no proof is run here")

    # ---- indirect jumps

    def indirects(self):
        for e in self.j.get("indirect", []):
            im = self.images[e.get("elf", "kernel")]
            what = f"indirect {e['file']}:{e['line']}"
            self.src.check(e["file"], e["line"], e["text"])
            lo, hi = self.extent(im, e["function"])
            im.load_lines(a for a in im.elf.insns if lo <= a < hi)
            at = []
            for a in sorted(x for x in im.elf.insns if lo <= x < hi):
                i = im.elf.insns[a]
                if i.op not in ("jalr", "jr") or \
                        not any(f == e["file"] and n == e["line"] for _, f, n in im.lines(a)):
                    continue
                try:
                    FLOW.flow_of(im.elf, i)
                except t.Failed:
                    at.append(a)
            if len(at) != 1:
                self.fail(f"{what}: {len(at)} indirect jumps in {e['function']}")
                continue
            to = self.jump_table(im, at[0]) if e.get("table") else \
                [self.symbol(im, s) for s in e["targets"]]
            self.targets[e.get("elf", "kernel")][at[0]] = to
            self.evidence(e, what)
            e["_at"], e["_to"] = at[0], to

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

    def jump_table(self, im, at):
        """Targets of  bltu max,i,default; slli; add; lw; add base; jr  (GCC, medany)."""
        ins, back = im.elf.insns, [at]
        while len(back) < 7:
            back.append(im.elf.order[back[-1]])
        add2, lw, add1, sh, bound = (ins[x] for x in back[1:6])
        ok = (add2.op, lw.op, add1.op, sh.op, bound.op) == ("add", "lw", "add", "slli", "bltu")
        if not ok or sh.args[2] != "0x2" or add1.args[1] != add2.args[1]:
            raise t.Failed(f"{im.elf.where(at)}: no jump table that is understood")
        base, limit = add1.args[1], bound.args[0]
        lo = im.start(at)
        value = {}
        for a in sorted(x for x in ins if lo <= x < at):
            i = ins[a]
            if i.op == "auipc" and i.args[0] == base:
                hi = int(i.args[1], 0)
                value[base] = a + ((hi - ((hi >> 19) << 20)) << 12)
            elif i.op == "addi" and i.args[0] == base and i.args[1] == base:
                value[base] += int(i.args[2], 0)
            elif i.op == "addi" and i.args[0] == limit and i.args[1] == "zero":
                value[limit] = int(i.args[2], 0)
            elif i.args and i.args[0] in (base, limit) and i.op not in ipath.BRANCH | ipath.STORE:
                value.pop(i.args[0], None)
        if base not in value or limit not in value:
            raise t.Failed(f"{im.elf.where(at)}: jump table base or size not found")
        table = value[base] & (2 ** 64 - 1)
        raw = read_memory(im.path, table, 4 * (value[limit] + 1))
        offs = struct.unpack(f"<{value[limit] + 1}i", raw)
        to = sorted({(table + o) & (2 ** 64 - 1) for o in offs})
        if any(im.start(x) != lo or x not in ins for x in to):
            raise t.Failed(f"{im.elf.where(at)}: a jump table entry leaves the function")
        return to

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

    def exits(self, a):
        seen, queue, out = set(), list(self.k.next(a)), set()
        while queue:
            x = queue.pop()
            if x in seen:
                continue
            seen.add(x)
            i = self.k.elf.insns.get(x)
            if i and i.op in ("csrrsi", "csrrs") and i.args[1] == SIE and i.args[2] != "zero":
                out.add(x + i.size)
            else:
                queue += self.k.next(x)
        return sorted(out)

    def holds(self):
        sites = self.off_sites()
        self.sites = sites
        for h in self.j["hold"]:
            what = f"hold {h['function']} {h['file']}:{h['line']}"
            self.src.check(h["file"], h["line"], h["text"])
            at = [s for s in sites if s[1:4] == (h["function"], h["file"], h["line"])]
            if len(at) != 1:
                self.fail(f"{what}: {len(at)} sites")
                continue
            a, c = at[0][0], at[0][5]
            if c != h["class"]:
                self.fail(f"{what}: its lock has class {c}")
            for x in self.exits(a):
                self.add(dict(path="irqoff", segment="hold", endpoint="irqoff",
                              lock_class=c, irq="off", load=self.j["build"]["loads"],
                              source=f"{h['file']}:{h['line']}"), "kernel", a, x)

    # ---- other segments

    def anchor(self, im, s, base=None):
        """symbol | symbol>op#n: the n-th op of the function | ...+ : the one after it"""
        m = re.fullmatch(r"([^>]+)(?:>([\w.]+)#(\d+)(\+?))?", s)
        a, hi = self.extent(im, m.group(1))
        if not m.group(2):
            return a
        got = [x for x in sorted(im.elf.insns)
               if a <= x < hi and im.elf.insns[x].op == m.group(2)]
        if len(got) < int(m.group(3)):
            raise t.Failed(f"{s}: only {len(got)} such instructions")
        x = got[int(m.group(3)) - 1]
        return x + im.elf.insns[x].size if m.group(4) else x

    def parts(self):
        for p in self.j.get("part", []):
            im = self.images[p["elf"]]
            self.src.check(p["file"], p["line"], p["text"])
            a = self.anchor(im, p["entry"])
            x = p["exit"] if p["exit"] in ("ret", "sret") else self.anchor(im, p["exit"])
            self.add(dict(path=p["path"], segment=p["segment"], endpoint="source",
                          lock_class="-", irq=p["irq"], load=p["load"],
                          source=f"{p['file']}:{p['line']}"), p["elf"], a, x)

    def add(self, row, image, entry, goal):
        im = self.images[image]
        s = Finder(im.elf, self.targets[image])
        what = f"{row['path']} {row['segment']} {im.name(entry)}"
        try:
            got = s.longest(entry, goal)
        except t.Failed as e:
            self.fail(f"{what}: ipath cannot resolve it: {short(str(e))}")
            return
        if got is None:
            self.fail(f"{what}: the exit is not reached")
            return
        for x in s.missing:
            f = im.lines(x)[0]
            self.fail(f"{what}: indirect jump without an entry: {im.name(x)} {f[1]}:{f[2]}")
        for h in s.used:
            self.found[image].setdefault(h, set()).update(s.latches[h])
        row = dict(config=self.j["build"]["config"], build=self.j["build"]["build"], **row)
        row.update(entry=f"{entry:x}", exit=goal if isinstance(goal, str) else f"{goal:x}",
                   elf=os.path.relpath(im.path, self.out), sha256=im.elf.sha,
                   symbol=im.name(entry), _run=(image, entry, goal, s.used))
        self.paths.append(row)

    # ---- loops

    def loops(self):
        for e in self.j["loop"]:
            self.src.check(e["file"], e["line"], e["text"])
            e["_lines"] = set(self.src.statement(e["file"], e["line"])) | set(e.get("at", ()))
            e["_heads"] = []
            self.evidence(e, f"loop {e['file']}:{e['line']}")
            if "limit" in e:
                f, n, text = e["limit"]
                self.src.check(f, n, text)
        self.rows = []
        for image, heads in self.found.items():
            im = self.images[image]
            im.load_lines([a for h, ls in heads.items() for a in ls | {h}])
            for h in sorted(heads):
                best = self.match(im, image, heads[h]) or self.match(im, image, {h})
                top = [e for d, e in best if d == min(b[0] for b in best)]
                if len(top) != 1:
                    f = im.lines(h)[0]
                    self.fail(f"loop {im.name(h)} {f[1]}:{f[2]} (latch "
                              f"{sorted({im.lines(a)[0][1:] for a in heads[h]})}): "
                              f"{len(top)} entries {[(e['file'], e['line']) for e in top]}")
                    continue
                e = top[0]
                e["_heads"].append((image, h))
                self.rows.append(dict(
                    elf=im.elf.name, address=f"{h:x}", bound=e["bound"],
                    source=f"{e['file']}:{e['line']}",
                    evidence_file="{}:{}".format(*e["limit"][:2]) if "limit" in e
                    else "docs/wcet/loops.md",
                    evidence_id=e["id"], status=e.get("status", "Asserted"),
                    symbol=im.name(h)))
        for e in self.j["loop"]:
            n = len(e["_heads"])
            if n != e.get("headers", 1) and not (e.get("inlined") and n):
                self.fail(f"loop {e['file']}:{e['line']}: {n} headers on the paths, "
                          f"the key says {e.get('headers', 1)}: "
                          f"{[self.images[i].name(h) for i, h in e['_heads']]}")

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

    def uncounted(self):
        """An entry marked uncounted must not change the cost of any path."""
        heads = {(i, h) for e in self.j["loop"] if e.get("uncounted") for i, h in e["_heads"]}
        for r in self.paths:
            image, entry, goal, used = r["_run"]
            if not any((image, h) in heads for h in used):
                continue
            got = []
            for n in (0, 1000):
                b = {h: (n if (image, h) in heads else 1, "-") for h in used}
                got.append(Finder(self.images[image].elf, self.targets[image], b)
                           .longest(entry, goal).cycles)
            if got[0] != got[1]:
                self.fail(f"{r['symbol']}: a loop marked uncounted is on a counted path")

    # ---- parameters, inventory, blocked stages

    def params(self):
        out, self.values = [], {}
        with open(os.path.join(os.path.dirname(self.k.path), "config"), encoding="utf-8") as f:
            config = f.read()
        for p in self.j["param"]:
            name, load = p["name"], p.get("load", "*")
            if p.get("unset"):
                out.append((load, name, None, p["why"]))
                continue
            if "config" in p:
                m = re.search(rf"^{p['config']}=(\d+)$", config, re.M)
                v, src = m and int(m.group(1)), f"{p['config']} of the build's config"
            elif "define" in p:
                f, sym = p["define"]
                v, n = self.define(f, sym)
                src = f"{f}:{n} {sym}"
            elif "count" in p:
                f, first, last, pat = p["count"]
                v = sum(bool(re.search(pat, x)) for x in self.src.lines(f)[first - 1:last])
                src = f"{f}:{first}-{last}"
            else:
                v, src = p["value"], p["why"]
                f, n, text = p["at"]
                self.src.check(f, n, text)
                src = f"{f}:{n}: {src}"
            if v is None:
                self.fail(f"param {name}: {src} has no value")
                continue
            if "why" in p and not src.endswith(p["why"]):
                src += f": {p['why']}"
            self.values[name] = v
            out.append((load, name, v, src))
        names = {p["name"] for p in self.j["param"]}
        for e in self.j["loop"]:
            for w in set(re.findall(r"[A-Za-z_]\w*", str(e["bound"]))) - {"min", "max"} - names:
                self.fail(f"loop {e['file']}:{e['line']}: no parameter {w}")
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

    def blocked(self):
        out = []
        for b in self.j["blocked"]:
            im = self.images[b.get("elf", "kernel")]
            a = self.symbol(im, b["symbol"])
            try:
                Finder(im.elf, self.targets[b.get("elf", "kernel")]).longest(a, "ret")
            except t.Failed as e:
                out.append((b, short(str(e))))
                continue
            self.fail(f"blocked {b['symbol']}: ipath resolves it now, give it a path")
        return out

    def coverage(self):
        """(class, sites, sites whose every exit ipath resolves, sites with rows)"""
        rows = {r["entry"] for r in self.paths if r["endpoint"] == "irqoff"}
        by = collections.defaultdict(lambda: [0, 0, 0])
        for a, _, _, _, _, c in self.sites:
            n = by[c or "(no lock)"]
            n[0] += 1
            n[2] += f"{a:x}" in rows
            n[1] += f"{a:x}" in rows or self.resolves(a)
        return by

    def resolves(self, a):
        ex = self.exits(a)
        for x in ex:
            s = Finder(self.k.elf, self.targets["kernel"])
            try:
                if s.longest(a, x) is None or s.missing:
                    return False
            except t.Failed:
                return False
        return bool(ex)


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


def document(g, cover, blocked, params):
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
              e["why"], e["id"]) for e in j["loop"] if not e.get("uncounted")]))
    off = collections.defaultdict(list)
    for e in j["loop"]:
        if e.get("uncounted"):
            off[e["file"], e["id"]].append(e["line"])
    w("Bound 0 because they are on no counted path: " + "; ".join(
        f"`{f}` lines {', '.join(map(str, sorted(ns)))} ({i})"
        for (f, i), ns in off.items()) + ".\n")
    w("## Indirect jumps\n")
    w(table(("Site", "Targets", "Why this set", "ID"),
            [(f"`{e['file']}:{e['line']}` in `{e['function']}`", "jump table" if e.get("table") else
              ", ".join(f"`{x}`" for x in e["targets"]), e["why"], e["id"])
             for e in j.get("indirect", [])]))
    w("## Assumptions\n")
    w("`E-` is enforced by the code but not proven, `A-` is enforced by nothing here. "
      "`Uses` counts the entries above that depend on it.\n")
    w(table(("ID", "Uses", "Statement", "Basis"),
            [(x["id"], g.ids[x["id"]] or "all paths", x["statement"], x["basis"])
             for x in j["assumption"]]))
    w("## Parameters without a value\n")
    w(table(("Name", "Load", "Why"), [(f"`{n}`", x, s) for x, n, v, s in params if v is None]))
    w("## Coverage of the interrupts-off sites\n")
    w("`Resolved` counts the sites whose every exit `ipath.py` can reach without an error; "
      "`in paths.tsv` those that have rows. A class bound covers its listed holds only, so it "
      "is a bound of the class only where all three are equal.\n")
    w(table(("Lock class", "Sites", "Resolved", "In paths.tsv"),
            [(c, *n) for c, n in sorted(cover.items())]))
    w("## Stages that have no bound\n")
    w("The function named is on the stage, and `ipath.py` stops in it.\n")
    w(table(("Path", "Endpoint", "Function", "`ipath.py` reports"),
            [(b["path"], b["endpoint"], f"`{b['symbol']}`", r) for b, r in blocked]))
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
    a = ap.parse_args()
    try:
        with open(a.judgements, "rb") as f:
            j = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise t.Invalid(f"{a.judgements}: {e}") from e
    g = Tables(a, j)
    g.indirects()
    g.holds()
    g.parts()
    g.loops()
    if not g.bad:
        g.uncounted()
    params = g.params()
    g.inventory()
    blocked = g.blocked()
    if g.bad:
        raise t.Failed("\n  ".join([f"{len(g.bad)} problems"] + g.bad))
    cover = g.coverage()
    made = "generated by scripts/wcet/gen-tables.py from scripts/wcet/paths.toml; do not edit"
    ind = [dict(elf=g.images[e.get("elf", "kernel")].elf.name, address=f"{e['_at']:x}",
                targets=",".join(f"{x:x}" for x in e["_to"]),
                source=f"{e['file']}:{e['line']}", evidence_id=e["id"])
           for e in sorted(j.get("indirect", []), key=lambda e: e["_at"])]
    files = {
        "paths.tsv": tsv([made, "endpoint source: a part of a stage, checked, no bound"],
                         PATHS, g.paths),
        "loops.tsv": tsv([made, "what each ID says: loops.md"], LOOPS, g.rows),
        "indirect.tsv": tsv([made], INDIRECT, ind),
        "params.tsv": tsv([made, "no value, so ipath.py stops until it is decided:"] +
                          [f"  {n} ({x}): {s}" for x, n, v, s in params if v is None], PARAMS,
                          [dict(load=x, name=n, value=v, source=s)
                           for x, n, v, s in params if v is not None]),
        "loops.md": document(g, cover, blocked, params),
    }
    stale = []
    for name, text in files.items():
        p = os.path.join(a.out, name)
        if a.check:
            try:
                with open(p, encoding="utf-8") as f:
                    same = f.read() == text
            except FileNotFoundError:
                same = False
            stale += [] if same else [name]
        else:
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
    if stale:
        raise t.Failed(f"not what this build gives: {', '.join(stale)}")
    print(f"gen-tables: {len(g.paths)} path rows, {len(g.rows)} loops, {len(ind)} indirect, "
          f"{'equal' if a.check else 'written'}")
    return 0


if __name__ == "__main__":
    t.run(main)
