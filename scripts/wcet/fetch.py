# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Which instruction fetches can miss the cache or walk the page table (task M).

ipath.py charges every fetch a miss and a walk. This module takes some of them away
under conditions that somebody has to show for the processor. Nothing here says that
they hold for the C906, and data accesses keep a miss, a dirty victim and a walk each:
their addresses are not known, and the page-table walker fills the data cache, too.

What is given:
  --cache-shape  cache.txt of task B (cache-fit.py): line_bytes, and <system>.icache_sets
                 and .icache_ways. `unknown` takes away what needs it.
  --cache-model  property value evidence_id source. A property that is missing or
                 `unknown` takes away what needs it; a value needs an evidence_id, which
                 every bound that uses it carries.
    icache_isolated   yes: only instruction fetches fill the instruction cache. No data
                      access, page-table walk or prefetch does.
    fetch_ahead_lines n: after a conditional branch or a direct jump goes another way than
                      predicted, the wrong fetches lie in the line of the other static
                      successor and the n lines after it.
    fetch_stray_lines n: a return or an indirect jump may fill up to n lines from
                      anywhere, as its prediction can be stale.
    icache_replacement  fifo or lru: each set replaces in the order of the fills (one
                      pointer a set that goes round counts as fifo), or the least
                      recently used line. Nothing else is accepted.
    icache_blocking   yes: no fetch is served before the fill of every earlier one, also of a
                      wrong one, has ended. Without it late fills are charged, see below.
    time_untrapped    yes: reading the CSR `time` does not trap to machine mode. Without it
                      every such read is a cut, see below.
    itlb_keeps_page   yes: a fetch needs no walk when the fetch before it, in program
                      order, was from the same page and hit or filled the translation,
                      also after one wrong path in between. Data accesses do not evict it.

Rule `lines` (line_bytes, isolated, ahead, stray). Between two instructions that follow
each other, the first of which transfers no control, the cache is filled only by wrong
fetches from before that come late. Without one the second hits in every line that the
first was in. An instruction that control can come to in another way is charged a miss.

A late fill. Without icache_blocking the fill of a wrong fetch need not have ended when the
right way goes on, as that can hit meanwhile. So it can evict any one line of its set, also in a function
called or returned to since. A wrong line that is resident where its branch is was counted
in S there, and in the S of every call below. Any other costs what a stray line does: its own
miss, and one more, or up to `ways` more with rule `resident`.

Rule `resident` (the above, sets, ways, replacement). Let S be the lines of one set that
can be fetched between two cuts. If S has no more lines than the set has ways, each line
of S is filled at most once between the cuts, whatever the cache held before:
  fifo: once line x is filled, it leaves only after `ways` more fills of its set. Look at
        the first line filled for a second time, x. Since its first fill there were
        `ways` fills of other lines, all of S and each for the first time, so S has
        ways + 1 lines. This contradicts the premise.
  lru:  x leaves only after `ways` other lines were used since its own last use.
A line that was resident at the start can be evicted and then filled once, which is the
one fill. The argument holds for any stretch of the run, so ipath.py uses it for a whole
segment and again for every call in it (Paths.longest): one miss for each line of S, and
none for a single fetch from it. A set with more lines gives no such promise; its lines
have rule `lines` only. The set of a kernel line follows from its address when virtual and
physical addresses agree in the bits that select it. For a user program nobody knows the
frames, so lines with equal offsets in their pages are counted as one set.

Rule `pages` (itlb_keeps_page, line_bytes, ahead, stray). A fetch is charged a walk where
it can follow a fetch from another page: where a function or a call's rest begins, at the
target of a jump from another page, past the end of a page, and after the translations
change.

A cut is where something else runs: an interrupt, an SBI call, a machine-mode trap. What
it fetches is not known, so all is lost: every line that is resident can be filled once more,
and so can the two lines and the two translations of the instruction that was running.
What a call can fetch is part of what its caller can. So where the lines of a set fit for
some call on the stack, they contain those of every call below it, and no set has more
resident lines than ways, over all calls that are on the stack together. Shape.reload is
this cost for the segment with the most, and ipath.py charges it for every cut.
A stray line can evict one line, which splits the run of its set in two: it costs its own
miss and up to `ways` more. Reading the CSR `time` is a cut, too, unless time_untrapped, as
firmware can have to emulate it. No other instruction on a path may trap to machine mode.

The lines that can be fetched are those of the instructions on a way to the exit, and
behind every branch and direct jump of these the lines of both static successors with
`ahead` more. Each of them is charged, also when only a wrong path gets there.
"""

import collections

import tables as t

PAGE = 4096
DIRECT = {"beq", "bne", "blt", "bge", "bltu", "bgeu", "beqz", "bnez", "jal", "j"}
JUMPS = DIRECT | {"jalr", "jr"}
# After these the next fetch need not follow the one before it.
LEAVES = JUMPS | {"ecall", "ebreak", "sret", "mret", "wfi", "fence.i"}
PROPERTIES = {"icache_isolated": ("yes",), "icache_replacement": ("fifo", "lru"),
              "fetch_ahead_lines": int, "fetch_stray_lines": int, "itlb_keeps_page": ("yes",),
              "icache_blocking": ("yes",), "time_untrapped": ("yes",)}


class Shape:
    """What is known of the fetch path, and which rules follow."""

    def __init__(self, cache, model, system):
        self.values, self.ids, self.lost = {}, {}, []
        for r in t.read(model, ("property", "value", "evidence_id", "source")):
            name, v = r["property"], r["value"]
            if name not in PROPERTIES or name in self.values:
                raise t.Invalid(f"{model}: property {name} is unknown or there twice")
            self.values[name] = None
            if v == "unknown":
                continue
            kind = PROPERTIES[name]
            if (not v.isdecimal()) if kind is int else v not in kind:
                raise t.Invalid(f"{model}: {name} cannot be {v!r}")
            if r["evidence_id"] in ("", "-") or r["source"] in ("", "-"):
                raise t.Invalid(f"{model}: {name} has no evidence_id or no source")
            self.values[name] = int(v) if kind is int else v
            self.ids[name] = r["evidence_id"]
        found = {}
        try:
            with open(cache, encoding="utf-8") as f:
                for n, x in enumerate(f, 1):
                    k, eq, v = x.strip().partition("=")
                    if x.strip() and (not eq or k in found):
                        raise t.Invalid(f"{cache}:{n}: not a new key=value")
                    found[k] = v
        except OSError as e:
            raise t.Invalid(str(e)) from e
        size = {}
        for name, key in (("line", "line_bytes"), ("sets", f"{system}.icache_sets"),
                          ("ways", f"{system}.icache_ways"), ("size", f"{system}.icache_size")):
            v = found.get(key)
            if v is None:
                raise t.Invalid(f"{cache}: no {key}")
            if v != "unknown" and (not v.isdecimal() or int(v) < 1 or int(v) & (int(v) - 1)):
                raise t.Invalid(f"{cache}: {key} is {v!r}, no power of two")
            size[name] = None if v == "unknown" else int(v)
        if None not in size.values() and size["line"] * size["sets"] * size["ways"] != size["size"]:
            raise t.Invalid(f"{cache}: sets, ways and lines do not give the size")
        self.line, self.sets, self.ways = size["line"], size["sets"], size["ways"]
        self.ahead = self.values.get("fetch_ahead_lines")
        self.stray = self.values.get("fetch_stray_lines")
        base = "icache_isolated", "fetch_ahead_lines", "fetch_stray_lines"
        self.lines = self.rule("lines", {"line_bytes": self.line}, *base)
        self.resident = self.lines and self.rule("resident", {
            "icache_sets": self.sets, "icache_ways": self.ways}, *base, "icache_replacement")
        self.pages = self.rule("pages", {"line_bytes": self.line}, "itlb_keeps_page", *base[1:])
        self.evidence = {n: self.ids[n] for n in self.ids if (
            n in base and (self.lines or self.pages and n != base[0])) or
            (n == "icache_replacement" and self.resident) or
            (n == "icache_blocking" and self.lines) or
            (n == "time_untrapped" and (self.lines or self.pages)) or
            (n == "itlb_keeps_page" and self.pages)}
        self.late = self.values.get("icache_blocking") != "yes"
        if self.lines and self.late:
            self.lost.append("late fills are charged: icache_blocking unknown")
        self.time_cuts = self.values.get("time_untrapped") != "yes"
        if self.time_cuts and (self.lines or self.pages):
            self.lost.append("a read of time counts as a trap: time_untrapped unknown")
        self.most = 0  # lines that can be resident at one time, for reload()

    def rule(self, name, sizes, *props):
        lost = [k for k, v in sizes.items() if v is None] + \
            [p for p in props if self.values.get(p) is None]
        if lost:
            self.lost.append(f"rule {name} is not used: {', '.join(lost)} unknown")
        return not lost

    @property
    def name(self):
        return "+".join(x for x in ("lines", "resident", "pages") if getattr(self, x)) or \
            "pessimistic"

    @property
    def foreign(self):
        """What a fill costs that no set S has: its miss, and the lines it can evict."""
        return 1 + (self.ways if self.resident else 1)

    def reload(self):
        """What one cut costs besides the time of what ran."""
        c = collections.Counter()
        if self.lines:
            c["miss"] = self.most + 2
        if self.pages:
            c["walk"] = 2
        return c


class Fetch:
    """The rules for the instructions of one ELF."""

    def __init__(self, elf, shape, targets):
        self.elf, self.shape = elf, shape
        # The ways in by a jump: {address: pages it comes from, None for any}
        self.into = collections.defaultdict(set)
        self.leaders = set(elf.names) | {a for to in targets.values() for a in to}
        for a in self.leaders:
            self.into[a].add(None)
        for a, i in elf.insns.items():
            after = a + i.size
            if i.op in LEAVES:
                self.leaders.add(after)
                if i.op not in DIRECT or i.op == "jal" and i.args[0] != "zero":
                    self.into[after].add(None)
            if i.op in DIRECT:
                to = int(i.args[-1], 16)
                self.leaders.add(to)
                self.into[to].add(None if i.op == "jal" and i.args[0] != "zero" else a // PAGE)
            elif i.op == "jalr":  # the way in is a function's, or that of a cold part
                prev = elf.insns.get(elf.order.get(a))
                if prev and prev.op == "auipc" and prev.args[0] == i.args[-1].partition("(")[2][:-1]:
                    hi = int(prev.args[1], 0)
                    hi -= (hi >> 19) << 20
                    to = (prev.addr + (hi << 12) +
                          int(i.args[-1].partition("(")[0], 0)) & (2 ** 64 - 1)
                    self.leaders.add(to)
                    self.into[to].add(None)
            elif i.op == "sfence.vma" or i.op.startswith("csr") and "satp" in i.args:
                self.into[after].add(None)  # the translations may be gone
        self.known = self.mapped()
        self.near = {}  # {address: the lines that charge() looks for in resident}
        self.resident = frozenset()

    def enter(self, a):
        """A segment begins at a. Is that new?"""
        new = a not in self.leaders or None not in self.into[a]
        self.leaders.add(a)
        self.into[a].add(None)
        return new

    def mapped(self):
        """Do the virtual addresses tell the sets? Only the kernel's own mapping is fixed."""
        s = self.shape
        return bool(s.resident and self.elf.supervisor and self.elf.segments) and all(
            (va - pa) % (s.sets * s.line) == 0 for va, pa, _ in self.elf.segments)

    def span(self, a, size):
        return range(a // self.shape.line, (a + size - 1) // self.shape.line + 1)

    def wrong(self, i):
        """[the lines that a wrong prediction can fetch] for each static way to go wrong."""
        ways = [i.addr + i.size]
        if i.op in DIRECT:
            ways.append(int(i.args[-1], 16))
        return [range(x // self.shape.line, x // self.shape.line + self.shape.ahead + 1)
                for x in ways]

    def footprint(self, addrs):
        """All lines that a run over these instructions can fetch, stray ones apart."""
        out = set()
        for a in addrs:
            i = self.elf.insns[a]
            out.update(self.span(a, i.size))
            if i.op in JUMPS:
                out.update(*self.wrong(i))
        return out

    def sets(self, lines):
        """(how many sets are told apart, {set: how many of the lines it has})"""
        n = self.shape.sets if self.known else min(self.shape.sets, PAGE // self.shape.line)
        return n, collections.Counter(x % n for x in lines)

    def keep(self, lines):
        """Those of the lines whose set is not overbooked."""
        n, sets = self.sets(lines)
        return frozenset(x for x in lines if sets[x % n] <= self.shape.ways)

    def most(self, lines):
        """How many of the lines can be resident at one time."""
        if self.known:
            return sum(min(k, self.shape.ways) for k in self.sets(lines)[1].values())
        return min(len(lines), self.shape.sets * self.shape.ways)

    def key(self, i):
        """What the charge for i depends on: which lines around it are resident."""
        if not self.resident:
            return ()
        if i.addr not in self.near:
            self.near[i.addr] = tuple({*self.span(i.addr, i.size), *(
                x for way in (self.wrong(i) if i.op in JUMPS else ()) for x in way)})
        return tuple(x in self.resident for x in self.near[i.addr])

    def charge(self, i):
        """(misses, walks) for the fetch of i in one execution."""
        s, a = self.shape, i.addr
        prev = self.elf.insns.get(self.elf.order.get(a))
        follows = prev is not None and prev.addr + prev.size == a
        last = prev.addr + prev.size - 1 if follows else -1
        misses = walks = 1
        if s.lines:
            held = self.span(last, 1) if follows and a not in self.leaders else ()
            misses = sum(x not in self.resident and x not in held for x in self.span(a, i.size))
            if i.op in JUMPS:
                misses += (s.foreign if s.late else 1) * max(
                    sum(x not in self.resident for x in way) for way in self.wrong(i))
            if i.op in ("jalr", "jr"):
                misses += s.foreign * s.stray
            if i.op == "fence.i":
                misses += s.most + 2
        if s.pages:
            page = a // PAGE
            away = any(p != page for p in self.into.get(a, ())) or not follows or \
                last // PAGE != page
            walks = away + ((a + i.size - 1) // PAGE != page)
            if i.op in JUMPS:
                walks += any(x * s.line // PAGE != page for way in self.wrong(i) for x in way)
            if i.op in ("jalr", "jr"):
                walks += s.stray
        return misses, walks
