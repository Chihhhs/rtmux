#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Judge the hardware properties of task B from the boot logs of fetch-probe.

usage: fetch-report.py [--prefetch <log>...] [--other <log>...] [--cache <cache.txt>]
                       [--system R0] [--basis <tsv>] <log>...

<log>        fetch-probe, booted with rtmux.noprefetch=1, three boots or more
--prefetch   fetch-probe with the prefetchers on: shows that a prefetch would be seen
--other      any other log of the same image: counter-calib for the clock, a boot with
             -v for pa_init
--basis      property, value, evidence_id and source as in docs/wcet/cache-model.tsv, and a
             fifth column `applies`: what a document says. Only `SG2002` can confirm: the
             document is shown to hold for this chip. `general`, or no such column, is for the
             C906 manual and the openC906 RTL, which support a result and never confirm it.

For each item it prints what the experiment showed and the verdict:
  consistent    no sample speaks against it, and the controls worked. No proof.
  confirmed     consistent, and a basis for this chip claims it, too; or it needs no basis,
                as it is a number that was read or measured
  contradicted  more than 1 % of the samples, or of a claim with no exception any one
  inconclusive  a control failed, too few samples, rare exceptions, several explanations,
                or no basis for this chip
  unsupported   the counters or the kernel can not run the experiment
docs/wcet/hw-properties.md has the reasons. Only a confirmed row is printed in the format
of cache-model.tsv. Nothing is written to a file.

Exit 0: every item is confirmed; 1: one is not; 2: bad input, as a log of QEMU.
"""

import argparse
import binascii
import collections
import csv
import re
import statistics
import sys

STOPPED = 1 << 13 | 1 << 11 | 1 << 10  # PMDM, PMDS, PMDU of mxstatus
IPLD, DPLD = 1 << 8, 1 << 2            # of MHINT
TM = 1 << 1                            # of mcounteren
EVENTS = "2,d,24"                      # what the firmware of task A programs
BOOTS, SAMPLES = 3, 100                # the least of each test
RARE = 0.01
TARGET = "SG2002"
NOTE = """\
# cache.txt was not checked here: its line_bytes is a constant of cache-fit.py, and cache-probe
# chose the instruction lines of a set by physical address only, while the index may be virtual.
# So icache_sets and icache_ways stay unverified, also where the traces agree with them."""
DEPTH = 8                              # lines of straight code, FP_DEPTH
EVICT = 12                             # other lines of the set in front of a trace
CACHE = ("icache_isolated", "icache_replacement", "fetch_ahead_lines", "fetch_stray_lines",
         "itlb_keeps_page", "icache_blocking")
# What the rows of CACHE rest on and cache-model.tsv has no row for.
UNDER = ("line_bytes", "fetch_local")
ITEMS = UNDER + CACHE + ("time_untrapped", "A-LRSC", "A-MTRAP", "cycle_per_time", "pa_blocks")
VALUES = {"icache_replacement": ("fifo", "lru"), "fetch_ahead_lines": None,
          "fetch_stray_lines": None, "line_bytes": ("64",)}
DIRECT = ("cycle_per_time", "pa_blocks")  # need no basis
CLOCK = 39.6, 40.4                     # cycles of a tick of `time`

Row = collections.namedtuple("Row", "cycles imiss dmiss x y probes")


class Bad(Exception):
    pass


class Open(Exception):
    """The experiment can not decide."""


class Log:
    def __init__(self, path, probe=True):
        self.path, self.unsupported, self.colours = path, None, 0
        self.rows, self.traces = collections.defaultdict(list), []
        with open(path, encoding="utf-8", errors="replace") as f:
            self.text = f.read().replace("\r", "")
        if not probe:
            return
        self.unsupported = self.find(r"^fetch-probe: UNSUPPORTED (.*)$")
        if self.unsupported:
            return
        run = self.find(r"^fetch-probe: run reps=\d+ hpm=(\d) instret=(\d) colours=(\d+) only=(\S+)$",
                        None)
        if not run or not self.find(r"^RTMux (fetch-probe: PASS)$"):
            why = self.find(r"^fetch-probe: FAIL (.*)$")
            raise Bad(f"{path}: no fetch-probe PASS" + (f", but FAIL {why}" if why else ""))
        if run[0] != "1" or run[1] != "1":
            raise Bad(f"{path}: a functional test, its figures say nothing of the hardware")
        if run[3] != "-":
            raise Bad(f"{path}: has only {run[3]}")
        self.colours = int(run[2])
        raw = re.findall(r"^fetch-probe: (?:row|trace) .*\n", self.text, re.M)
        end = self.find(r"^fetch-probe: end rows=(\d+) crc=([0-9a-f]{8})$", None)
        if not end or int(end[0]) != len(raw) or \
                int(end[1], 16) != binascii.crc32("".join(raw).encode()):
            raise Bad(f"{path}: rows are missing or changed")
        for r in raw:
            m = re.fullmatch(r"fetch-probe: row test=(\w+) at=[0-9a-f]+ "
                             r"a=(\d+),(\d+),(\d+),(\d+),(\d+) p=([\d:,]*)\n", r)
            if m:
                p = [tuple(map(int, x.split(":"))) for x in m[7].split(",") if x]
                self.rows[m[1]].append(Row(*map(int, m.group(2, 3, 4, 5, 6)), p))
                continue
            m = re.fullmatch(r"fetch-probe: trace lines=(\d) at=[0-9a-f]+ seq=(\d+) "
                             r"miss=([01]+)\n", r)
            if not m or len(m[2]) != len(m[3]):
                raise Bad(f"{path}: not a row: {r[:60]!r}")
            self.traces.append((int(m[1]), m[2], m[3]))

    def find(self, rx, group=1):
        m = re.search(rx, self.text, re.M)
        return m and (m.groups() if group is None else m[group])

    def fields(self, kind):
        return [dict(x.split("=", 1) for x in s.split() if "=" in x)
                for s in re.findall(rf"^fetch-probe: {kind} (.*)$", self.text, re.M)]

    @property
    def sxstatus(self):
        v = self.find(r"^sxstatus=([0-9a-f]+) ")
        return None if v is None else int(v, 16)

    @property
    def mhint(self):
        v = self.find(r"^sxstatus=\w+ clintee=\d mhint=(\w+)$")
        return None if v in (None, "unknown") else int(v, 16)

    @property
    def firmware(self):
        return self.find(r"^(c906: mxstatus=.*)$")


def rate(what, bad, n):
    """A claim that allows no exception, over n samples."""
    if n == 0:
        raise Open(f"{what}: no samples")
    if bad > RARE * n:
        return f"{what}: {bad} of {n}"
    if bad:
        raise Open(f"{what}: {bad} of {n}, too rare to tell from a disturbance")
    return None


def clock_ok(cycles, ticks):
    return ticks > 0 and CLOCK[0] <= cycles / ticks <= CLOCK[1]


class Judge:
    def __init__(self, logs, prefetch, other, cache, system):
        self.logs, self.prefetch, self.other = logs, prefetch, other
        self.ways = None
        if cache:
            with open(cache, encoding="utf-8") as f:
                shape = dict(x.strip().split("=", 1) for x in f if "=" in x)
            v = shape.get(f"{system}.icache_ways")
            if v is None:
                raise Bad(f"{cache}: no {system}.icache_ways")
            self.ways = None if v == "unknown" else int(v)
            if "unknown" not in (v, s := shape.get(f"{system}.icache_sets", "unknown")) and \
                    any(int(s) * 64 > x.colours * 4096 for x in logs if not x.unsupported):
                raise Bad(f"{cache}: a way is larger than the pages that the probe told apart")

    def rows(self, test, logs=None):
        out = []
        for x in self.logs if logs is None else logs:
            if len(x.rows[test]) < SAMPLES:
                raise Open(f"{x.path}: {len(x.rows[test])} samples of {test}, wanted {SAMPLES}")
            out += x.rows[test]
        return out

    def counters(self):
        """Why no count may be trusted, or None."""
        for x in self.logs + self.prefetch:
            if x.sxstatus is None or x.sxstatus & STOPPED:
                return f"{x.path}: a mode does not count, or no sxstatus line"
            if x.firmware is None:
                return f"{x.path}: no line of the firmware with the counter setup"
        return None

    def cache_events(self):
        """The same for event 0x02, from the two controls of each log."""
        for x in self.logs + self.prefetch:
            m = re.search(r"events=(\S+)", x.firmware)
            if not m or m[1] != EVENTS:
                return f"{x.path}: the events read back as {m and m[1]}, not {EVENTS}"
            cold, warm = ([r.probes[0] for r in self.rows(t, [x])] for t in ("cold", "warm"))
            mid = (statistics.median(c for c, _ in cold) + statistics.median(c for c, _ in warm)) / 2
            bad = sum(m == 0 for _, m in cold) + sum(m != 0 for _, m in warm)
            late = sum(c <= mid for c, _ in cold) + sum(c >= mid for c, _ in warm)
            n = len(cold) + len(warm)
            if bad > RARE * n or late > RARE * n:
                return (f"{x.path}: event 0x02 or the time does not tell a miss from a hit "
                        f"({bad} and {late} of {n})")
        return None

    def halves(self):
        """After a jump into the second half of a line: how often the line itself is not there,
        and the next one is, for a line with an even number and for one with an odd number."""
        on = [self.rows(t) for t in ("half_even", "half_odd")]
        return (sum(r.probes[0][1] > 0 for rs in on for r in rs), len(on[0]) + len(on[1]),
                *(sum(r.probes[1][1] == 0 for r in rs) / len(rs) for rs in on))

    def line(self):
        """Every experiment counts in lines of 64 bytes."""
        short, n, even, odd = self.halves()
        if short:
            raise Open(f"the other half of a line is not there in {short} of {n}: "
                       "the line is not shown to have 64 bytes")
        if even > RARE and odd <= RARE:
            raise Open(f"the next line is there after {even:.0%} of the even and {odd:.0%} of "
                       "the odd lines: the line may be longer than 64 bytes")

    # Each returns (None or what contradicts it, the value or `yes`, figures), or raises Open.

    def line_bytes(self):
        _, n, even, odd = self.halves()
        if even or odd:
            raise Open("the next line is there, too, so the length of a line can not be told")
        return None, "64", f"{n} lines: both halves there, the next line not"

    def icache_isolated(self):
        on = [r for t in ("half_even", "half_odd") for r in self.rows(t)]
        bad = rate("the next line was filled, too", sum(r.probes[1][1] == 0 for r in on), len(on))
        data = self.rows("data_line")
        bad = bad or rate("a load filled the line that it read",
                          sum(r.probes[0][1] == 0 for r in data), len(data))
        n = len(on) + len(data)
        for t, least in (("load_sweep", 1800), ("store_sweep", 0)):
            rows = self.rows(t)
            if sum(r.dmiss >= least for r in rows) < 0.99 * len(rows):
                raise Open(f"{t} did not miss the data cache")
            p = [m for r in rows for _, m in r.probes]
            n += len(p)
            bad = bad or rate(f"{t} evicted a line of code", sum(m > 0 for m in p), len(p))
        if bad:
            return bad, None, ""
        if not self.prefetch:
            raise Open("nothing filled a line, but without --prefetch it is not shown that "
                       "the test would see a prefetch")
        ctl = [r for t in ("half_even", "half_odd") for r in self.rows(t, self.prefetch)]
        seen = sum(r.probes[1][1] == 0 for r in ctl)
        if seen < 0.5 * len(ctl):
            raise Open(f"with the prefetcher on only {seen} of {len(ctl)} next lines were "
                       "there, so the test does not see a prefetch")
        return None, "yes", f"{n} lines, none filled or evicted; prefetch seen in {seen} of {len(ctl)}"

    def icache_replacement(self):
        traces = [t for x in self.logs for t in x.traces]
        for x in self.logs:
            if len(x.traces) < SAMPLES:
                raise Open(f"{x.path}: {len(x.traces)} traces")
        # The ways of cache.txt are one more candidate and no fact, see NOTE.
        off = {(p, w): sum(misses(seq, w, p) != got for _, seq, got in traces)
               for w in sorted({1, 2, 4, 8} | {self.ways or 2}) for p in ("fifo", "lru")}
        n = len(traces)
        figures = ", ".join(f"{p} {w}-way {bad}" for (p, w), bad in off.items())
        figures = f"of {n} traces differ: {figures}"
        fits = [k for k, bad in off.items() if bad <= RARE * n]
        if not fits:
            return f"no order fits, {figures}", None, ""
        if len(fits) > 1:
            raise Open("more than one order explains the traces: " +
                       ", ".join(f"{p} {w}-way" for p, w in fits) + f"; {figures}")
        (policy, ways), = fits
        rate(f"{policy} {ways}-way does not explain all, {figures}", off[fits[0]], n)
        if self.ways not in (None, ways):
            raise Open(f"the traces fit {ways} ways and cache.txt has {self.ways}; {figures}")
        return None, policy, f"{ways} ways, {figures}"

    def wrong(self, tests, first, last):
        """{test: resident lines of each sample, as distances}, probes first to last"""
        return {t: [[DEPTH - 1 - k for k, (_, m) in enumerate(r.probes[first:last]) if m == 0]
                    for r in self.rows(t)] for t in tests}

    def fetch_local(self):
        """No branch at another address sends straight code to its own target."""
        n = 0
        for x in ("4k", "8k", "16k", "32k", "64k", "128k", "256k", "512k", "1m"):
            rows = self.rows(f"alias_{x}")
            n += len(rows)
            bad = rate(f"alias_{x}: straight code fetched the target of a branch at another "
                       "address", sum(any(m == 0 for _, m in r.probes) for r in rows), len(rows))
            if bad:
                return f"{bad}. fetch.py does not model that", None, ""
        return None, "yes", f"{n} runs of straight code, no fetch of another branch's target"

    def fetch_ahead_lines(self):
        taken = self.wrong(("taken_0", "taken_60", "taken_0_late", "taken_60_late"), 0, DEPTH)
        behind = self.wrong(("behind_branch", "behind_branch_late", "behind_jump", "behind_jr",
                             "behind_jr_late"), 0, DEPTH - 1)
        bad = self.fetch_local()[0]
        if bad:
            return f"{bad}. No number of lines covers that", None, ""
        # Lines that the fetch unit reached one after the other have no gap.
        for first, tests in ((0, taken), (1, behind)):
            for t, rows in tests.items():
                gaps = sum(sorted(s) != list(range(first, first + len(s))) for s in rows)
                if gaps:
                    raise Open(f"{t}: {gaps} of {len(rows)} samples have a line without the one "
                               "in front of it, which is no fetch ahead")
        seen = {t: sum(0 in s for s in rows) / len(rows) for t, rows in taken.items()}
        if max(seen.values()) < 0.5:
            raise Open("no wrong prediction was provoked: the wrong target was there in at most "
                       f"{max(seen.values()):.0%} of the samples")
        far = {t: max((max(s, default=0) for s in rows)) for t, rows in (taken | behind).items()}
        most = max(far.values())
        figures = "farthest line: " + ", ".join(f"{t} {n}" for t, n in far.items())
        if most == DEPTH - 1:
            raise Open(f"fetched to the end of what is probed; {figures}")
        return None, most, figures

    def fetch_stray_lines(self):
        old = self.wrong(("behind_jr", "behind_jr_late"), DEPTH - 1, 2 * DEPTH - 1)
        # The line of the call itself is there anyway, so it counts as fetched.
        back = self.wrong(("return_60", "return_60_late"), 0, DEPTH - 1)
        most = {t: max(map(len, rows)) for t, rows in old.items()} | \
            {t: 1 + max(map(len, rows)) for t, rows in back.items()}
        figures = "most lines: " + ", ".join(f"{t} {n}" for t, n in most.items())
        if max(most.values()) >= DEPTH:
            raise Open(f"fetched all that is probed; {figures}")
        if not any(s for rows in (*old.values(), *back.values()) for s in rows):
            raise Open("no wrong target was provoked")
        return None, max(most.values()), figures

    def itlb_keeps_page(self):
        base = [r.y for r in self.rows("itlb_0") if r.imiss == 0]
        far = [r for r in self.rows("itlb_other") if r.imiss == 0]
        if len(base) < SAMPLES or len(far) < SAMPLES:
            raise Open("the code of the test was not in the cache")
        limit = max(base) + 2  # the C906 manual has 3 cycles as the least for a refill
        if max(base) > 2 * statistics.median(base):
            raise Open(f"the jump takes {min(base)} to {max(base)} cycles without any load")
        seen = sum(r.x > 0 and r.y > limit for r in far)
        if seen < 0.9 * len(far):
            raise Open(f"a walk is seen in only {seen} of {len(far)} jumps to another page")
        n = bad = 0
        for t in ("itlb_1", "itlb_16", "itlb_2048", "itlb_wrong_64", "itlb_wrong_2048"):
            rows = [r for r in self.rows(t) if r.imiss == 0]
            if len(rows) < SAMPLES:
                raise Open(f"{t}: {len(rows)} samples with the code in the cache")
            n += len(rows)
            bad += sum(r.x > 0 or r.y > limit for r in rows)
        bad = rate(f"a jump in the page took more than {limit} cycles or a walk", bad, n)
        return bad, "yes", f"{n} jumps of at most {limit} cycles; a walk was seen in {seen} " \
            f"of {len(far)} jumps to another page"

    def icache_blocking(self):
        cold, warm = ([r.probes[0][0] for r in self.rows(t)] for t in ("cold", "warm"))
        fill = statistics.median(cold) - statistics.median(warm)
        n = fast = unclear = 0
        for t in ("taken_0", "taken_60"):
            hot = statistics.median(r.y for r in self.rows(f"{t}_hot"))
            rows = self.rows(t)
            filled = [r.y - hot for r in rows if r.probes[DEPTH - 1][1] == 0]
            if len(filled) < 0.5 * len(rows):
                raise Open(f"{t}: only {len(filled)} of {len(rows)} samples have a wrong fill")
            n += len(filled)
            fast += sum(d < fill / 4 for d in filled)
            unclear += sum(fill / 4 <= d < fill / 2 for d in filled)
        bad = rate("the right way did not wait for the wrong fill", fast, n)
        if not bad and unclear:
            raise Open(f"{unclear} of {n} samples waited for less than half of a fill")
        return bad, "yes", f"{n} wrong fills of about {fill:.0f} cycles, all waited for"

    def time_untrapped(self):
        reads = 0
        for x in self.logs:
            got = {r["name"]: {k: int(v) for k, v in r.items() if k != "name"}
                   for r in x.fields("csr")}
            if set(got) != {"cycle", "time"}:
                raise Open(f"{x.path}: no reads of time and cycle")
            setup = dict(re.findall(r"(\w+)=([0-9a-f]+)\b", x.firmware))
            if int(setup["mxstatus"], 16) & STOPPED or int(setup["mcountinhibit"], 16) & 5:
                raise Open(f"{x.path}: the firmware left a mode or instret uncounted")
            for name, r in got.items():
                # Cycles that no mode counted would be missing against the clock of `time`.
                if not clock_ok(r["cycle"], r["time"]):
                    raise Open(f"{x.path}: {r['cycle']} cycles in {r['time']} ticks around the "
                               f"reads of {name}: a mode may not count")
            bad = got["cycle"]
            if bad["alone"] or bad["less"] or not bad["exact"]:
                raise Open(f"{x.path}: the control, reads of cycle, is not exact")
            r = got["time"]
            if not r["exact"] and r["more"] == r["reads"]:
                return f"{x.path}: every read of time retired more instructions: it traps", \
                    None, ""
            if r["alone"] or r["less"] or not r["exact"]:
                raise Open(f"{x.path}: {r['alone']} reads of time retired more and {r['less']} "
                           f"less instructions, and no interrupt of the kernel explains it")
            if not int(setup["mcounteren"], 16) & TM:
                raise Open(f"{x.path}: mcounteren.TM is clear, and yet no read trapped")
            reads += r["exact"]
        return None, "yes", f"{reads} reads retired no other instruction, each of the others " \
            f"had an interrupt; mcounteren.TM is set; median {got['time']['median']} cycles, of " \
            f"cycle {got['cycle']['median']}"

    def lrsc(self):
        rows = [r for x in self.logs for r in x.fields("lrsc")]
        if len(rows) != 4 * len(self.logs) or any(int(r["pairs"]) == 0 for r in rows):
            raise Open("no pairs of a width or a state of the line")
        pairs, failed = (sum(int(r[k]) for r in rows) for k in ("pairs", "failed"))
        if failed:
            return f"{failed} of {pairs} SC failed without an interrupt", None, ""
        return None, "yes", f"{pairs} pairs, none failed; interrupts were on"

    def mtrap(self):
        rows = [r for x in self.logs for r in x.fields("window")]
        if len(rows) != len(self.logs):
            raise Open("no windows")
        # Two instructions a turn and the second read of instret.
        if any(r["overhead"] != "1" or int(r["clean"]) == 0 for r in rows):
            raise Open("instret is not exact over an undisturbed window")
        n, timer, alone = (sum(int(r[k]) for r in rows) for k in ("windows", "timer", "alone"))
        if alone:
            return f"{alone} of {n} windows had more instructions and no interrupt of the " \
                "kernel", None, ""
        if not timer:
            raise Open("no window had a timer interrupt, so it is not shown that one is seen")
        return None, "yes", f"{n} windows, {timer} with a timer interrupt, none with anything else"

    def cycle_per_time(self):
        got = [(int(a), int(b)) for x in self.other for a, b in re.findall(
            r"^counter-calib: ratio cycle=(\d+) time=(\d+)$", x.text, re.M)]
        if not got or min(b for _, b in got) < 250000000:
            raise Open("no counter-calib log with a ratio over 10 s")
        r = [a / b for a, b in got]
        figures = f"{min(r):.4f} to {max(r):.4f} in {len(r)} boots"
        bad = None if all(clock_ok(a, b) for a, b in got) else f"{figures}, not 39.6 to 40.4"
        return bad, f"{statistics.median(r):.4f}", figures

    def pa_blocks(self):
        got = [int(n) for x in self.logs + self.prefetch + self.other
               for n in re.findall(r"^.*pa_init: (\d+) sysram blocks$", x.text, re.M)]
        if not got:
            raise Open("no pa_init line: boot with -v")
        if len(set(got)) > 1:
            raise Open(f"differs between the boots: {sorted(set(got))}")
        return None, got[0], f"{len(got)} boots"

    def experiment(self, item):
        """(experiment, value, text)"""
        stuck = next((x for x in self.logs + self.prefetch if x.unsupported), None)
        if stuck and item not in ("cycle_per_time", "pa_blocks"):
            return "unsupported", None, f"{stuck.path}: {stuck.unsupported}"
        try:
            if item in UNDER + CACHE:
                # First that the instruments work, or all that follows is noise.
                why = self.counters() or self.cache_events()
                if why:
                    return "unsupported", None, why
                for x in self.logs:
                    if x.mhint is None or x.mhint & (IPLD | DPLD):
                        raise Open(f"{x.path}: the prefetchers are on, or no mhint line")
                for x in self.prefetch:
                    if x.mhint is None or not x.mhint & IPLD:
                        raise Open(f"{x.path}: --prefetch, but the instruction prefetcher is off")
                self.line()
            elif item not in ("cycle_per_time", "pa_blocks"):
                why = self.counters()
                if why:
                    return "unsupported", None, why
            if len(self.logs) < BOOTS:
                raise Open(f"{len(self.logs)} boots, wanted {BOOTS}")
            bad, value, text = getattr(self, {"A-LRSC": "lrsc", "A-MTRAP": "mtrap"}.get(
                item, item))()
        except Open as e:
            return "inconclusive", None, str(e)
        except KeyError as e:
            return "inconclusive", None, f"a log has no field {e}"
        return ("contradicted", None, bad) if bad else ("consistent", value, text)


def misses(seq, ways, policy):
    """The misses of a trace in a set that holds other lines."""
    lines, out = [None] * ways, ""
    for x in seq:
        hit = x in lines
        out += "0" if hit else "1"
        if hit and policy == "lru":
            lines.remove(x)
            lines.append(x)
        elif not hit:
            lines = lines[1:] + [x]
    return out


def read_basis(path):
    out = {}
    if path is None:
        return out
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader((x for x in f if not x.startswith("#")), delimiter="\t"):
            name, v = r.get("property"), r.get("value")
            if name not in ITEMS or name in out or name in DIRECT and v != "unknown":
                raise Bad(f"{path}: {name} is not known here, there twice, or needs no basis")
            if v == "unknown":
                continue
            want = VALUES.get(name, ("yes",))
            if not v or (v not in want if want else not v.isdecimal()):
                raise Bad(f"{path}: {name} can not be {v!r}")
            if r["evidence_id"] in (None, "", "-") or r["source"] in (None, "", "-"):
                raise Bad(f"{path}: {name} has no evidence_id or no source")
            applies = r.get("applies") or "general"
            if applies not in ("general", TARGET):
                raise Bad(f"{path}: {name}: applies is {applies!r}, not general or {TARGET}")
            if applies == TARGET and re.search(r"\brtl\b|open-?c906", r["source"], re.I):
                raise Bad(f"{path}: {name}: openC906 is not shown to be this chip")
            out[name] = v, r["evidence_id"], r["source"], applies == TARGET
    return out


def verdict(item, experiment, value, text, basis, local):
    if experiment != "consistent":
        return experiment, text
    if item in DIRECT:
        return "confirmed", text
    count = VALUES.get(item, "") is None
    least = f"the value is at least {value}; " if count else ""
    if item not in basis:
        return "inconclusive", f"no counterexample: {text}; {least}needs a basis"
    claimed, ident, _, target = basis[item]
    differs = value > int(claimed) if count else claimed != value
    if not target:
        return "inconclusive", f"no counterexample: {text}; {least}{ident} says {claimed}" + \
            (", which differs," if differs else "") + " and is not shown to hold for this chip"
    if differs:
        return "contradicted", f"{ident} says {claimed}, seen {value}: {text}"
    if item == "fetch_ahead_lines" and local != "confirmed":
        return "inconclusive", f"{text}; {ident} bounds the lines behind a static successor, " \
            f"but fetch_local is {local}: a fetch from elsewhere is not excluded"
    return "confirmed", f"{text}; {ident}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--prefetch", nargs="+", default=[], action="extend")
    ap.add_argument("--other", nargs="+", default=[], action="extend")
    ap.add_argument("--cache")
    ap.add_argument("--system", default="R0")
    ap.add_argument("--basis")
    args = ap.parse_args()
    try:
        logs, prefetch = ([Log(p) for p in ps] for ps in (args.logs, args.prefetch))
        other = [Log(p, probe=False) for p in args.other]
        images = {x.find(r"^image: (config=\S+ build=\S+)") for x in logs + prefetch + other}
        if len(images) != 1 or None in images:
            raise Bad(f"logs of {len(images)} images, or without an image line")
        firmware = {x.firmware for x in logs + prefetch}
        if len(firmware) != 1:
            raise Bad("logs of several firmware setups")
        basis = read_basis(args.basis)
        judge = Judge(logs, prefetch, other, args.cache, args.system)
    except (Bad, OSError, ValueError, csv.Error) as e:
        print(f"fetch-report: {e}", file=sys.stderr)
        return 2
    print(f"# image: {images.pop()}")
    print(f"# firmware: {firmware.pop()}")
    print("# this holds for this image, this firmware and the chip that was measured")
    if args.cache:
        print(NOTE)
    print("item", "experiment", "value", "verdict", "why", sep="\t")
    result, rows = {}, []
    for item in ITEMS:
        experiment, value, text = judge.experiment(item)
        result[item], why = verdict(item, experiment, value, text, basis, result.get("fetch_local"))
        print(item, experiment, "-" if value is None else value, result[item], why, sep="\t")
        if result[item] == "confirmed" and item in CACHE + ("time_untrapped",):
            rows.append((item, *basis[item][:3]))
    if rows:
        print("# confirmed rows for docs/wcet/cache-model.tsv; a person has to enter them")
        for r in rows:
            print(*r, sep="\t")
    return 0 if set(result.values()) == {"confirmed"} else 1


if __name__ == "__main__":
    sys.exit(main())
