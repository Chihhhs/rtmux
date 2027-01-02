#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test fetch-report.py on logs of made-up processors, in the format of fetch-probe.c."""

import binascii
import os
import random
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = f"{HERE}/../../tests/userland/rt-latency/fetch-probe.c"
N = 120
FILL = 60
failed = 0


def ck(name, ok, detail=""):
    global failed
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        failed = 1
        print(str(detail)[-2500:])


def trace(rnd, core, n):
    """Random jumps to n lines of one set, and what core["ways"] and ["policy"] miss."""
    seq, got, held = "", "", ["x"] * core["ways"]
    for _ in range(64):
        x = str(rnd.randrange(n))
        seq += x
        got += str(int(x not in held))
        if x in held and core["policy"] == "lru":
            held.remove(x)
            held.append(x)
        elif x not in held and core["policy"] == "random":
            held[rnd.randrange(len(held))] = x
        elif x not in held:
            held = held[1:] + [x]
    return f"fetch-probe: trace lines={n} at=8000 seq={seq} miss={got}"


CORE = {"ways": 2, "policy": "fifo", "ahead": 1, "stray": 2, "fill": FILL, "prefetch": False,
        "alias": 0, "blocking": 1, "walks": 0, "walk_seen": 1, "evicted": 0, "data_fills": 0,
        "provoked": 1, "event": True, "line": 64, "gap": 0}


def rows(rnd, core):
    """The rows of every test. A number between 0 and 1 is how often a thing happens."""
    some = lambda p: int(rnd.random() < p)
    hit, miss = "10:0", f"{10 + core['fill']}:1"
    if not core["event"]:
        hit = miss

    def put(test, probes, d=0, x=0, y=0):
        out.append(f"fetch-probe: row test={test} at=8000 a=10,0,{d},{x},{y} p=" +
                   ",".join(probes))

    def lines(there, first):  # from the last line down to the first
        return [hit if k in there else miss for k in range(7, first - 1, -1)]

    out = []
    for _ in range(N):
        put("cold", [miss])
        put("warm", [hit])
        for t in ("half_even", "half_odd"):
            put(t, [hit if core["line"] >= 64 else miss, hit if core["prefetch"] or
                    core["line"] == 128 and t == "half_even" else miss])
        put("data_line", [hit if some(core["data_fills"]) else miss])
        for t in ("load_sweep", "store_sweep"):
            put(t, [miss if some(core["evicted"]) else hit for _ in range(4)], d=2040)
        for t in ("taken_0", "taken_60", "taken_0_late", "taken_60_late"):
            there = range(core["ahead"] + 1) if some(core["provoked"]) else ()
            if there and some(core["gap"]):
                there = (0, 5)
            wait = core["fill"] - 5 if there and some(core["blocking"]) else 0
            put(t, lines(there, 0), y=12 + wait)
            if not t.endswith("late"):
                put(f"{t}_hot", [hit] * 8, y=12)
        for t in ("behind_branch", "behind_branch_late", "behind_jump"):
            put(t, lines(range(core["ahead"] + 1), 1))
        for t in ("behind_jr", "behind_jr_late"):
            put(t, lines(range(core["ahead"] + 1), 1) + lines(range(core["stray"]), 0))
        for t in ("return_60", "return_60_late"):
            put(t, lines(range(core["stray"]), 1))
        for t in ("4k", "8k", "16k", "32k", "64k", "128k", "256k", "512k", "1m"):
            put(f"alias_{t}", lines((0,) if t == "64k" and some(core["alias"]) else (), 0) +
                [miss] * 8)
        put("itlb_0", [], y=5)
        for t in ("itlb_1", "itlb_16", "itlb_2048", "itlb_wrong_64", "itlb_wrong_2048"):
            w = some(core["walks"])
            put(t, [], x=w, y=90 if w else 5)
        w = some(core["walk_seen"])
        put("itlb_other", [], x=3 * w, y=90 if w else 5)
    return out + [trace(rnd, core, n) for n in range(2, 7) for _ in range(40)]


def log(seed=1, mhint="0", sxstatus="0", events="2,d,24", time=(19995, 5, 0), cycle_alone=0, missing=0,
        failed_sc=0, alone=0,
        timer=900, hpm=1, only="-", build="b1", overhead=1, fw="3f", blocks=1, drop=None, edit=None, **core):
    exact, more, time_alone = time
    body = [x for x in rows(random.Random(seed), CORE | core) if f"test={drop} " not in x]
    crc = binascii.crc32("".join(x + "\n" for x in body).encode())
    if edit:
        body[7] = body[7].replace("10", "11", 1)
    end = []
    if blocks:
        end = [f"pa_init: {blocks} sysram blocks"]
    return "\n".join([
        "# run.sh config=R0+i mode=fetch-probe",
        f"c906: mxstatus=20000 mcounteren={fw} mcountinhibit=0 events={events}", *end,
        f"sxstatus={sxstatus} clintee=1 mhint={mhint}", f"image: config=R0+i build={build}",
        "RTMux fetch-probe: BEGIN",
        f"fetch-probe: run reps={N} hpm={hpm} instret=1 colours=16 only={only}",
        f"fetch-probe: csr name=cycle reads=20000 exact=19990 more=10 less=0 alone={cycle_alone} "
        "cycle=4000000 time=100000 min=3 median=3 max=9",
        f"fetch-probe: csr name=time reads=20000 exact={exact} more={more} "
        f"less={20000 - exact - more} alone={time_alone} cycle={4000000 - missing} time=100000 "
        "min=3 median=4 max=9",
        *(f"fetch-probe: lrsc line={s} width={w} pairs=1000 failed={failed_sc} interrupted_runs=3"
          for s in ("hot", "cold") for w in "dw"),
        f"fetch-probe: window turns=50000 overhead={overhead} windows=10000 "
        f"clean={10000 - timer - alone} "
        f"timer={timer} alone={alone} cycle=1000000000",
        *body, f"fetch-probe: end rows={len(body)} crc={crc:08x}", "RTMux fetch-probe: PASS", ""])


def counter(cycle=10000000000, build="b1"):
    return (f"image: config=R0+i build={build}\ncounter-calib: ratio cycle={cycle} "
            "time=250000000\nRTMux counter-calib: PASS\n")


BASIS = {"line_bytes": "64", "fetch_local": "yes", "time_untrapped": "yes",
         "icache_isolated": "yes", "icache_replacement": "fifo", "fetch_ahead_lines": "1",
         "fetch_stray_lines": "2", "itlb_keeps_page": "yes", "icache_blocking": "yes",
         "A-LRSC": "yes", "A-MTRAP": "yes"}


def basis(source="a made-up manual", applies="SG2002", **change):
    return "# a comment\nproperty\tvalue\tevidence_id\tsource\tapplies\n" + "".join(
        f"{k}\t{v}\tE-{k}\t{source}\t{applies}\n" for k, v in (BASIS | change).items())


def main():
    with tempfile.TemporaryDirectory() as d:
        def report(logs, prefetch=(), other=(), **files):
            args = []
            for option, texts in ((None, logs), ("--prefetch", prefetch), ("--other", other)):
                names = []
                for i, text in enumerate(texts):
                    names.append(f"{d}/{option}{i}.log")
                    with open(names[-1], "w", encoding="utf-8") as f:
                        f.write(text)
                args += names if option is None else [option, *names] if names else []
            for k, text in files.items():
                with open(f"{d}/{k}", "w", encoding="utf-8") as f:
                    f.write(text)
                args += [f"--{k}", f"{d}/{k}"]
            r = subprocess.run([sys.executable, f"{HERE}/fetch-report.py", *args],
                               capture_output=True, text=True, check=False)
            got = {x[0]: (x[1], x[2], x[3], x[4]) for x in
                   (y.split("\t") for y in r.stdout.split("\n")) if len(x) == 5}
            return r.returncode, got, r.stdout + r.stderr

        def boots(**kw):
            return [log(seed=i, **kw) for i in range(3)]

        with open(SOURCE, encoding="utf-8") as f:
            want = set(re.findall(r'^    \{"(\w+)", t_', f.read(), re.M))
        have = {x.split("test=")[1].split()[0] for x in rows(random.Random(1), CORE) if "test=" in x}
        ck("the made-up logs have the tests of the fixture", want == have, want ^ have)

        on = [log(seed=9, mhint="104", prefetch=True)]
        good = {"prefetch": on, "other": [counter()]}
        rc, got, out = report(boots(), **good, basis=basis())
        ck("a processor as the model wants it, and a basis for it: all confirmed, exit 0",
           rc == 0 and {v[2] for k, v in got.items() if k != "item"} == {"confirmed"}, out)
        ck("its rows are those of cache-model.tsv",
           "icache_replacement\tfifo\tE-icache_replacement\ta made-up manual" in out and
           "time_untrapped\tyes\tE-time_untrapped\t" in out and not any(
               f"\n{k}\t{v}\tE-" in out for k, v in (("A-LRSC", "yes"), ("line_bytes", "64"),
                                                     ("fetch_local", "yes"))), out)

        rc, got, out = report(boots(), **good)
        numbers = {"cycle_per_time", "pa_blocks"}
        ck("without a basis only the two numbers are confirmed", rc == 1 and
           {k for k, v in got.items() if v[2] == "confirmed"} == numbers and
           all(v[0] == "consistent" for k, v in got.items() if k != "item"), out)
        ck("and no other row is offered", "icache_isolated\tyes\tE" not in out and
           "the value is at least 1" in out, out)

        four = basis().replace("\tapplies", "").replace("\tSG2002", "")
        for what, text in (("a general manual", basis(applies="general")),
                           ("the RTL", basis("openC906 RTL, aq_ifu_icache.v", "general")),
                           ("a basis without the column applies", four)):
            rc, got, out = report(boots(), **good, basis=text)
            ck(f"{what}: confirms nothing", rc == 1 and
               {k for k, v in got.items() if v[2] == "confirmed"} == numbers and
               "E-icache_replacement says fifo and is not shown to hold" in out and
               "# confirmed rows" not in out, out)
        rc, got, out = report(boots(policy="lru"), **good, basis=basis(applies="general"))
        ck("a general manual that says something else decides nothing", got["icache_replacement"]
           [1:3] == ("lru", "inconclusive") and "says fifo, which differs," in out, out)
        rc, got, out = report(boots(), **good, basis=basis(fetch_local="unknown"))
        ck("a limit of the lines without one for fetches from elsewhere",
           got["fetch_ahead_lines"][2] == "inconclusive" and
           "a fetch from elsewhere is not excluded" in got["fetch_ahead_lines"][3] and
           "\nfetch_ahead_lines\t1\t" not in out, out)

        # (what, arguments of log(), item, experiment). Nothing else may be contradicted.
        for what, kw, item, experiment in (
                ("a prefetcher that the bit does not stop", {"prefetch": True},
                 "icache_isolated", "contradicted"),
                ("loads that fill the cache", {"data_fills": 0.5}, "icache_isolated",
                 "contradicted"),
                ("a sweep that evicts code", {"evicted": 0.1}, "icache_isolated", "contradicted"),
                ("a sweep that hardly ever does", {"evicted": 0.003}, "icache_isolated",
                 "inconclusive"),
                ("a line of 32 bytes", {"line": 32}, "icache_isolated", "inconclusive"),
                ("a line of 32 bytes", {"line": 32}, "line_bytes", "inconclusive"),
                ("a line of 32 bytes", {"line": 32}, "fetch_ahead_lines", "inconclusive"),
                ("a line of 128 bytes", {"line": 128}, "icache_isolated", "inconclusive"),
                ("a line of 128 bytes", {"line": 128}, "line_bytes", "inconclusive"),
                ("a prefetcher that hides the line", {"prefetch": True}, "line_bytes",
                 "inconclusive"),
                ("one way", {"ways": 1}, "icache_replacement", "inconclusive"),
                ("more ways than the traces have lines", {"ways": 8}, "icache_replacement",
                 "inconclusive"),
                ("a far line without the near ones", {"gap": 0.01}, "fetch_ahead_lines",
                 "inconclusive"),
                ("a target of another branch", {"alias": 0.5}, "fetch_local", "contradicted"),
                ("that once in a while", {"alias": 0.005}, "fetch_local", "inconclusive"),
                ("random replacement", {"policy": "random"}, "icache_replacement",
                 "contradicted"),
                ("fetches past the probed lines", {"ahead": 7}, "fetch_ahead_lines",
                 "inconclusive"),
                ("a target of another branch", {"alias": 0.5}, "fetch_ahead_lines",
                 "contradicted"),
                ("that once in a while", {"alias": 0.005}, "fetch_ahead_lines", "inconclusive"),
                ("no wrong prediction", {"provoked": 0.1}, "fetch_ahead_lines", "inconclusive"),
                ("walks in the page", {"walks": 0.1}, "itlb_keeps_page", "contradicted"),
                ("no walk in another page", {"walk_seen": 0.2}, "itlb_keeps_page",
                 "inconclusive"),
                ("hits under a fill", {"blocking": 0.5}, "icache_blocking", "contradicted"),
                ("time that traps", {"time": (0, 20000, 19995)}, "time_untrapped", "contradicted"),
                ("one read in 20000 that nothing explains", {"time": (19994, 6, 1)},
                 "time_untrapped", "inconclusive"),
                ("a read with too few instructions", {"time": (19994, 5, 0)}, "time_untrapped",
                 "inconclusive"),
                ("a control that is not exact", {"cycle_alone": 1}, "time_untrapped",
                 "inconclusive"),
                ("cycles that no mode counted", {"missing": 100000}, "time_untrapped",
                 "inconclusive"),
                ("an SC that failed", {"failed_sc": 1}, "A-LRSC", "contradicted"),
                ("machine mode by itself", {"alone": 1}, "A-MTRAP", "contradicted"),
                ("windows that are not exact", {"alone": 5, "overhead": -35506}, "A-MTRAP",
                 "inconclusive"),
                ("no timer interrupt", {"timer": 0}, "A-MTRAP", "inconclusive")):
            rc, got, out = report(boots(**kw), **good, basis=basis())
            ck(f"{what}: {item} {experiment}", rc == 1 and got[item][0] == experiment and
               got[item][2] == experiment and not any(
                   v[2] == "contradicted" for k, v in got.items() if k != item and
                   {k, item} != {"fetch_local", "fetch_ahead_lines"} and
                   (k, item) != ("icache_isolated", "line_bytes")), out)

        rc, got, out = report(boots(fw="3d"), prefetch=[log(seed=9, mhint="104", prefetch=True,
                                                            fw="3d")], basis=basis())
        ck("mcounteren without TM: time_untrapped inconclusive",
           got["time_untrapped"][2] == "inconclusive" and "TM is clear" in out, out)

        for what, kw in (("an event that does not count", {"event": False}),
                         ("other events", {"events": "3,d,24"}),
                         ("counters that stop in S-mode", {"sxstatus": "800"})):
            bad = [log(seed=9, mhint="104", **{"prefetch": True} | kw)]
            rc, got, out = report(boots(**kw), prefetch=bad, other=[counter()], basis=basis())
            ck(f"{what}: unsupported", rc == 1 and got["icache_blocking"][2] == "unsupported" and
               got["pa_blocks"][2] == "confirmed", out)
        stuck = re.sub(r"fetch-probe: run (.|\n)*", "fetch-probe: UNSUPPORTED no such thing\n"
                       "RTMux fetch-probe: FAIL\n", log())
        rc, got, out = report([stuck] * 3, **good, basis=basis())
        ck("a fixture that can not run: unsupported", rc == 1 and
           got["A-LRSC"][2] == "unsupported" and "no such thing" in out, out)

        rc, got, out = report(boots(mhint="104"), **good, basis=basis())
        ck("prefetchers on: inconclusive", got["icache_blocking"][2] == "inconclusive", out)
        rc, got, out = report(boots(), other=[counter()], basis=basis())
        ck("isolation needs the boot with the prefetcher",
           got["icache_isolated"][2] == "inconclusive" and "--prefetch" in out, out)
        rc, got, out = report(boots(), prefetch=[log(mhint="104")], basis=basis())
        ck("and that it shows", got["icache_isolated"][2] == "inconclusive" and
           "does not see a prefetch" in out, out)
        ck("no counter-calib: the clock is open", got["cycle_per_time"][2] == "inconclusive", out)
        rc, got, out = report(boots()[:2], **good, basis=basis())
        ck("two boots are too few", got["icache_replacement"][2] == "inconclusive", out)
        rc, got, out = report(boots(drop="itlb_16"), **good, basis=basis())
        ck("a test without samples", got["itlb_keeps_page"][2] == "inconclusive", out)
        rc, got, out = report(boots(), prefetch=on, other=[counter(9000000000)], basis=basis())
        ck("another clock", got["cycle_per_time"][2] == "contradicted", out)
        rc, got, out = report([log(blocks=i) for i in (1, 2, 2)], **good)
        ck("pa_init that differs", got["pa_blocks"][2] == "inconclusive", out)
        rc, got, out = report(boots(policy="lru"), **good, basis=basis())
        ck("LRU against a basis of FIFO", got["icache_replacement"] ==
           ("consistent", "lru", "contradicted", got["icache_replacement"][3]), out)
        rc, got, out = report(boots(ahead=3), **good, basis=basis())
        ck("more lines than the basis says", got["fetch_ahead_lines"][1:3] ==
           ("3", "contradicted"), out)
        rc, got, out = report(boots(ahead=0), **good, basis=basis())
        ck("fewer lines than it says", got["fetch_ahead_lines"][2] == "confirmed" and
           "fetch_ahead_lines\t1\t" in out, out)
        four = "line_bytes=64\nR0.icache_ways=4\nR0.icache_sets=128\n"
        rc, got, out = report(boots(), **good, cache=four)
        ck("ways that cache.txt has otherwise", got["icache_replacement"][2] == "inconclusive" and
           "cache.txt has 4" in out and "icache_ways stay unverified" in out, out)
        rc, got, out = report(boots(ways=4), **good, cache=four)
        ck("four ways", got["icache_replacement"][:2] == ("consistent", "fifo"), out)

        rc, got, out = report([log().replace("RTMux fetch-probe: PASS", "fetch-probe: FAIL cold: "
                                             "no samples\nRTMux fetch-probe: FAIL")])
        ck("a run that failed: exit 2 with its reason", rc == 2 and "FAIL cold: no samples" in out,
           out)
        for what, logs, kw in (
                ("a log of QEMU", boots(hpm=0), {}),
                ("a single test", boots(only="cold"), {}),
                ("a changed row", boots(edit=True), {}),
                ("a cut log", [log()[:9000]], {}),
                ("no image line", [re.sub("image: .*", "", log())], {}),
                ("two images", [log(), log(build="b2")], {}),
                ("two firmwares", [log(), log(fw="7")], {}),
                ("RTL as a basis for this chip", boots(), {"basis": basis("RTL: some file")}),
                ("another chip", boots(), {"basis": basis(applies="C910")}),
                ("a basis with a wrong value", boots(),
                 {"basis": basis(icache_replacement="random")}),
                ("ways larger than the probe's pages", boots(),
                 {"cache": four.replace("128", "2048")})):
            rc, got, out = report(logs, **kw)
            ck(f"{what}: exit 2", rc == 2 and not got, out)
    return failed


if __name__ == "__main__":
    sys.exit(main())
