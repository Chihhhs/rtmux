#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Bound the instruction paths of paths.tsv in cycles (task M).

usage: ipath.py --config <name> --paths p.tsv --loops l.tsv --params p.tsv
                --costs calib.tsv --indirect i.tsv --out bounds.tsv
                [--cache cache-assumptions.tsv] [--sites sites.tsv]
                [--interference interference.tsv]
       ipath.py --self-test

The longest path from an entry to an exit is found in the disassembly of the
linked ELF. By default every instruction is charged a fetch that misses the cache
and walks the page table, and every data access a miss, a dirty victim and a
walk; only a row of --cache takes one of them away. All control transfers cost a
mispredicted branch. The result depends on the measured costs and on params.tsv
and is no proof.

Tables (TSV; an address is hexadecimal or symbol+offset):
  paths     config build path segment endpoint lock_class entry exit elf sha256
            load irq. exit is `ret` (the entry function returns), `sret` or an
            address, which is not executed any more. An entry `calib:<class>` is
            that cost. Rows of one segment are alternatives and the largest
            counts; the segments of an endpoint add up, and so do the endpoints
            trap, service and wake, in that order. Endpoint irqoff gives one
            bound a lock class.
  loops     elf address bound source evidence_file evidence_id status. address is
            the loop header, bound how often its back edges are taken, an integer
            expression over params. status: Proven, Checked (bounded) or Asserted.
  indirect  elf address targets (comma-separated)
  params    load name value; load * is for all. horizon is needed. A source of
            interference X has irq.X.burst, .spacing, .cost (cycles, or @segment
            of paths.tsv) and .delays, a list of <endpoint> or <path>:<endpoint>.
  cache     elf address access (fetch|data) drops (miss, wb, walk; a list) argument
  sites     elf address class: what an instruction really is, as a device access

elf is a path relative to the table's directory, or its base name in the tables
after paths.tsv.

Exit 0 every path has a bound; 1 one has none: an ELF with another hash, control
flow that is not resolved, a cycle without a bound, recursion, a cost class that
is missing, or a horizon that is passed; 2 a table that cannot be read.
"""

import argparse
import ast
import collections
import hashlib
import math
import os
import re
import subprocess
import tempfile

import tables as t

INSN = re.compile(r"^\s*([0-9a-f]+):\t([\w.]+)(?:\t([^#<]*))?")
LABEL = re.compile(r"^([0-9a-f]+) <(.+)>:$")
BRANCH = {"beq", "bne", "blt", "bge", "bltu", "bgeu", "beqz", "bnez"}
LOAD = {"lb", "lh", "lw", "ld", "lbu", "lhu", "lwu", "lwsp", "ldsp", "flw", "fld",
        "fldsp", "flwsp"}
STORE = {"sb", "sh", "sw", "sd", "swsp", "sdsp", "fsw", "fsd", "fsdsp", "fswsp"}
MUL = {"mul", "mulh", "mulhu", "mulhsu", "mulw"}
DIV = {"div", "divu", "rem", "remu", "divw", "divuw", "remw", "remuw"}
ALU = {"addi", "addiw", "add", "addw", "sub", "subw", "lui", "auipc", "li", "mv", "nop",
       "slt", "sltu", "slti", "sltiu", "xor", "xori", "or", "ori", "and", "andi",
       "sll", "srl", "sra", "slli", "srli", "srai", "sllw", "srlw", "sraw", "slliw",
       "srliw", "sraiw", "addi4spn", "addi16sp"}
STOP = {"ebreak", "unimp", "mret"}
ENDPOINTS = ("trap", "service", "wake")
STATUS = ("Proven", "Checked (bounded)", "Asserted")
OUT = ("config", "build", "profile", "load", "path", "endpoint", "lock_class", "unit",
       "bound", "interference", "elf_sha256", "terms", "counts", "proven", "checked",
       "asserted", "block_costs")

Insn = collections.namedtuple("Insn", "addr size op args")


def classify(op):
    """(cost class, more special class or None, data access?)"""
    if op in BRANCH or op in ("jal", "jalr", "j", "jr"):
        return "branch", None, False
    if op in LOAD:
        return "load", None, True
    if op in STORE:
        return "store", None, True
    if op in MUL:
        return "mul", None, False
    if op in DIV:
        return "div", None, False
    if op in ALU:
        return "alu", None, False
    if op.startswith("amo"):
        return "amo", None, True
    if op.startswith(("lr.", "sc.")):
        return "lrsc", None, True
    if op.startswith("csr"):
        return "csr", True, False
    if op in ("fence", "fence.i", "fence.tso", "sfence.vma"):
        return "fence", True, False
    if op == "ecall":
        return "sbi", None, False
    if op == "sret":
        return "sret", None, False
    return None, None, False


class Elf:
    def __init__(self, path):
        self.path, self.name = path, os.path.basename(path)
        with open(path, "rb") as f:
            self.sha = hashlib.sha256(f.read()).hexdigest()
        tool = os.environ.get("OBJDUMP") or \
            os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + "objdump"
        try:
            r = subprocess.run([tool, "-d", "--no-show-raw-insn", "-M", "no-aliases", path],
                               capture_output=True, text=True, check=False)
        except OSError as e:
            raise t.Invalid(f"{tool}: {e.strerror}") from e
        if r.returncode:
            raise t.Invalid(f"{tool} {path}: {r.stderr.strip()}")
        self.insns, self.symbols, self.names, self.order = {}, {}, {}, {}
        prev = None
        for line in r.stdout.split("\n"):
            if m := INSN.match(line):
                op = m.group(2)
                size = 2 if op.startswith("c.") else 4
                addr = int(m.group(1), 16)
                self.insns[addr] = Insn(addr, size, op.removeprefix("c."),
                                        (m.group(3) or "").strip().split(","))
                self.order[addr], prev = prev, addr
            elif m := LABEL.match(line):
                self.symbols.setdefault(m.group(2), []).append(int(m.group(1), 16))
                self.names.setdefault(int(m.group(1), 16), m.group(2))

    def address(self, s):
        m = re.fullmatch(r"(?:0x)?([0-9a-f]{4,16})", s)
        if m and s not in self.symbols:
            return int(m.group(1), 16)
        name, _, off = s.partition("+")
        got = self.symbols.get(name, [])
        if len(got) != 1:
            raise t.Failed(f"{self.name}: {len(got)} symbols {name}")
        try:
            return got[0] + int(off or "0", 0)
        except ValueError as e:
            raise t.Invalid(f"{self.name}: bad address {s}") from e

    def where(self, addr):
        base = max((a for a in self.names if a <= addr), default=None)
        return f"{self.name}:{addr:x}" + (
            f" ({self.names[base]}+{addr - base:#x})" if base is not None else "")


Cost = collections.namedtuple("Cost", "cycles counts")
ZERO = Cost(0, collections.Counter())


def plus(a, b, times=1):
    c = collections.Counter(a.counts)
    for k, n in b.counts.items():
        c[k] += n * times
    return Cost(a.cycles + b.cycles * times, c)


def largest(xs):
    xs = [x for x in xs if x is not None]
    return max(xs, key=lambda x: x.cycles) if xs else None


class Costs:
    def __init__(self, path):
        self.rows = {}
        for r in t.read(path, ("class", "max", "cost_kind", "includes", "base_class", "sample")):
            if r["cost_kind"] not in ("total", "increment"):
                raise t.Invalid(f"{path}: {r['class']} has no rule (cost_kind)")
            r["max"] = t.number(r["max"], f"{path}: {r['class']}")
            old = self.rows.get(r["class"])  # one row a load: the largest counts
            if not old or old["max"] < r["max"]:
                self.rows[r["class"]] = r

    def has(self, c):
        return c in self.rows

    def get(self, c, seen=()):
        r = self.rows.get(c)
        if not r:
            raise t.Failed(f"no cost for class {c}")
        if c in seen:
            raise t.Invalid(f"class {c} is its own base")
        base = self.get(r["base_class"], seen + (c,)) if r["cost_kind"] == "increment" else 0
        return r["max"] + base


class Paths:
    """The longest paths through one ELF, for one set of parameters."""

    def __init__(self, elf, costs, bounds, targets, sites, hits):
        self.elf, self.costs, self.bounds, self.targets = elf, costs, bounds, targets
        self.sites, self.hits, self.memo, self.used = sites, hits, {}, set()

    def weight(self, i):
        cls, special, data = classify(i.op)
        if i.addr in self.sites:
            cls, special = self.sites[i.addr], None
        elif cls is None:
            raise t.Failed(f"{self.elf.where(i.addr)}: unknown instruction {i.op}")
        elif special:
            detail = i.args[1] if i.op.startswith("csr") else i.op
            cls = f"{cls}:{detail}" if self.costs.has(f"{cls}:{detail}") else cls
        c = collections.Counter({cls: 1})
        for access in ("fetch", "data") if data else ("fetch",):
            gone = self.hits.get((i.addr, access), ())
            for part in ("miss", "walk") + (("wb",) if access == "data" else ()):
                if part not in gone:
                    c[part] += 1
        return Cost(sum(self.costs.get(k) * n for k, n in c.items()), c)

    def flow(self, i):
        """(successors in this function, callees, does it return?)"""
        nxt, op, args = i.addr + i.size, i.op, i.args
        if op in BRANCH:
            return [int(args[-1], 16), nxt], [], False
        if op == "j" or (op == "jal" and args[0] == "zero"):
            return [int(args[-1], 16)], [], False
        if op == "jal":
            return [nxt], [int(args[-1], 16)], False
        if op in ("jalr", "jr"):
            m = re.fullmatch(r"(-?\w+)\((\w+)\)", args[-1])
            off, reg = (int(m.group(1), 0), m.group(2)) if m else (0, args[-1])
            # c.jalr has one operand and links ra; c.jr has one and links nothing.
            link = "zero" if op == "jr" else args[0] if len(args) > 1 else "ra"
            if link == "zero" and reg == "ra" and off == 0:
                return [], [], True
            prev = self.elf.insns.get(self.elf.order.get(i.addr))
            if i.addr in self.targets:
                to = self.targets[i.addr]
            elif prev and prev.op == "auipc" and prev.args[0] == reg:
                hi = int(prev.args[1], 0)
                hi -= (hi >> 19) << 20
                to = [(prev.addr + (hi << 12) + off) & (2 ** 64 - 1)]
            else:
                raise t.Failed(f"{self.elf.where(i.addr)}: indirect jump without a target set")
            return (to, [], False) if link == "zero" else ([nxt], to, False)
        if op in STOP or op == "sret":
            return [], [], False
        return [nxt], [], False

    def longest(self, entry, goal, stack=()):
        """The largest cost from entry to goal, None when goal is not reached.

        goal is 'ret', 'sret' or an address, which may lie in a callee.
        """
        if entry in stack:
            raise t.Failed("recursion: " + " -> ".join(
                self.elf.where(a) for a in stack + (entry,)))
        if (entry, goal) not in self.memo:
            self.memo[entry, goal] = self.search(entry, goal, stack + (entry,))
        return self.memo[entry, goal]

    def search(self, entry, goal, stack):
        succ, done, inner, queue = {}, {}, {}, [entry]
        callees = {}
        while queue:
            a = queue.pop()
            if a in succ:
                continue
            i = self.elf.insns.get(a)
            if not i:
                raise t.Failed(f"{self.elf.where(a)}: no instruction there")
            if a == goal:
                succ[a], done[a] = [], ZERO
                continue
            nxt, calls, returns = self.flow(i)
            ends = (goal == "ret" and returns) or (goal == "sret" and i.op == "sret")
            succ[a], callees[a] = nxt, calls
            if ends:
                done[a] = self.weight(i)
            queue += nxt
        # A call takes the largest callee; one that never returns ends the path.
        extra = {}
        for a, calls in callees.items():
            if not calls:
                continue
            extra[a] = largest(self.longest(c, "ret", stack) for c in calls)
            if goal != "ret":
                inner[a] = largest(self.longest(c, goal, stack) for c in calls)
            if extra[a] is None:
                succ[a] = []
        pred = {a: [] for a in succ}
        for a, ns in succ.items():
            for n in set(ns):
                pred[n].append(a)
        # Only what lies on a way to the goal counts, so a panic loop does not.
        live, queue = set(), [a for a in succ if a in done or inner.get(a)]
        while queue:
            a = queue.pop()
            if a not in live:
                live.add(a)
                queue += pred[a]
        if entry not in live:
            return None
        succ = {a: [n for n in dict.fromkeys(succ[a]) if n in live] for a in live}
        order, back = self.loops(entry, succ)
        cost = {}
        for a in order:
            w = ZERO if a == goal else self.weight(self.elf.insns[a])
            cost[a] = plus(w, extra[a]) if extra.get(a) else w
        self.charge_loops(order, succ, back, cost)
        best = {entry: ZERO}
        result = None
        for a in order:
            here = best[a]
            if a in done:
                result = largest((result, plus(here, cost[a])))
            if inner.get(a):
                w = plus(self.loop_part[a], self.weight(self.elf.insns[a]))
                result = largest((result, plus(plus(here, w), inner[a])))
            for n in succ[a]:
                if (a, n) not in back:
                    best[n] = largest((best.get(n), plus(here, cost[a])))
        return result

    def loops(self, entry, succ):
        """(a topological order without the back edges, the back edges)"""
        post, state, stack = [], {entry: 1}, [(entry, iter(succ[entry]))]
        while stack:
            a, it = stack[-1]
            n = next(it, None)
            if n is None:
                post.append(a)
                stack.pop()
            elif n not in state:
                state[n] = 1
                stack.append((n, iter(succ[n])))
        order = post[::-1]
        at = {a: k for k, a in enumerate(order)}
        pred = {a: [] for a in order}
        for a in order:
            for n in succ[a]:
                pred[n].append(a)
        dom = {entry: entry}

        def meet(x, y):
            while x != y:
                if at[x] > at[y]:
                    x = dom[x]
                else:
                    y = dom[y]
            return x

        changed = True
        while changed:
            changed = False
            for a in order[1:]:
                new = None
                for p in pred[a]:
                    if p in dom:
                        new = p if new is None else meet(p, new)
                if dom.get(a) != new:
                    dom[a], changed = new, True
        back = set()
        for a in order:
            for n in succ[a]:
                if at[n] <= at[a]:
                    if meet(a, n) != n:
                        raise t.Failed(f"{self.elf.where(n)}: a cycle with two entries")
                    back.add((a, n))
        return order, back

    def charge_loops(self, order, succ, back, cost):
        """Add bound * (longest iteration) to the cost of every loop header."""
        self.loop_part = collections.defaultdict(lambda: ZERO)
        pred = {a: [] for a in order}
        for a in order:
            for n in succ[a]:
                pred[n].append(a)
        # Inner headers come later in the order, so they are charged first.
        for h in [a for a in reversed(order) if any(n == a for _, n in back)]:
            if h not in self.bounds:
                raise t.Failed(f"{self.elf.where(h)}: a cycle without a bound")
            self.used.add(h)
            body, queue = {h}, [a for a, n in back if n == h]
            tails = set(queue)
            while queue:
                a = queue.pop()
                if a not in body:
                    body.add(a)
                    queue += pred[a]
            best, turn = {h: ZERO}, None
            for a in order:
                if a not in body or a not in best:
                    continue
                here = plus(best[a], cost[a])
                if a in tails:
                    turn = largest((turn, here))
                for n in succ[a]:
                    if n in body and (a, n) not in back:
                        best[n] = largest((best.get(n), here))
            part = plus(ZERO, turn, self.bounds[h][0])
            self.loop_part[h] = part
            cost[h] = plus(cost[h], part)


def evaluate(expr, params, what):
    """A nonnegative integer expression over the parameters."""
    ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
           ast.Mult: lambda a, b: a * b, ast.FloorDiv: lambda a, b: a // b}

    def go(n):
        if isinstance(n, ast.Constant) and type(n.value) is int:
            return n.value
        if isinstance(n, ast.Name):
            return int(t.number(params.get(n.id), f"{what}: parameter {n.id}"))
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            return ops[type(n.op)](go(n.left), go(n.right))
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and \
                n.func.id in ("min", "max") and n.args and not n.keywords:
            return {"min": min, "max": max}[n.func.id](go(x) for x in n.args)
        raise t.Invalid(f"{what}: cannot evaluate {expr!r}")
    try:
        v = go(ast.parse(expr, mode="eval").body)
    except (SyntaxError, ZeroDivisionError) as e:
        raise t.Invalid(f"{what}: {expr!r}: {e}") from e
    if v < 0:
        raise t.Invalid(f"{what}: {expr!r} is {v}")
    return v


def interference(base, sources, horizon, what):
    """The fixed point R = C + sum (b + ceil(R/T)) C_i, and its iterations."""
    r, steps = base, []
    while True:
        steps.append(r)
        if r > horizon:
            raise t.Failed(f"{what}: {r:.0f} cycles pass the horizon of {horizon}")
        new = base + sum((s["burst"] + math.ceil(r / s["spacing"])) * s["cost"] for s in sources)
        if new == r:
            return r, steps
        r = new


def sources_of(params, segments, load):
    out = []
    for name in sorted({k.split(".")[1] for k in params if re.fullmatch(r"irq\.\w+\.\w+", k)}):
        s = {"name": name}
        for f in ("burst", "spacing", "cost", "delays"):
            v = params.get(f"irq.{name}.{f}")
            if v is None:
                raise t.Invalid(f"params: irq.{name}.{f} is missing for {load}")
            if f == "delays":
                s[f] = v.split(",")
            elif f == "cost" and v.startswith("@"):
                if v[1:] not in segments:
                    raise t.Failed(f"params: irq.{name}.cost names {v}, which has no path")
                s[f] = segments[v[1:]].cycles
            else:
                s[f] = t.number(v, f"params: irq.{name}.{f}")
        if s["spacing"] <= 0:
            raise t.Invalid(f"params: irq.{name}.spacing is not positive")
        out.append(s)
    return out


class Model:
    def __init__(self, a):
        self.costs = Costs(a.costs)
        self.loops = t.read(a.loops, ("elf", "address", "bound", "source", "evidence_file",
                                      "evidence_id", "status"))
        for r in self.loops:
            if r["status"] not in STATUS or r["evidence_id"] in ("", "-"):
                raise t.Invalid(f"{a.loops}: {r['address']}: no status or no evidence_id")
        self.indirect = t.read(a.indirect, ("elf", "address", "targets"))
        self.sites = t.read(a.sites, ("elf", "address", "class")) if a.sites else []
        self.cache = t.read(a.cache, ("elf", "address", "access", "drops", "argument")) \
            if a.cache else []
        self.params = t.read(a.params, ("load", "name", "value"))
        self.elfs, self.solvers = {}, {}

    def elf(self, path, sha):
        if path not in self.elfs:
            self.elfs[path] = Elf(path)
        e = self.elfs[path]
        if e.sha != sha:
            raise t.Failed(f"{path}: SHA-256 is {e.sha[:12]}, paths.tsv says {sha[:12]}")
        return e

    def of_load(self, load):
        p = {r["name"]: r["value"] for r in self.params if r["load"] == "*"}
        p.update({r["name"]: r["value"] for r in self.params if r["load"] == load})
        return p

    def solver(self, e, load):
        if (e.path, load) in self.solvers:
            return self.solvers[e.path, load]
        params = self.of_load(load)

        def mine(rows):
            return [r for r in rows if os.path.basename(r["elf"]) == e.name]
        bounds = {}
        for r in mine(self.loops):
            at = e.address(r["address"])
            if at in bounds:
                raise t.Invalid(f"loops: {r['address']} has two rows")
            bounds[at] = (evaluate(r["bound"], params, f"loops: {r['address']}"), r["status"])
        targets = {e.address(r["address"]): [e.address(x) for x in r["targets"].split(",") if x]
                   for r in mine(self.indirect)}
        if not all(targets.values()):
            raise t.Failed(f"indirect: a target set of {e.name} is empty")
        hits = {}
        for r in mine(self.cache):
            if r["access"] not in ("fetch", "data") or r["argument"] in ("", "-") or \
                    set(r["drops"].split(",")) - {"miss", "wb", "walk"}:
                raise t.Invalid(f"cache: bad row for {r['address']}")
            hits[e.address(r["address"]), r["access"]] = r["drops"].split(",")
        s = Paths(e, self.costs, bounds, targets,
                  {e.address(r["address"]): r["class"] for r in mine(self.sites)}, hits)
        self.solvers[e.path, load] = s
        return s

    def segment(self, r, load, root):
        """(cost, the solver's bounds that were used)"""
        if r["entry"].startswith("calib:"):
            c = r["entry"][6:]
            return Cost(self.costs.get(c), collections.Counter({c: 1})), {}, None
        path = os.path.join(root, r["elf"])
        s = self.solver(self.elf(path, r["sha256"]), load)
        s.used, s.memo = set(), {}
        goal = r["exit"] if r["exit"] in ("ret", "sret") else s.elf.address(r["exit"])
        got = s.longest(s.elf.address(r["entry"]), goal)
        if got is None:
            raise t.Failed(f"{r['path']} {r['segment']}: {r['exit']} is not reached "
                           f"from {r['entry']}")
        return got, {(s.elf.name, h): s.bounds[h][1] for h in s.used}, r["sha256"]


def bounds(a):
    base, plus_i, _ = a.config.partition("+i")
    build = "+i" if plus_i else "plain"
    rows = [r for r in t.read(a.paths, (
        "config", "build", "path", "segment", "endpoint", "lock_class", "entry", "exit",
        "elf", "sha256", "load", "irq")) if r["config"] == base and r["build"] == build]
    if not rows:
        raise t.Invalid(f"{a.paths} has no path of {a.config}")
    for r in rows:
        if r["endpoint"] not in ENDPOINTS + ("rt", "irqoff", "source"):
            raise t.Invalid(f"{a.paths}: endpoint {r['endpoint']}")
        if (r["endpoint"] == "irqoff") != (r["lock_class"] != "-"):
            raise t.Invalid(f"{a.paths}: {r['segment']}: lock_class goes with endpoint irqoff")
    m, root = Model(a), os.path.dirname(os.path.abspath(a.paths))
    loads = list(dict.fromkeys(x for r in rows for x in r["load"].split(",")))
    out, trail, bad = [], [], []
    for load in loads:
        # (path, endpoint, lock class) -> segment -> (cost, evidence, hash)
        found, named = {}, {}
        for r in rows:
            if load not in r["load"].split(","):
                continue
            try:
                got = m.segment(r, load, root)
            except t.Failed as e:
                bad.append(f"{load} {r['path']} {r['segment']}: {e}")
                continue
            segs = found.setdefault((r["path"], r["endpoint"], r["lock_class"]), {})
            if r["segment"] not in segs or segs[r["segment"]][0].cycles < got[0].cycles:
                segs[r["segment"]] = got
            named[r["segment"]] = largest((named.get(r["segment"]), got[0]))
        if bad:
            continue
        params = m.of_load(load)
        horizon = t.number(params.get("horizon"), f"params: horizon for {load}")
        sources = sources_of(params, named, load)
        for (path, end, lock), segs in found.items():
            if end == "source":
                continue
            segs = dict(segs)
            if end in ENDPOINTS:  # what comes before belongs to it, too
                for e in ENDPOINTS[:ENDPOINTS.index(end)]:
                    if (path, e, "-") not in found:
                        raise t.Invalid(f"{a.paths}: {path} has {end} and no {e}")
                    for s, got in found[path, e, "-"].items():
                        if s in segs:
                            raise t.Invalid(f"{a.paths}: {path} has segment {s} twice")
                        segs[s] = got
            total = ZERO
            for c, _, _ in segs.values():
                total = plus(total, c)
            mine = [s for s in sources if end in s["delays"] or f"{path}:{end}" in s["delays"]]
            what = f"{load} {path} {end}"
            try:
                r, steps = interference(total.cycles, mine, horizon, what)
            except t.Failed as e:
                bad.append(str(e))
                continue
            trail += [dict(config=base, build=build, load=load, path=path, endpoint=end,
                           lock_class=lock, step=n, cycles=x) for n, x in enumerate(steps)]
            evidence = {}
            for _, e, _ in segs.values():
                evidence.update(e)
            kinds = collections.Counter(evidence.values())
            out.append(dict(
                config=base, build=build, profile="bounded", load=load, path=path,
                endpoint=end, lock_class=lock, unit="cycle", bound=r,
                interference=r - total.cycles,
                elf_sha256=",".join(sorted({h for _, _, h in segs.values() if h})) or "-",
                terms=";".join(f"{s}={t.show(c.cycles)}" for s, (c, _, _) in segs.items()),
                counts=";".join(f"{k}={n}" for k, n in sorted(total.counts.items())),
                proven=kinds["Proven"], checked=kinds["Checked (bounded)"],
                asserted=kinds["Asserted"],
                block_costs=",".join(sorted(k for k in total.counts if m.costs.has(k) and
                                            m.costs.rows[k]["sample"] == "block")) or "-"))
    if bad:
        raise t.Failed("; ".join(bad))
    t.write(a.out, OUT, out)
    if a.interference:
        t.write(a.interference, ("config", "build", "load", "path", "endpoint", "lock_class",
                                 "step", "cycles"), trail)
    return out


# Costs that make the parts of a sum visible in its digits.
TEST_COSTS = {"alu": 1, "load": 1, "store": 1, "branch": 1, "miss": 100, "wb": 10,
              "walk": 10000}


def self_test():
    """Five fixtures of tests/host/wcet, two of which must not get a bound."""
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../tests/host/wcet")
    cc = os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + "gcc"
    status = 0
    with tempfile.TemporaryDirectory() as tmp:
        t.write(f"{tmp}/costs", ("class", "max", "cost_kind", "includes", "base_class", "sample"),
                [{"class": c, "max": v, "cost_kind": "total", "sample": "single"}
                 for c, v in TEST_COSTS.items()])
        t.write(f"{tmp}/params", ("load", "name", "value"),
                [{"load": "*", "name": "horizon", "value": 10 ** 12},
                 {"load": "*", "name": "turns", "value": 7}])
        t.write(f"{tmp}/indirect", ("elf", "address", "targets"), [])
        for name, bound, want in (
                ("bounded-loop", "turns", None), ("cold-page", None, None),
                ("eleven-pages", "3 * 11 - 1", None),
                ("indirect-call", None, "indirect jump without a target set"),
                ("unbounded-loop", None, "a cycle without a bound")):
            elf = f"{tmp}/{name}.elf"
            try:
                r = subprocess.run([cc, "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static",
                                    "-Wl,-Ttext=0x10000,-e,start", "-o", elf, f"{src}/{name}.S"],
                                   capture_output=True, text=True, check=False)
            except OSError as e:
                raise t.Invalid(f"{cc}: {e.strerror}") from e
            if r.returncode:
                raise t.Invalid(r.stderr)
            with open(elf, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
            t.write(f"{tmp}/paths", ("config", "build", "path", "segment", "endpoint",
                                     "lock_class", "entry", "exit", "elf", "sha256", "load", "irq"),
                    [dict(config="R0", build="plain", path=name, segment="all", endpoint="rt",
                          entry="start", exit="ret", elf=f"{name}.elf", sha256=sha, load="L0")])
            t.write(f"{tmp}/loops", ("elf", "address", "bound", "source", "evidence_file",
                                     "evidence_id", "status"),
                    [dict(elf=f"{name}.elf", address="turn", bound=bound, evidence_id="T1",
                          status="Asserted")] if bound else [])
            a = argparse.Namespace(config="R0", cache=None, sites=None, interference=None,
                                   out=f"{tmp}/out", **{k: f"{tmp}/{k}" for k in (
                                       "costs", "params", "indirect", "paths", "loops")})
            try:
                got, why = bounds(a)[0], ""
            except t.Failed as e:
                got, why = None, str(e)
            if want:
                ok = not got and want in why
            else:
                n = dict(x.split("=") for x in got["counts"].split(";")) if got else {}
                # Counted by hand from the sources.
                hand = {"bounded-loop": {"alu": "17", "branch": "9", "walk": "26", "miss": "26"},
                        "cold-page": {"load": "1", "walk": "5", "miss": "5", "wb": "1"},
                        "eleven-pages": {"load": "33"}}[name]
                ok = bool(got) and all(n.get(k) == v for k, v in hand.items())
                if name == "eleven-pages":  # a walk for each access, not one a page
                    ok = ok and int(n["walk"]) >= 33
                why = why or str(n)
            print(("ok   " if ok else "FAIL ") + name +
                  (" is refused" if want else " has a bound") + ("" if ok else f": {why}"))
            status |= not ok
    return int(status)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    need = ("config", "paths", "loops", "params", "costs", "indirect", "out")
    for x in need + ("cache", "sites", "interference"):
        ap.add_argument(f"--{x}")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    for x in need:
        if getattr(a, x) is None:
            ap.error(f"--{x} is required")
    print(f"ipath: {len(bounds(a))} bounds")
    return 0


if __name__ == "__main__":
    t.run(main)
