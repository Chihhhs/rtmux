#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Bound the instruction paths of paths.tsv in cycles (task M).

usage: ipath.py --config <name> --paths p.tsv --loops l.tsv --params p.tsv
                --costs calib.tsv --indirect i.tsv --out bounds.tsv
                [--excluded excluded.tsv] [--sites sites.tsv]
                [--cache cache-assumptions.tsv] [--interference interference.tsv]
                [--cache-shape cache.txt --cache-model cache-model.tsv [--cache-system R0]]
       ipath.py --self-test

The longest path from an entry to an exit is found in the disassembly of the
linked ELF. By default every instruction is charged a fetch that misses the cache
and walks the page table, and every data access a miss, a dirty victim and a
walk. A row of --cache takes one of them away, and --cache-shape with --cache-model
those of the fetches that the rules of fetch.py cover; the column model says which were
used. All control transfers cost a mispredicted branch. The result depends on the measured
costs, on params.tsv and on every row it names under assumptions, and is no proof.

Only what can execute on a way to the exit is analyzed. A call falls through when
its callee can return, which is derived from the callee's code (Paths.settle). A
callee that is needed neither to get past its call nor to reach an exit inside it
adds nothing, whatever it holds.

Tables (TSV; an address is hexadecimal or symbol+offset):
  paths     config build path segment endpoint lock_class entry exit elf sha256
            load irq. exit is `ret` (the entry function returns), `sret`, an
            address, which is not executed any more, or after:<address>, which is
            the last one executed. An entry `calib:<class>` is that cost. An
            entry `longest:irqoff` is the longest row of endpoint irqoff, W_off of
            the specification; it counts as open while one of those rows is open or
            has no cost. Rows of one segment are alternatives and the largest counts; the segments of an endpoint add up, and so do the endpoints
            trap, service and wake, in that order. Endpoint irqoff gives one
            bound a lock class; the class RAW is for windows without a lock.
            An entry `inside:<why>` in endpoint irqoff says that no window begins at the
            instruction in column symbol, as another one contains it. It costs nothing.
            An entry `open:<why>` says that something which belongs to the
            endpoint is not analyzed. Such an endpoint, and every later one that
            adds it, is written as <endpoint>-part: the sum of what is there, and
            no bound. So is every irqoff class while an instruction of an ELF that
            clears sstatus.SIE is the entry of no irqoff row. An optional column
            lock_number has the number of the class in enum lock_class; it goes to
            the output, where validate.py needs it. Two more optional columns hold lists
            of addresses. stops: instructions behind which the run is no longer part of
            the row, as it has turned interrupts on, so no way to the exit goes on
            after one, but for one that stands right before the exit. ways: pairs
            <branch>:<successor>, the only way that the branch goes in this row, as the
            code before it decides; nothing is assumed. rests: excluded
            branches that the choice of entry and exit rests on, counted like
            those that the search met.
  loops     elf address bound source evidence_file evidence_id status [kind] [paths].
            address is the loop header, bound how often its back edges are taken,
            an integer expression over params. status: Proven, Checked (bounded)
            or Asserted. kind `region` is for a cycle with several entries: bound
            is then how often control arrives at address, an address of the
            region, in one visit of the region; all of it is charged once more
            than the sum over its rows (Paths.collapse says why this covers
            every way). What is left without these addresses may not have a
            cycle with several entries.
            kind `total`: address is a conditional branch that leaves every loop
            around it once a counter has reached a constant, and bound is how
            often it is executed in one call of its function, over all levels of
            the loops. The limit is read from the code (Paths.cap) and the
            smaller of the two counts; a branch that does not work like this, as
            one that leaves the inner loop only, is refused. What cannot be
            repeated without passing it is charged this often and no more.
            kind `count`: bound is how often the instruction at address, such as
            a call, is executed in one call of its function, over all loops. No
            part of it is read from the code, so the evidence has to show it.
            kind `within:<address>`: the compiler gave one loop of the source
            several headers. bound holds for the back edges to this header and to
            the one at address, which lies around it, together.
            An optional column paths is as in excluded; for a path it names, a
            row is used in place of the one for the same address without paths.
  indirect  elf address targets (comma-separated) [evidence_id]
  excluded  elf address excluded source evidence_id status [paths]: the conditional branch
            at address never goes to its successor `excluded`. The assumptions,
            a list of IDs, are counted in every bound whose search met the branch.
            An optional column paths names the paths (a list) whose bounds may use
            the row; `-` or no column means all of them.
  params    load name value; load * is for all. horizon is needed. A source of
            interference X has irq.X.burst, .spacing, .cost (cycles, or @segment
            of paths.tsv, or a sum @a+@b of them) and .delays, a list of <endpoint> or <path>:<endpoint>.
            An optional column evidence_id, for the rows of a source only, names
            the assumptions behind a value.
  cache     elf address access (fetch|data) drops (miss, wb, walk; a list) argument
  sites     elf address class: what an instruction really is, as a device access.
            The class mmio:<x> is taken from the costs, or else mmio. A device is not
            cached, so an mmio access has no miss and no victim; its walk stays.

Machine mode. An ecall of the kernel costs class sbi, the call, and class mtrap, the
machine-mode timer interrupt that it can set up: the firmware turns the interrupt off when
it comes and on again only in sbi_set_timer (A-MTRAP). One more mtrap is in every bound,
for a timer set before. An ecall of a program is the trap into the kernel and costs class
ecall, which no other class stands for. An ELF with an sret is the kernel's.

elf is a path relative to the table's directory, or its base name in the tables
after paths.tsv.

In the output, proven, checked and asserted count the loop, region and excluded rows
that a bound depends on, and assumptions lists the evidence_id of these, of the
indirect rows and of the params rows of every source that delays the endpoint, with
the number of rows of each. An endpoint without a cost is written as <endpoint>-none with
the bound NA. That is so for what needs the missing piece, and for nothing else: a later
stage needs the stages before it, and what a source delays needs the cost of the source.
reason says what is open or missing. A bound is a whole number of cycles, rounded up from
an exact sum.

Exit 0 every path has a bound, or is marked as a part; 1 one has none: an ELF with another
hash, control flow that is not resolved, a cycle without a bound, recursion, a parameter
or a cost class that is missing, or a horizon that is passed (--out is written with the
others); 2 a table that cannot be read.
"""

import argparse
import ast
import collections
import hashlib
import math
import os
import re
import struct
import subprocess
import tempfile

import fetch
import tables as t

INSN = re.compile(r"^\s*([0-9a-f]+):\t([\w.]+)(?:\t([^#<]*))?")
LABEL = re.compile(r"^([0-9a-f]+) <(.+)>:$")
BRANCH = {"beq", "bne", "blt", "bge", "bltu", "bgeu", "beqz", "bnez"}
LOAD = {"lb", "lh", "lw", "ld", "lbu", "lhu", "lwu", "lwsp", "ldsp", "flw", "fld",
        "fldsp", "flwsp"}
SAVED = {f"s{n}" for n in range(12)}  # what a call leaves as it was
STORE = {"sb", "sh", "sw", "sd", "swsp", "sdsp", "fsw", "fsd", "fsdsp", "fswsp"}
MUL = {"mul", "mulh", "mulhu", "mulhsu", "mulw"}
DIV = {"div", "divu", "rem", "remu", "divw", "divuw", "remw", "remuw"}
ALU = {"addi", "addiw", "add", "addw", "sub", "subw", "lui", "auipc", "li", "mv", "nop",
       "slt", "sltu", "slti", "sltiu", "xor", "xori", "or", "ori", "and", "andi",
       "sll", "srl", "sra", "slli", "srli", "srai", "sllw", "srlw", "sraw", "slliw",
       "srliw", "sraiw", "addi4spn", "addi16sp"}
STOP = {"ebreak", "unimp", "mret"}
ENDPOINTS = ("trap", "service", "wake")
PART = "-part"  # of an endpoint that is no bound, as something of it is open
NONE = "-none"  # of an endpoint without a cost
LONGEST = "longest:irqoff"
STATUS = ("Proven", "Checked (bounded)", "Asserted")
OUT = ("config", "build", "profile", "load", "path", "endpoint", "lock_class", "unit",
       "bound", "interference", "elf_sha256", "terms", "counts", "proven", "checked",
       "asserted", "assumptions", "open", "block_costs", "lock_number", "model", "reason")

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
            d = f.read()
        self.sha = hashlib.sha256(d).hexdigest()
        self.segments = []  # (virtual, physical, size) of what is loaded
        try:
            at, (size, n) = struct.unpack_from("<Q", d, 32)[0], struct.unpack_from("<2H", d, 54)
            for k in range(n):
                kind, _, _, va, pa, _, room, _ = struct.unpack_from("<2I6Q", d, at + k * size)
                if kind == 1:
                    self.segments.append((va, pa, room))
        except struct.error as e:
            raise t.Invalid(f"{path}: a broken ELF file: {e}") from e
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
        # Only supervisor code returns from a trap; an ecall is an SBI call there.
        self.supervisor = any(i.op == "sret" for i in self.insns.values())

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

    def irq_off_sites(self):
        """The instructions that can clear sstatus.SIE and go on, traps apart."""
        out = set()
        for a, i in self.insns.items():
            if i.op in ("csrrci", "csrrc", "csrrw", "csrrwi") and i.args[1] == "sstatus":
                if i.op != "csrrci" or int(i.args[2], 0) & 2:
                    out.add(a)
        return out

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
            r["max"] = t.exact(r["max"], f"{path}: {r['class']}")
            if r["max"] < 0:
                raise t.Invalid(f"{path}: {r['class']} is negative")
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


class Unset(str):
    """In place of a bound that cannot be evaluated: why. Only who needs it fails."""


def given(x):
    if isinstance(x, Unset):
        raise t.Failed(x)
    return x


def reachable(heads, succ, without=()):
    """What can run from heads on, without passing one of the addresses without."""
    seen, queue = set(), [a for a in heads if a not in without]
    while queue:
        a = queue.pop()
        if a not in seen and a in succ:
            seen.add(a)
            queue += [n for n in succ[a] if n not in without]
    return seen


class Paths:
    """The longest paths through one ELF, for one set of parameters.

    bounds   {header: (turns, status)}, regions the same for a region with several
             entries, totals for a capping branch, counts for any instruction,
             shared {header: the header around it}, targets {indirect jump:
             addresses}, sites {address: class},
             hits {(address, access): parts}, cuts {branch: its excluded successor}
    """

    def __init__(self, elf, costs, bounds, targets, sites, hits, regions=None, cuts=None,
                 totals=None, counts=None, shared=None, stops=(), ways=None):
        self.totals, self.counts, self.shared = totals or {}, counts or {}, shared or {}
        self.elf, self.costs, self.bounds, self.targets = elf, costs, bounds, targets
        self.sites, self.hits, self.regions, self.cuts = sites, hits, regions or {}, cuts or {}
        for a, x in self.cuts.items():
            i = elf.insns.get(a)
            if not i or i.op not in BRANCH or x not in (int(i.args[-1], 16), a + i.size):
                raise t.Failed(f"{elf.where(a)}: no branch to {x:x} that could be excluded")
        self.flows = {}  # of flow(), for explore()
        self.ways = ways or {}
        for a, x in self.ways.items():
            i = elf.insns.get(a)
            if not i or i.op not in BRANCH or x not in (int(i.args[-1], 16), a + i.size):
                raise t.Failed(f"{elf.where(a)}: no branch that goes to {x:x}")
        self.stops = frozenset(stops)
        self.behind = {a + elf.insns[a].size for a in self.stops}
        self.plain = Paths(elf, costs, {}, targets, {}, {}, stops=stops, ways=ways) \
            if self.cuts else None
        self.returns, self.known, self.shape, self.reach = set(), set(), {}, {}
        self.whole, self.jumps = {}, {}
        self.fetch, self.reload = None, collections.Counter()  # see fetch.py
        self.feet, self.scoped = {}, False  # {(entry, goal): the lines it can fetch}
        self.entered = set()
        self.weights = {}  # of run(), where nothing else changes them
        self.forget()

    def forget(self):
        """Start a new path: what it depends on is collected from here on."""
        self.memo, self.used, self.used_cuts, self.used_targets = {}, set(), set(), set()
        self.used_counts = set()
        self.charge_goal = False  # is an address goal the last instruction executed?

    def priced(self, i):
        if not self.fetch:
            return self.weight(i)
        key = i.addr, self.fetch.key(i)
        if key not in self.weights:
            self.weights[key] = self.weight(i)
        return self.weights[key]

    def weight(self, i):
        cls, special, data = classify(i.op)
        device = False
        if i.addr in self.sites:
            cls, special = self.sites[i.addr], None
            base = cls.partition(":")[0]
            device = base == "mmio"
            cls = cls if self.costs.has(cls) else base
        elif cls is None:
            raise t.Failed(f"{self.elf.where(i.addr)}: unknown instruction {i.op}")
        elif special:
            detail = i.args[1] if i.op.startswith("csr") else i.op
            cls = f"{cls}:{detail}" if self.costs.has(f"{cls}:{detail}") else cls
        elif cls == "sbi" and not self.elf.supervisor:
            cls = "ecall"
        c = collections.Counter({cls: 1})
        cuts = self.fetch and self.fetch.shape.time_cuts and \
            i.op.startswith("csr") and i.args[1] == "time"
        if cls == "sbi":  # two cuts: the call, and the interrupt that it can set up
            c["mtrap"] += 1
            cuts = 2
        for k, n in self.reload.items():
            c[k] += cuts * n
        miss, walk = self.fetch.charge(i) if self.fetch else (1, 1)
        for access, parts in (("fetch", {"miss": miss, "walk": walk}),
                              ("data", {"miss": 1, "walk": 1, "wb": 1} if data else {})):
            gone = self.hits.get((i.addr, access), ())
            for part, n in parts.items():
                if n and part not in gone and not (
                        device and access == "data" and part != "walk"):
                    c[part] += n
        return Cost(sum(self.costs.get(k) * n for k, n in c.items()), c)

    def flow(self, i):
        """(successors in this function, callees, does it return?)"""
        nxt, op, args = i.addr + i.size, i.op, i.args
        if op in BRANCH:
            return [x for x in (int(args[-1], 16), nxt) if self.cuts.get(i.addr) != x], [], False
        if op == "j" or (op == "jal" and args[0] == "zero"):
            return [int(args[-1], 16)], [], False
        if op == "jal":
            return [nxt], [int(args[-1], 16)], False
        if op in ("jalr", "jr"):
            m = re.fullmatch(r"(-?\w+)\((\w+)\)", args[-1])
            off, reg = (int(m.group(1), 0), m.group(2)) if m else (0, args[-1])
            # c.jalr has one operand and links ra; c.jr has one and links nothing.
            link = "zero" if op == "jr" else args[0] if len(args) > 1 else "ra"
            if link == "t1":  # a PLT entry: ra is still that of the caller
                link = "zero"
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

    # ---- what can be reached, before anything is priced

    def walk(self, f, goal=None):
        """{address: flow} of what can execute in function f, up to goal.

        Code after a call is reached only when one of its callees can return. None
        stands for a flow that is not known; such an address may do anything.
        """
        if f in self.known:  # settled, so what its callees do is fixed
            if f not in self.whole:
                self.whole[f] = self.explore(f)
            if goal not in self.whole[f] and goal not in self.behind:
                return self.whole[f]
        return self.explore(f, goal)

    def explore(self, f, goal=None):
        seen, queue = {}, [f]
        while queue:
            a = queue.pop()
            if a in seen:
                continue
            if a == goal:
                seen[a] = [], [], False
                continue
            if a not in self.flows:
                i = self.elf.insns.get(a)
                try:
                    self.flows[a] = self.flow(i) if i else None
                except t.Failed:
                    self.flows[a] = None
            seen[a] = self.flows[a]
            if a in self.ways:
                seen[a] = [n for n in seen[a][0] if n == self.ways[a]], [], False
            if seen[a]:
                nxt, calls, _ = seen[a]
                if a in self.stops:
                    nxt = [n for n in nxt if n == goal]
                    seen[a] = nxt, [], False
                if not calls or any(c in self.returns for c in calls):
                    queue += nxt
        return seen

    def settle(self, entry):
        """Find which functions called from entry can return.

        The least set that is closed: a function is in it when its own code leads to
        a return, passing only calls of functions that are in it already. Any run
        that returns has a finite tree of calls, so by induction over that tree its
        functions are in the set; one outside it never returns. Names play no part.
        """
        if entry in self.known:
            return
        callers, queue, all_ = collections.defaultdict(set), [entry], set()
        while queue:
            f = queue.pop()
            if f in self.known:
                continue
            all_.add(f)
            seen = self.walk(f)
            self.shape[f] = {c for x in seen.values() if x for c in x[1]}
            if f not in self.returns and any(x is None or x[2] for x in seen.values()):
                self.returns.add(f)
                queue += callers[f]  # they get past the call now
            for c in self.shape[f]:
                callers[c].add(f)
                if c not in all_:
                    queue.append(c)
        self.known |= all_

    def can_return(self, f):
        self.settle(f)
        return f in self.returns

    def closure(self, f):
        self.settle(f)
        seen, queue = set(), [f]
        while queue:
            x = queue.pop()
            if x not in seen:
                seen.add(x)
                queue += self.shape[x]
        return seen

    def can_reach(self, f, goal):
        """Can goal (`ret` of f itself, `sret` or an address) execute once f is called?"""
        if goal == "ret":
            return self.can_return(f)
        if (f, goal) not in self.reach:
            todo = self.closure(f)
            hit = set()
            for g in todo:
                seen = self.walk(g, goal if goal in self.behind else None)
                if goal in seen or None in seen.values() or (
                        goal == "sret" and any(self.elf.insns[a].op == "sret" for a in seen)):
                    hit.add(g)
            grown = True
            while grown:
                more = {g for g in todo - hit if self.shape[g] & hit}
                hit |= more
                grown = bool(more)
            self.reach.update({(g, goal): g in hit for g in todo})
        return self.reach[f, goal]

    def leads(self, f, goal):
        """can_reach, and note what a No depends on: targets and excluded branches."""
        yes = self.can_reach(f, goal)
        if not yes:
            # without the excluded branches, if it is a No without them, too
            by = self if not self.plain or self.plain.can_reach(f, goal) else self.plain
            if f not in by.jumps:
                by.jumps[f] = {a for g in by.closure(f)
                               for a in by.walk(g).keys() & by.targets.keys()}
            self.used_targets |= by.jumps[f]
            if self.plain and by is self:
                for g in self.plain.closure(f):
                    self.used_cuts |= self.plain.walk(g).keys() & self.cuts.keys()
        return yes

    # ---- the longest path

    def longest(self, entry, goal, stack=()):
        """The largest cost from entry to goal, None when goal is not reached.

        goal is 'ret', 'sret' or an address, which may lie in a callee.
        """
        if entry in stack:
            raise t.Failed("recursion: " + " -> ".join(
                self.elf.where(a) for a in stack + (entry,)))
        if not self.scoped:
            if (entry, goal) not in self.memo:
                self.memo[entry, goal] = self.search(entry, goal, stack + (entry,))
            return self.memo[entry, goal]
        # Rule `resident` of fetch.py for this call: its lines that fit are paid for here,
        # once, besides those that a call around it has paid for. It need not be cheaper.
        outer, lines = self.fetch.resident, self.feet[entry, goal]
        held = outer & lines
        key = entry, goal, held
        if key not in self.memo:
            more = self.fetch.keep(lines) - held
            got = []
            for new in (frozenset(), more) if more else (more,):
                self.fetch.resident = held | new
                x = self.search(entry, goal, stack + (entry,))
                if x and new:
                    x = plus(x, Cost(self.costs.get("miss"), collections.Counter(miss=1)), len(new))
                got.append(x)
            self.fetch.resident = outer
            self.memo[key] = None if None in got else min(got, key=lambda x: x.cycles)
        return self.memo[key]

    def search(self, entry, goal, stack):
        self.settle(entry)
        succ, done, calls = {}, set(), {}
        for a, known in self.walk(entry, goal).items():
            if a == goal:
                succ[a] = []
                done.add(a)
                continue
            if known is None:
                if a not in self.elf.insns:
                    raise t.Failed(f"{self.elf.where(a)}: no instruction there")
                known = self.flow(self.elf.insns[a])  # fails, and says why
            nxt, calls[a], returns = known
            if a in self.cuts:
                self.used_cuts.add(a)
            if a in self.targets:
                self.used_targets.add(a)
            if (goal == "ret" and returns) or \
                    (goal == "sret" and self.elf.insns[a].op == "sret"):
                done.add(a)
            # A call that never returns ends the path: no fall through.
            back = [c for c in calls[a] if self.leads(c, "ret")]
            succ[a] = nxt if back or not calls[a] else []
        into = {a: [c for c in cs if goal != "ret" and self.leads(c, goal)]
                for a, cs in calls.items()}
        pred = {a: [] for a in succ}
        for a, ns in succ.items():
            for n in set(ns):
                pred[n].append(a)
        # Only what lies on a way to the goal counts, so a panic loop does not, and
        # neither do the callees on a way that does not get there.
        live, queue = set(), [a for a in succ if a in done or into.get(a)]
        while queue:
            a = queue.pop()
            if a not in live:
                live.add(a)
                queue += pred[a]
        if entry not in live:
            return None
        raw = succ
        succ = {a: [n for n in dict.fromkeys(succ[a]) if n in live] for a in live}
        own, cost, inner = {}, {}, {}
        for a in sorted(live):
            own[a] = cost[a] = ZERO if a == goal and not self.charge_goal else \
                self.priced(self.elf.insns[a])
            if calls.get(a) and succ[a]:
                cost[a] = plus(own[a], largest(self.longest(c, "ret", stack) for c in calls[a]
                                               if self.can_return(c)))
            if into.get(a):
                inner[a] = largest(self.longest(c, goal, stack) for c in into[a])
        if self.fetch and self.fetch.shape.resident and not self.scoped:
            self.feet[entry, goal] = self.fetch.footprint(live).union(
                *(self.feet.get((c, "ret"), ()) for a in live if succ[a] for c in calls.get(a, ())),
                *(self.feet.get((c, goal), ()) for a in live for c in into.get(a, ())))
        extra = self.capped(entry, raw, cost)
        entry = self.collapse(entry, succ, own, cost, inner)
        order, back = self.loops(entry, succ)
        self.charge_loops(order, succ, back, cost)
        best = {entry: ZERO}
        result = None
        for a in order:
            here = best[a]
            if a in done:
                result = largest((result, plus(here, cost[a])))
            if inner.get(a):
                w = plus(self.loop_part[a], own[a])
                result = largest((result, plus(plus(here, w), inner[a])))
            for n in succ[a]:
                if (a, n) not in back:
                    best[n] = largest((best.get(n), plus(here, cost[a])))
        return plus(result, extra) if result else result

    # ---- a cap that holds over nested loops

    def capped(self, entry, succ, cost):
        """Take what a `total` row caps out of cost; what it costs in the whole call.

        Let D be the most executions of the branch b in a call (cap), and T the
        instructions that lie on a cycle, on none without b, and cannot follow the
        exit of b. Between two executions of a in T there is one of b. So before the
        k-th execution of a there are k - 1 of b, none of which took the exit, and the
        D-th takes it: a runs at most D times. The cost of any way through the
        function is the sum over its instructions of executions times cost. It is no
        more than the longest way with T at no cost, plus D times the sum over T,
        however the loops around are nested.
        """
        extra = ZERO
        for a in sorted(self.counts.keys() & cost.keys()):
            # The same argument with T = {a}.
            self.used_counts.add(a)
            extra, cost[a] = plus(extra, cost[a], given(self.counts[a][0])), ZERO
        if entry not in self.elf.names:  # the counter may have any value
            return extra
        for b in sorted(self.totals.keys() & succ.keys() & cost.keys()):
            most, leave = self.cap(b, entry, succ)
            self.used.add(b)
            after = reachable([leave], succ)
            for a in sorted(cost.keys() - after):
                if a in reachable(succ[a], succ) and (
                        a == b or a not in reachable(succ[a], succ, {b})):
                    extra = plus(extra, cost[a], min(most, given(self.totals[b][0])))
                    cost[a] = ZERO
        return extra

    def cap(self, b, entry, succ):
        """(how often branch b can run in a call, the successor that ends it), from the code.

        One register of b is a counter. Every way from b back to b adds 1 to it and
        nothing else writes it there, it starts from a constant, and the other register
        holds the same constant whenever b runs. The side of b that is taken once the
        counter is there does not lead to b again, so it leaves every loop around b.
        Registers that a call on the way may change are not accepted.
        """
        def no(why):
            raise t.Failed(f"{self.elf.where(b)}: no total bound: {why}")
        i = self.elf.insns[b]
        if i.op not in ("beq", "bne", "blt", "bltu", "bge", "bgeu"):
            no("not a branch that compares")
        to, past = int(i.args[2], 16), b + i.size
        ends = [x for x in (to, past) if x in succ and b not in reachable([x], succ)]
        if len(ends) != 1 or to == past:
            no("neither side leaves every loop around it" if not ends else "it is in no loop")
        again = reachable([x for x in succ[b] if x != ends[0]], succ)
        before = {a for a in succ if b in reachable([a], succ)}
        taken = ends[0] == to
        x, y = i.args[:2]
        # (counter, limit, is the exit taken at the limit itself?)
        ways = {"beq": [(x, y, True), (y, x, True)] if taken else [],
                "bne": [] if taken else [(x, y, True), (y, x, True)],
                "blt": [(y, x, False)] if taken else [(x, y, True)],
                "bge": [(x, y, True)] if taken else [(y, x, False)]}[i.op.removesuffix("u")]
        why = "the exit does not compare a counter with its upper limit"
        for c, limit, at_limit in ways:
            writes = {a for a in before if self.writes(a) == c}
            every = {a for a in before if self.writes(a) == limit}
            sets = {a for a in every if b in reachable(succ[a], succ, every)}  # not overwritten
            up = {a for a in writes if self.elf.insns[a].op in ("addi", "addiw") and
                  self.elf.insns[a].args[1:] in ([c, "1"], ["1"])}
            start = [self.constant(a) for a in writes - up]
            ends_at = {self.constant(a) for a in sets}
            loop = again & before
            if not up or (writes & loop) - up:
                why = "the counter gets another value inside the loops"
            elif b in reachable([x for x in succ[b] if x != ends[0]], succ, up):
                why = "there is a way around the increment"
            elif None in start or not start or b in reachable([entry], succ, writes - up):
                why = "the counter does not start from a constant"
            elif len(ends_at) != 1 or None in ends_at or b in reachable([entry], succ, sets):
                why = "the limit is not one constant"
            elif any(self.elf.insns[a].op in ("jal", "jalr") and
                     self.elf.insns[a].args[0] != "zero" for a in before) and not (
                         {c, limit} <= SAVED):
                why = "a call may change the registers"
            elif min(start) < 0 or max(ends_at) < max(start):
                why = "the counter does not start below the limit"
            else:
                # the first time, the counter may not have been raised yet
                late = b in reachable(writes - up, succ, up)
                return max(ends_at) - min(start) + (not at_limit) + late, ends[0]
        return no(why)

    def writes(self, a):
        """The register that an instruction sets, or None."""
        i = self.elf.insns[a]
        return None if i.op in BRANCH or i.op in STORE or i.op in ("j", "jr") else i.args[0]

    def constant(self, a):
        i = self.elf.insns[a]
        if i.op == "li":
            return int(i.args[1], 0)
        return int(i.args[2], 0) if i.op == "addi" and i.args[1:2] == ["zero"] else None

    # ---- regions with several entries

    def cycles(self, nodes, succ):
        """The strongly connected sets of the subgraph, without single addresses."""
        index, low, held, stack, out = {}, {}, set(), [], []
        for root in sorted(nodes):
            if root in index:
                continue
            work = [(root, None)]
            while work:
                a, it = work.pop()
                if it is None:
                    index[a] = low[a] = len(index)
                    stack.append(a)
                    held.add(a)
                    it = iter([n for n in succ[a] if n in nodes])
                for n in it:
                    if n not in index:
                        work += [(a, it), (n, None)]
                        break
                    if n in held:
                        low[a] = min(low[a], index[n])
                else:
                    if work:
                        low[work[-1][0]] = min(low[work[-1][0]], low[a])
                    if low[a] == index[a]:
                        k = stack.index(a)
                        group = set(stack[k:])
                        del stack[k:]
                        held -= group
                        if len(group) > 1 or a in succ[a]:
                            out.append(group)
        return out

    def entries(self, group, succ, entry):
        return sorted({n for a in succ if a not in group for n in succ[a] if n in group} |
                      ({entry} & group))

    def turns(self, head, group, succ):
        """The bound of the loop with this header."""
        if head not in self.bounds:
            raise t.Failed(f"{self.elf.where(head)}: a cycle without a bound")
        self.used.add(head)
        return given(self.bounds[head][0])

    def arrivals(self, group, heads):
        """{address: most arrivals} of the region rows that lie in the group"""
        rows = sorted(a for a in self.regions if a in group)
        if not rows:
            raise t.Failed(f"{self.elf.where(heads[0])}: a cycle with two entries "
                           f"({', '.join(self.elf.where(h) for h in heads)}) and no region row")
        self.used.update(rows)
        return {a: given(self.regions[a][0]) for a in rows}

    def collapse(self, entry, succ, own, cost, inner):
        """Replace each region with several entries by one address; the new entry.

        Let n(h) bound the arrivals at each address h that has a row, in one visit
        of the region, and N be their sum. These arrivals cut the visit into at most
        N + 1 pieces that pass no such h. Without them, a piece meets every remaining
        address at most once, except in the cycles that are left, and enters each of
        those at most once, as it cannot come back to a strongly connected set that
        it has left. So n(h) times each h and N + 1 times the sum of all the rest is
        no less than the cost of any way through the region, whichever entry and exit
        it takes, and also of one that ends inside.
        """
        queue = [set(succ)]
        while queue:
            for group in self.cycles(queue.pop(), succ):
                heads = self.entries(group, succ, entry)
                if len(heads) == 1:
                    queue.append(group - {heads[0]})
                    continue
                most = self.arrivals(group, heads)
                h = min(most)
                whole = plus(ZERO, self.all_once(group - most.keys(), succ, cost, entry),
                             sum(most.values()) + 1)
                for a, n in most.items():
                    whole = plus(whole, cost[a], n)
                ends = [inner.pop(a) for a in sorted(group) if inner.get(a)]
                out = list(dict.fromkeys(x for a in sorted(group) for x in succ[a]
                                         if x not in group))
                for a in group:
                    del succ[a], own[a], cost[a]
                for a in succ:
                    succ[a] = list(dict.fromkeys(h if x in group else x for x in succ[a]))
                succ[h], own[h], cost[h] = out, whole, whole
                if ends:
                    inner[h] = largest(ends)
                if entry in group:
                    entry = h
        return entry

    def all_once(self, nodes, succ, cost, entry):
        """The sum over nodes, a cycle among them charged for one visit of it."""
        total, rest = ZERO, set(nodes)
        for group in self.cycles(nodes, succ):
            heads = self.entries(group, succ, entry)
            if len(heads) != 1:
                raise t.Failed(f"{self.elf.where(heads[0])}: a cycle with two entries inside "
                               "a region")
            n = self.turns(heads[0], group, succ) + 1
            total = plus(total, plus(cost[heads[0]], self.all_once(
                group - {heads[0]}, succ, cost, entry)), n)
            rest -= group
        for a in sorted(rest):
            total = plus(total, cost[a])
        return total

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
        bodies = {}
        for h in {n for _, n in back}:
            body, queue = {h}, [a for a, n in back if n == h]
            while queue:
                a = queue.pop()
                if a not in body:
                    body.add(a)
                    queue += pred[a]
            bodies[h] = body
        # One bound for several headers: n back edges to any of them cut a visit of the
        # loop into n + 1 pieces without one. A piece that begins at the inner header is
        # the end of a way from the outer one, which dominates it, so the longest way
        # from there to any of these back edges is no less than each piece but the last,
        # and that is part of the way on from the outer header.
        root = {}
        for w, h in self.shared.items():
            if w in bodies and h in bodies and w in bodies[h] and not any(
                    w in bodies[x] and x in bodies[h] and x not in (w, h) and
                    self.shared.get(x) != h for x in bodies):
                root[w] = h
                self.used.add(w)
        # Inner headers come later in the order, so they are charged first.
        for h in [a for a in reversed(order) if a in bodies and a not in root]:
            body = bodies[h]
            tails = {a for a, n in back if n == h or root.get(n) == h}
            turns = self.turns(h, body, succ)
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
            part = plus(ZERO, turn, turns)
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
            if n.id not in params:
                raise t.Failed(f"{what}: parameter {n.id} has no value")
            return int(t.number(params[n.id], f"{what}: parameter {n.id}"))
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
            raise t.Failed(f"{what}: {t.show(math.ceil(r))} cycles pass the horizon of {horizon}")
        new = base + sum((s["burst"] - -r // s["spacing"]) * s["cost"] for s in sources)
        if new == r:
            return r, steps
        r = new


def sources_of(params, segments, failed, load, ids):
    """The sources of interference; ids has the evidence_id of a parameter.

    A source whose numbers are not all there has a reason under fail. What it delays
    has to be known, as nothing else says which bounds cannot do without it.
    """
    out = []
    for name in sorted({k.split(".")[1] for k in params if re.fullmatch(r"irq\.\w+\.\w+", k)}):
        s = {"name": name, "rows": [], "evidence": {}, "fail": ""}
        if f"irq.{name}.delays" not in params:
            raise t.Invalid(f"params: irq.{name}.delays is missing for {load}")
        for f in ("burst", "spacing", "cost", "delays"):
            v = params.get(f"irq.{name}.{f}")
            if v is None:
                s["fail"] = f"params: irq.{name}.{f} has no value"
                continue
            if ids[f"irq.{name}.{f}"] not in ("", "-"):
                s["evidence"]["param", f"irq.{name}.{f}"] = "", ids[f"irq.{name}.{f}"]
            if f == "delays":
                s[f] = v.split(",")
            elif f == "cost" and v.startswith("@"):
                s[f] = 0
                for x in v.split("+"):
                    if x[1:] in failed:
                        s["fail"] = f"source {name}: {failed[x[1:]]}"
                    elif x[1:] not in segments or x[0] != "@":
                        raise t.Failed(f"params: irq.{name}.cost names {x}, which has no path")
                    else:
                        s[f] += segments[x[1:]].cycles
                        s["rows"].append(x[1:])
            else:
                s[f] = t.exact(v, f"params: irq.{name}.{f}")
                if s[f] < 0 or f == "spacing" and not s[f]:
                    raise t.Invalid(f"params: irq.{name}.{f} is not positive")
        out.append(s)
    return out


class Model:
    def __init__(self, a):
        self.costs = Costs(a.costs)
        self.loops = t.read(a.loops, ("elf", "address", "bound", "source", "evidence_file",
                                      "evidence_id", "status"), ("kind", "paths"))
        self.excluded = t.read(a.excluded, ("elf", "address", "excluded", "source",
                                            "evidence_id", "status"), ("paths",)) if a.excluded else []
        for r in self.loops:
            if r["kind"] not in ("-", "loop", "region", "total", "count") and \
                    not r["kind"].startswith("within:"):
                raise t.Invalid(f"{a.loops}: {r['address']}: kind {r['kind']}")
        for r in self.loops + self.excluded:
            if r["status"] not in STATUS or r["evidence_id"] in ("", "-"):
                raise t.Invalid(f"{a.loops}: {r['address']}: no status or no evidence_id")
        self.indirect = t.read(a.indirect, ("elf", "address", "targets"), ("evidence_id",))
        self.sites = t.read(a.sites, ("elf", "address", "class")) if a.sites else []
        self.cache = t.read(a.cache, ("elf", "address", "access", "drops", "argument")) \
            if a.cache else []
        self.params = t.read(a.params, ("load", "name", "value"), ("evidence_id",))
        for r in self.params:
            if r["evidence_id"] not in ("", "-") and not r["name"].startswith("irq."):
                raise t.Invalid(f"{a.params}: {r['name']}: evidence_id is for a source only")
        self.elfs, self.solvers, self.fetches = {}, {}, {}
        self.shape = fetch.Shape(a.cache_shape, a.cache_model, a.cache_system) \
            if a.cache_shape else None

    def elf(self, path, sha):
        if path not in self.elfs:
            self.elfs[path] = Elf(path)
        e = self.elfs[path]
        if e.sha != sha:
            raise t.Failed(f"{path}: SHA-256 is {e.sha[:12]}, paths.tsv says {sha[:12]}")
        return e

    def of_load(self, load, column="value"):
        p = {r["name"]: r[column] for r in self.params if r["load"] == "*"}
        p.update({r["name"]: r[column] for r in self.params if r["load"] == load})
        return p

    def solver(self, e, load, path, stops=frozenset(), ways=frozenset()):
        """The search for the rows of a path: an excluded branch may hold for some only."""
        scoped = {p for r in self.excluded + self.loops if r["paths"] != "-" for p in r["paths"].split(",")}
        key = e.path, load, path if path in scoped else "-", stops, ways
        if key in self.solvers:
            return self.solvers[key]
        params = self.of_load(load)

        def mine(rows):
            return [r for r in rows if os.path.basename(r["elf"]) == e.name]
        bounds, regions, totals, counts, shared, cuts = {}, {}, {}, {}, {}, {}
        kinds = {"region": regions, "total": totals, "count": counts}
        seen = {}
        # A row for this path goes before the one for all of them.
        for r in sorted(mine(self.loops), key=lambda r: r["paths"] == "-"):
            if r["paths"] != "-" and path not in r["paths"].split(","):
                continue
            at = e.address(r["address"])
            # A loop header is an instruction, too, and can have a count besides its bound.
            one = at, r["kind"] == "count"
            if one in seen:
                if (seen[one] == "-") == (r["paths"] == "-"):
                    raise t.Invalid(f"loops: {r['address']} has two rows")
                continue
            seen[one] = r["paths"]
            if r["kind"].startswith("within:"):
                shared[at] = e.address(r["kind"].partition(":")[2])
            try:
                n = evaluate(r["bound"], params, f"loops: {r['address']}")
            except t.Failed as x:
                n = Unset(x)
            kinds.get(r["kind"], bounds)[at] = n, r["status"], r["evidence_id"]
        for r in mine(self.excluded):
            if r["paths"] != "-" and path not in r["paths"].split(","):
                continue
            at = e.address(r["address"])
            if at in cuts:
                raise t.Invalid(f"excluded: {r['address']} has two rows")
            cuts[at] = e.address(r["excluded"]), r["status"], r["evidence_id"]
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
                  {e.address(r["address"]): r["class"] for r in mine(self.sites)}, hits,
                  regions, {a: c[0] for a, c in cuts.items()}, totals, counts, shared, stops,
                  dict(ways))
        s.evidence = {("turns", a): x[1:] for a, x in (
            *bounds.items(), *regions.items(), *totals.items())}
        s.evidence.update({("count", a): c[1:] for a, c in counts.items()})
        s.evidence.update({("cut", a): c[1:] for a, c in cuts.items()})
        s.evidence.update({("to", e.address(r["address"])): ("", r["evidence_id"])
                           for r in mine(self.indirect)})
        if self.shape:
            if e.path not in self.fetches:
                self.fetches[e.path] = fetch.Fetch(e, self.shape, targets)
            s.fetch = self.fetches[e.path]
        self.solvers[key] = s
        return s

    def run(self, r, load, root, scoped=False):
        """(the search, its result) of a row, with rule `resident` of fetch.py or not."""
        path = os.path.join(root, r["elf"])
        e = self.elf(path, r["sha256"])

        def listed(column):
            return frozenset(e.address(x) for x in r.get(column, "-").split(",") if x != "-")
        ways = frozenset(tuple(map(e.address, x.split(":"))) for x in
                         r.get("ways", "-").split(",") if x != "-")
        if any(len(x) != 2 for x in ways):
            raise t.Invalid(f"{r['segment']}: ways is no list of <branch>:<successor>")
        s = self.solver(e, load, r["path"], listed("stops"), ways)
        s.forget()
        if listed("rests") - s.cuts.keys():
            raise t.Failed(f"{r['segment']}: it rests on a branch that excluded has no row for")
        s.used_cuts |= listed("rests")
        goal, entry = r["exit"], s.elf.address(r["entry"])
        if goal not in ("ret", "sret"):
            s.charge_goal = goal.startswith("after:")
            goal = s.elf.address(goal.removeprefix("after:"))
        if s.fetch:
            s.fetch.enter(entry)
            if entry not in s.entered:  # a weight from before may not know of it
                s.entered.add(entry)
                s.weights = {}
            s.fetch.resident = frozenset()
        s.scoped = scoped
        reload = self.shape.reload() if self.shape else collections.Counter()
        if reload != s.reload:
            s.reload, s.weights = reload, {}
        got = s.longest(entry, goal)
        if got is None:
            raise t.Failed(f"{r['path']} {r['segment']}: {r['exit']} is not reached "
                           f"from {r['entry']}")
        return s, got, s.feet.get((entry, goal), ())

    def footprints(self, rows, load, root):
        """Find what each call of these rows can fetch, which does not depend on a cost.

        Shape.most becomes the most lines that a cut in one of them can cost. Returns
        {number of a row that has no cost: why}.
        """
        out = {}
        if not (self.shape and self.shape.resident):
            return out
        for k, r in enumerate(rows):
            if ":" not in r["entry"]:
                try:
                    s, _, lines = self.run(r, load, root)
                except t.Failed as e:
                    out[k] = e
                    continue
                self.shape.most = max(self.shape.most, s.fetch.most(lines))
        return out

    def segment(self, r, load, root):
        """(cost, {row it depends on: (status, evidence_id)}, hash)"""
        if r["entry"].startswith("calib:"):
            c = r["entry"][6:]
            return Cost(self.costs.get(c), collections.Counter({c: 1})), {}, None
        s, got, _ = self.run(r, load, root, bool(self.shape and self.shape.resident))
        rows = self.rows_of(s)
        if self.shape:
            rows.update({("fetch", k): ("", i) for k, i in self.shape.evidence.items()})
        return got, rows, r["sha256"]

    def rows_of(self, s):
        rows = [("turns", a) for a in s.used] + [("count", a) for a in s.used_counts] + \
            [("cut", a) for a in s.used_cuts] + [("to", a) for a in s.used_targets]
        return {(s.elf.name, *k): s.evidence[k] for k in rows}

    def events(self, n):
        return Cost(sum(self.costs.get(k) * x for k, x in n.items()), collections.Counter(n))


def unlisted_windows(m, rows, root):
    """How many instructions that clear SIE no irqoff row starts at."""
    mine = [r for r in rows if r["endpoint"] == "irqoff"]
    listed = collections.defaultdict(set)
    for r in mine:
        path = os.path.join(root, r["elf"])
        # the `symbol` of an open row says where it is
        at = r.get("symbol", "-") if r["entry"].startswith(("open:", "inside:")) else r["entry"]
        if at != "-":
            listed[path, r["sha256"]].add(at)
    n = 0
    for (path, sha), at in listed.items():
        try:
            e = m.elf(path, sha)
            n += len(e.irq_off_sites() - {e.address(x) for x in at})
        except t.Failed:
            n += 1  # the row itself reports it
    return n


def brief(reasons):
    """A few of the reasons, on one line."""
    each = list(dict.fromkeys(reasons))
    return "; ".join(each[:3]) + (f"; and {len(each) - 3} more" if len(each) > 3 else "")


def price(m, rows, load, root):
    """(found, gaps, failed, cuts) of the rows of a load.

    The first three go by (path, endpoint, lock class): found has {segment: (cost,
    evidence, hash)}, the others have reasons. cuts is what a cut costs, in a hold or not.
    """
    found, gaps, failed = {}, collections.defaultdict(list), collections.defaultdict(list)
    cuts = {}
    if m.shape:
        m.shape.most = 0
    # A cut in a hold is a machine-mode trap and hits a hold; elsewhere it hits any row.
    for holds in (True, False):
        group = [r for r in rows if (r["endpoint"] == "irqoff") == holds]
        broken = m.footprints(group, load, root)
        for k, r in enumerate(group):
            key = r["path"], r["endpoint"], r["lock_class"]
            segs = found.setdefault(key, {})
            if r["entry"].startswith("open:"):
                gaps[key].append(f"{r['segment']}: {r['entry'][5:]}")
                continue
            try:
                if k in broken:
                    raise broken[k]
                if r["entry"] == LONGEST:
                    got = longest_hold(found, gaps, failed, gaps[key])
                else:
                    got = m.segment(r, load, root)
            except t.Failed as e:
                failed[key].append(f"{r['path']} {r['segment']}: {e}")
                continue
            old = segs.get(r["segment"])
            if old:  # that the other row is no longer rests on what that one rests on
                got = (largest((old[0], got[0])), {**old[1], **got[1]}, got[2])
            segs[r["segment"]] = got
        cuts[holds] = m.shape.reload() if m.shape else collections.Counter()
    return found, gaps, failed, cuts


def longest_hold(found, gaps, failed, missing):
    """W_off: the dearest row of endpoint irqoff. What no row bounds goes to missing."""
    holds = [x for k, segs in found.items() if k[1] == "irqoff" for x in segs.values()]
    open_ = sum(len(v) for g in (gaps, failed) for k, v in g.items() if k[1] == "irqoff")
    if open_:
        missing.append(f"W_off: {open_} interrupts-off windows have no bound")
    if not holds:
        raise t.Failed("no interrupts-off window has a cost")
    evidence = {k: v for x in holds for k, v in x[1].items()}
    return max(holds, key=lambda x: x[0].cycles)[0], evidence, None


def bounds(a):
    base, plus_i, _ = a.config.partition("+i")
    build = "+i" if plus_i else "plain"
    rows = [r for r in t.read(a.paths, (
        "config", "build", "path", "segment", "endpoint", "lock_class", "entry", "exit",
        "elf", "sha256", "load", "irq"), ("lock_number", "stops", "ways", "rests"))
        if r["config"] == base and r["build"] == build]
    if not rows:
        raise t.Invalid(f"{a.paths} has no path of {a.config}")
    numbers = {}
    for r in rows:
        if r["endpoint"] not in ENDPOINTS + ("rt", "irqoff", "source"):
            raise t.Invalid(f"{a.paths}: endpoint {r['endpoint']}")
        if (r["endpoint"] == "irqoff") != (r["lock_class"] != "-"):
            raise t.Invalid(f"{a.paths}: {r['segment']}: lock_class goes with endpoint irqoff")
        if numbers.setdefault(r["lock_class"], r["lock_number"]) != r["lock_number"]:
            raise t.Invalid(f"{a.paths}: lock class {r['lock_class']} has two numbers")
    m, root = Model(a), os.path.dirname(os.path.abspath(a.paths))
    loads = list(dict.fromkeys(x for r in rows for x in r["load"].split(",")))
    out, trail, bad = [], [], []
    unlisted = unlisted_windows(m, rows, root)
    rows = [r for r in rows if not r["entry"].startswith("inside:")]
    for load in loads:
        found, gaps, failed, cuts = price(
            m, [r for r in rows if load in r["load"].split(",")], load, root)
        for key in found:
            if key[1] == "irqoff" and unlisted:
                gaps[key] += [f"{unlisted} windows of the kernel have no row"] * unlisted
        if unlisted:  # so the longest of them is not known either
            for r in rows:
                if r["entry"] == LONGEST:
                    gaps[r["path"], r["endpoint"], r["lock_class"]].append(
                        f"W_off: {unlisted} windows of the kernel have no row")
        hashes = collections.defaultdict(set)  # also of what is open or has no cost
        for r in rows:
            if load in r["load"].split(",") and r["sha256"] != "-":
                hashes[r["path"], r["endpoint"], r["lock_class"]].add(r["sha256"])
        named, rests, lost = {}, {}, {}
        for key, segs in found.items():
            for s, (c, evidence, _) in segs.items():
                named[s] = largest((named.get(s), c))
                rests.setdefault(s, {}).update(evidence)
        for why in failed.values():
            lost.update({x.partition(":")[0].split()[1]: x for x in why})
        params = m.of_load(load)
        horizon = t.exact(params.get("horizon"), f"params: horizon for {load}")
        sources = sources_of(params, named, lost, load, m.of_load(load, "evidence_id"))
        for (path, end, lock), segs in found.items():
            if end == "source":
                continue
            before = ENDPOINTS[:ENDPOINTS.index(end)] if end in ENDPOINTS else ()
            segs, keys = dict(segs), [(path, e, "-") for e in before] + [(path, end, lock)]
            for e, key in zip(before, keys, strict=False):  # it belongs to this one, too
                if key not in found:
                    raise t.Invalid(f"{a.paths}: {path} has {end} and no {e}")
                for s, got in found[key].items():
                    if s in segs:
                        raise t.Invalid(f"{a.paths}: {path} has segment {s} twice")
                    segs[s] = got
            missing = [x for k in keys for x in gaps.get(k, ())]
            why = [x for k in keys for x in failed.get(k, ())]
            mine = [s for s in sources if end in s["delays"] or f"{path}:{end}" in s["delays"]]
            why += [s["fail"] for s in mine if s["fail"]]
            row = dict(config=base, build=build, profile="bounded", load=load, path=path,
                       lock_class=lock, lock_number=numbers[lock], unit="cycle",
                       open=len(missing), model=m.shape.name if m.shape else "pessimistic",
                       elf_sha256=",".join(sorted(set().union(*(hashes[k] for k in keys)))) or "-")
            what = f"{load} {path} {end}" + (f" {lock}" if lock != "-" else "")
            total = ZERO
            for c, _, _ in segs.values():
                total = plus(total, c)
            r = None
            if not why:
                try:
                    # A timer set before may come, and the measured interrupt is a cut, too.
                    cut = m.events(cuts[end == "irqoff"])
                    total = plus(plus(total, m.events({"mtrap": 1})), cut, 2)
                    r, steps = interference(total.cycles, [
                        {**s, "cost": s["cost"] + cut.cycles} for s in mine], horizon, what)
                except t.Failed as e:
                    why = [str(e)]
            if why:
                bad.append(f"{what}: {brief(why)}")
                out.append(dict(row, endpoint=end + NONE, bound="NA", interference="NA",
                                reason=" ".join(brief(why).split())))
                continue
            end += PART if missing else ""
            trail += [dict(config=base, build=build, load=load, path=path, endpoint=end,
                           lock_class=lock, step=n, cycles=x) for n, x in enumerate(steps)]
            # A row is its key and what it says: a source can use another row for the
            # same address, as paths may differ.
            evidence = {}
            for _, e, _ in segs.values():
                evidence.update({(k, x): x for k, x in e.items()})
            for s in mine:  # the cost of an interrupt rests on its rows, too
                for e in (s["evidence"], *(rests[x] for x in s["rows"])):
                    evidence.update({(k, x): x for k, x in e.items()})
            kinds = collections.Counter(x for x, _ in evidence.values())
            ids = collections.Counter(i for _, x in evidence.values() for i in x.split(","))
            out.append(dict(
                row, endpoint=end, bound=math.ceil(r), interference=r - total.cycles,
                terms=";".join(f"{s}={t.show(c.cycles)}" for s, (c, _, _) in segs.items()),
                counts=";".join(f"{k}={n}" for k, n in sorted(total.counts.items())),
                proven=kinds["Proven"], checked=kinds["Checked (bounded)"],
                asserted=kinds["Asserted"],
                assumptions=",".join(f"{x}={n}" for x, n in sorted(ids.items())) or "-",
                reason=brief(" ".join(x.split()) for x in missing) or "-",
                block_costs=",".join(sorted(k for k in total.counts if m.costs.has(k) and
                                            m.costs.rows[k]["sample"] == "block")) or "-"))
    t.write(a.out, OUT, out)
    if a.interference:
        t.write(a.interference, ("config", "build", "load", "path", "endpoint", "lock_class",
                                 "step", "cycles"), trail)
    if m.shape:
        for x in m.shape.lost:
            print(f"ipath: {x}")
    if bad:
        whole = sum(not r["endpoint"].endswith((PART, NONE)) for r in out)
        raise t.Failed(f"{len(bad)} without a cost, {whole} bounds and "
                       f"{len(out) - whole - len(bad)} parts are in {a.out}: " + "; ".join(bad))
    return out


# Costs that make the parts of a sum visible in its digits.
TEST_COSTS = {"alu": 1, "load": 1, "store": 1, "branch": 1, "mul": 1, "miss": 100, "wb": 10,
              "walk": 10000, "mtrap": 0}


# (fixture, exit, rows of the tables, what it is refused with or its counts). The
# counts were made by hand from the sources.
ROW, CUT = ("loops", "turn", "turns"), ("excluded", "fork", "turn")
MID = ("loops", "mid", "turns", "region")
TOP = ("loops", "top", "5", "region")
CAP = ("loops", "cap", "51", "total")
LEVELS = [("loops", "queue", "2"), ("loops", "slot", "4"), ("loops", "timer", "50")]
TESTS = (
    ("bounded-loop", "ret", [ROW], {"alu": 17, "branch": 9, "walk": 26, "miss": 26}),
    ("cold-page", "ret", [], {"load": 1, "walk": 5, "miss": 5, "wb": 1}),
    ("eleven-pages", "ret", [("loops", "turn", "3 * 11 - 1")], {"load": 33}),
    ("indirect-call", "ret", [], "indirect jump without a target set"),
    ("unbounded-loop", "ret", [], "a cycle without a bound"),
    ("no-return", "ret", [], {"branch": 3, "walk": 3}),
    ("may-return", "ret", [], "a cycle without a bound"),
    ("callee-off-path", "out", [], {"branch": 1, "alu": 1, "walk": 2}),
    ("callee-on-path", "out", [], "recursion"),
    ("callee-off-path", "after:out", [], {"branch": 2, "alu": 1, "walk": 3}),
    # the walk of 3 queues with 5 slots looks at 51 timers in each, but 51 fire in all
    ("cap-all-levels", "ret", [CAP, *LEVELS], {"mul": 51, "load": 15 + 15 * 51 + 3}),
    ("cap-all-levels", "ret", [("loops", "cap", "9", "total"), *LEVELS], {"mul": 9}),
    ("cap-all-levels", "ret", LEVELS, {"mul": 15 * 50}),
    ("cap-inner-level", "ret", [CAP, *LEVELS], "neither side leaves every loop"),
    ("cap-reset", "ret", [CAP, *LEVELS], "another value inside the loops"),
    ("cap-around", "ret", [CAP, *LEVELS], "a way around the increment"),
    # the call of fire at most 3 times, wherever the loops take it
    ("cap-inner-level", "ret", [("loops", "call", "3", "count"), *LEVELS], {"mul": 3}),
    # one walk of 7 with two headers: 8 looks, not 8 * 8; a row apart is charged apart
    ("two-headers", "ret", [("loops", "outer", "7"), ("loops", "inner", "7", "within:outer")],
     {"load": 7, "mul": 8}),
    ("two-headers", "ret", [("loops", "outer", "7"), ("loops", "inner", "7")],
     {"load": 7 * 7 + 7 + 7, "mul": 64}),
    ("two-headers", "ret", [("loops", "inner", "7", "within:outer")], "a cycle without a bound"),
    # a header with a bound for the loop and a count for itself
    ("bounded-loop", "ret", [("loops", "turn", "7"), ("loops", "turn", "8", "count")],
     {"alu": 17, "branch": 9, "walk": 26, "miss": 26}),
    # the row for this path goes first, one for another path is not used
    ("bounded-loop", "ret", [("loops", "turn", "0", "loop", "bounded-loop")], {"branch": 2}),
    ("bounded-loop", "ret", [("loops", "turn", "0", "loop", "x")], "a cycle without a bound"),
    ("callee-indirect", "out", [("indirect", "call", "leaf")],
     {"branch": 1, "alu": 1, "walk": 2}),
    ("callee-indirect", "out", [], "indirect jump without a target set"),
    ("callee-indirect", "out", [("indirect", "call", "start")], "recursion"),
    ("excluded-branch", "ret", [CUT], {"alu": 1, "branch": 2, "load": 0}),
    ("excluded-branch", "ret", [], "a cycle without a bound"),
    # the row holds on this path, and on another one only
    ("excluded-branch", "ret", [(*CUT, "x,excluded-branch")], {"alu": 1, "branch": 2, "load": 0}),
    ("excluded-branch", "ret", [(*CUT, "x")], "a cycle without a bound"),
    ("excluded-branch", "ret", [("excluded", "fork", "turn+4")], "no branch to"),
    ("excluded-branch", "ret", [("excluded", "start", "fork")], "no branch to"),
    ("two-entries", "ret", [MID], {"alu": 15, "branch": 10, "walk": 25}),
    ("two-entries", "ret", [], "two entries"),
    ("two-entries", "ret", [("loops", "mid", "turns")], "two entries"),
    # 7 * (mid + low) and 15 * the bnez that is left
    ("two-entries", "ret", [MID, ("loops", "low", "turns", "region")],
     {"alu": 14, "branch": 17, "walk": 31}),
    # without top: left and right, entered at both; then 5 * top, 7 * left, 13 * the rest
    ("two-entries-twice", "ret", [TOP], "two entries inside"),
    ("two-entries-twice", "ret", [TOP, ("loops", "left", "turns", "region")],
     {"alu": 5 + 13, "load": 7, "branch": 4 * 13 + 2}),
    # 7 * mid, 8 * (low, bnez), and 8 visits of the walk with 8 turns each.
    ("two-entries-nested", "ret", [MID, ROW], {"alu": 15, "load": 64, "branch": 74}),
    ("two-entries-nested", "ret", [MID], "a cycle without a bound"),
)


def self_test():
    """The fixtures of tests/host/wcet; one that is not refused needs its counts."""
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
        for name, leave, rows, want in TESTS:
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
                          entry="start", exit=leave, elf=f"{name}.elf", sha256=sha, load="L0")])
            row = dict(elf=f"{name}.elf", evidence_id="T1", status="Asserted")
            t.write(f"{tmp}/loops", ("elf", "address", "bound", "source", "evidence_file",
                                     "evidence_id", "status", "kind", "paths"),
                    [dict(row, address=x[1], bound=x[2], kind=x[3] if len(x) > 3 else "loop",
                          paths=x[4] if len(x) > 4 else "-")
                     for x in rows if x[0] == "loops"])
            t.write(f"{tmp}/indirect", ("elf", "address", "targets", "evidence_id"),
                    [dict(row, address=x[1], targets=x[2]) for x in rows if x[0] == "indirect"])
            t.write(f"{tmp}/excluded", ("elf", "address", "excluded", "source", "evidence_id",
                                        "status", "paths"),
                    [dict(row, address=x[1], excluded=x[2], paths=x[3] if len(x) > 3 else "-")
                     for x in rows if x[0] == "excluded"])
            a = argparse.Namespace(config="R0", cache=None, sites=None, interference=None,
                                   cache_shape=None, cache_model=None, cache_system="R0",
                                   out=f"{tmp}/out", **{k: f"{tmp}/{k}" for k in (
                                       "costs", "params", "indirect", "paths", "loops",
                                       "excluded")})
            try:
                got, why = bounds(a)[0], ""
            except t.Failed as e:
                got, why = None, str(e)
            if isinstance(want, str):
                ok = not got and want in why
            else:
                n = dict(x.split("=") for x in got["counts"].split(";")) if got else {}
                ok = bool(got) and all(int(n.get(k, 0)) == v for k, v in want.items())
                if name == "eleven-pages":  # a walk for each access, not one a page
                    ok = ok and int(n["walk"]) >= 33
                # every row that was needed is counted, under its assumption
                ids = f"T1={len(rows)}" if rows else "-"
                n_status = sum(x[0] != "indirect" for x in rows)  # a target set has none
                ok = ok and (got["asserted"], got["assumptions"]) == (n_status, ids)
                why = why or f"{n} {got['assumptions']}"
            print(("ok   " if ok else "FAIL ") + name +
                  (f" is refused: {want}" if isinstance(want, str) else " has a bound") +
                  ("" if ok else f": {why}"))
            status |= not ok
    return int(status)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    need = ("config", "paths", "loops", "params", "costs", "indirect", "out")
    for x in need + ("cache", "sites", "interference", "excluded", "cache-shape", "cache-model"):
        ap.add_argument(f"--{x}")
    ap.add_argument("--cache-system", default="R0", help="whose lines of --cache-shape count")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    for x in need:
        if getattr(a, x) is None:
            ap.error(f"--{x} is required")
    if (a.cache_shape is None) != (a.cache_model is None):
        ap.error("--cache-shape and --cache-model go together")
    got = bounds(a)
    part = sum(r["endpoint"].endswith(PART) for r in got)
    print(f"ipath: {len(got) - part} bounds, {part} parts that are no bound")
    return 0


if __name__ == "__main__":
    t.run(main)
