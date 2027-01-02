#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Expand metrics.tsv and run every applicable cell on the board (task I).

A list in a column of metrics.tsv (config, load, variant, test, build) stands for
one key per element, and {test} in the mode for the test. One key is one number
in the report; keys that come from the same boot share a run. <out> gets

  plan.tsv   every key, with its build and the directory of its run
  runs.tsv   one line per finished boot and its status
  <run>/b<n> what run.sh wrote for boot n

Boots are taken in an order shuffled from the seed. Calling it again with the
same arguments goes on where it stopped: a boot that passed is kept, and one that
did not has to be moved away first, since raw data is never overwritten.

--trace boots the traced images, TX+t and TXM+t and for RTMux R<n>+i (which has to
be asked for by that name), for M1 to M5 and M7. The plan then has the density of
--sample-every, and so has the directory of each run. Nothing is summarized: these
logs are for scripts/wcet/decompose.py, and summarize.py refuses them. Another
density needs another --out.

Exit 0: all passed; 1: a boot printed FAIL or summarize.py rejected a key;
2: bad input, or a boot that did not finish.
"""

import argparse
import csv
import io
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
COLUMNS = ("config", "load", "metric", "variant", "test", "mode", "samples",
           "build", "applicable", "reason")
KEY = ("config", "load", "metric", "variant", "test", "build")
PLAN = COLUMNS[:8] + ("profile", "boots", "applicable", "reason", "run")
BOOT_S = 40            # power-on to the start of the mode
# --trace: the keys that are an operation of docs/wcet/operations.tsv. The others
# are counters, or spans inside of these.
TRACED = {("M2", "t3"), ("M3", "late"), ("M4", "round-trip"), ("M5", "pair"), ("M7", "cycles")}
TRACE_METRICS = ("M1", "M2", "M3", "M4", "M5", "M7")
TRACE_OPS = 1024       # rounds that a trace holds, the default of --trace-ops
TRACE_BYTES = 2000     # of records a round, at most
WARMUP = 1000          # rounds of a fixture that are neither kept nor traced
SPIN_INTERRUPTS = 60000     # M7: 60 s of a tick of 1 ms
LINE_RATE = 11520      # bytes a second at 115200 baud
RECORD_BYTES = 20 * 79 / 57


class Bad(Exception):
    pass


def words(s):
    return s.split(",")


def read_table(path):
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f, delimiter="\t")
        if tuple(rd.fieldnames or ()) != COLUMNS:
            raise Bad(f"{path}: the columns are not {' '.join(COLUMNS)}")
        rows = list(rd)
    for n, r in enumerate(rows, 2):
        if None in r or None in r.values() or r["applicable"] not in ("yes", "no"):
            raise Bad(f"{path}:{n}: malformed row")
        if r["applicable"] == "no" and r["reason"] in ("", "-"):
            raise Bad(f"{path}:{n}: an excluded key needs a reason")
    return rows


def fixture_args(r):
    """The arguments of the program behind r's mode."""
    mode, n, load = r["mode"], r["samples"], r["load"] == "L1"
    if mode.startswith("tm-"):
        # The reads lie outside the timed interval.
        return ["--event24"] + (["--outer-acq"] if r["build"] == "+i" else [])
    if mode in ("chan-load", "m2-gpio"):
        a = [f"--samples={n}"]  # M6 shares the run of M2
        if mode == "chan-load":
            path = r["variant"] if r["metric"] == "M2" else r["test"]
            a.append(f"--path={path}")
            if r["load"] == "L2":
                a.append("--depth=256")
    elif mode == "wake-rows":
        return [n, "1000000", "63", "rows"] + (["load"] if load else [])
    elif mode in ("tickless-active", "m7-spin"):
        return []
    elif mode == "cost-calib":
        a = [f"--samples={n}"] + (["--depth=256"] if r["load"] == "L2" else [])
    else:
        a = [f"--samples={n}"]
    return a + (["--load"] if load else [])


def trace_only(k, every):
    """Make k a key of a traced plan: what is not an operation has a reason."""
    thread_x = k["config"].startswith("TX")
    k["sample_every"] = str(every)
    if k["applicable"] != "yes":
        return
    k["build"] = "+t" if thread_x else "+i"
    if k["config"] in ("TX100", "TXnc"):
        reason = "only TX and TXM have trace points"
    elif k["variant"] == "lock":
        reason = "the lock pair is a probe of the kernel, not an operation"
    elif k["variant"] == "acquisitions":
        reason = "a counter, not an operation"
    elif k["metric"] == "M2" and k["load"] == "L2":     # nothing is woken, so no t3
        reason = "" if k["test"] == "t2" else "a span inside of t2"
    elif k["metric"] != "M1" and (k["metric"], k["test"]) not in TRACED:
        reason = "a count" if k["test"] == "count" else "a span inside of the traced operation"
    else:
        reason = ""
    if reason:
        k.update(applicable="no", reason=reason)
    elif k["metric"] not in ("M1", "M7"):
        k["samples"] = str(TRACE_OPS * every)


CALIB_CLASSES = 17     # that cost-calib.c prints records of


def duration(run):
    """Projected seconds of one boot: the timed part, then the records."""
    mode, args = run["mode"], run["args"]
    if run.get("traced"):
        plain = {"mode": mode, "args": [x for x in args if not x.startswith("--sample-every")]}
        return duration(plain) + TRACE_OPS * TRACE_BYTES * 79 / 57 / LINE_RATE
    if mode.startswith("tm-"):
        return BOOT_S + 310
    if mode in ("tickless-active", "m7-spin"):
        return BOOT_S + 60 + 60000 * RECORD_BYTES / LINE_RATE
    if mode == "m6-pmu":
        return BOOT_S + 300
    n = int(args[0].split("=")[-1])
    if mode == "cost-calib":    # a set of records for each cost class
        return BOOT_S + CALIB_CLASSES * n * (50e-6 + RECORD_BYTES / LINE_RATE)
    each = {"chan-load": 120e-6, "m2-gpio": 120e-6, "wake-rows": 1e-3,
            "m3-wake": 1e-3}.get(mode, 50e-6)
    return BOOT_S + n * each + n * RECORD_BYTES / LINE_RATE


def expand(rows, configs, loads, metrics, profile, boots, every=0):
    keys, seen = [], {}
    for r in rows:
        for c in words(r["config"]):
            if c not in configs:
                continue
            for ld in words(r["load"]):
                if ld not in loads or r["metric"] not in metrics:
                    continue
                for v in words(r["variant"]):
                    for t in words(r["test"]):
                        for b in words(r["build"]):
                            k = dict(r, config=c, load=ld, variant=v, test=t, build=b)
                            k["mode"] = k["mode"].replace("{test}", t)
                            keys.append(k)
    covered = {(k["config"], k["load"], k["metric"]) for k in keys}
    for c in configs:
        for ld in loads:
            for m in metrics:
                if (c, ld, m) not in covered:
                    raise Bad(f"metrics.tsv says nothing about {c} {ld} {m}")
    out = []
    for k in keys:
        k.update(profile=profile, boots=str(boots), run="-")
        if k["applicable"] == "yes" and profile == "bounded":
            # The bounds are for the instrumented build with prefetch off.
            if k["config"].startswith("TX"):
                k.update(applicable="no", reason="the bounded profile is an RTMux build")
            else:
                k["build"] = "+i"
        if every:
            trace_only(k, every)
        ident = tuple(k[c] for c in KEY)
        if ident in seen:
            if (every or profile == "bounded") and seen[ident]["applicable"] == k["applicable"]:
                continue  # plain and +i became the same key
            raise Bad(f"metrics.tsv has {' '.join(ident)} twice")
        seen[ident] = k
        out.append(k)
    runs = {}
    for k in out:
        if k["applicable"] != "yes":
            continue
        args = fixture_args(k)
        if every:       # the counters of an M1 run are not asked for
            args = ([] if k["metric"] == "M1" else args) + [f"--sample-every={every}"]
        image = k["config"] + (k["build"] if k["build"] in ("+i", "+t") else "")
        path = next((a[7:] for a in args if a.startswith("--path=")), "")
        name = "/".join((image, k["load"], k["mode"] + (f"-{path}" if path else "") +
                         (f"-every{every}" if every else "")))
        run = runs.setdefault(name, {"name": name, "image": image, "mode": k["mode"],
                                     "args": args, "traced": bool(every)})
        if run["args"] != args:
            raise Bad(f"two keys want different arguments for {name}")
        k["run"] = name
    return out, list(runs.values())


def tsv(keys):
    f = io.StringIO()
    # A plan without traces looks as it did before there were any.
    columns = PLAN + (("sample_every",) if "sample_every" in keys[0] else ())
    w = csv.DictWriter(f, columns, delimiter="\t", lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(keys)
    return f.getvalue()


def span(s):
    return f"{int(s) // 3600}h{int(s) % 3600 // 60:02d}m"


def finished(d):
    """True when run.sh's boots.tsv in d says pass, None when d does not exist."""
    if not os.path.exists(d):
        return None
    try:
        with open(os.path.join(d, "boots.tsv"), newline="") as f:
            rows = list(csv.DictReader(f, delimiter="\t"))
    except OSError:
        rows = []
    return len(rows) == 1 and rows[0]["result"] == "pass"


def trace_lists(a, lists):
    """Check what --trace was given; the density, or 0 without --trace."""
    if not a.trace:
        if a.sample_every is not None:
            raise Bad("--sample-every is for --trace")
        return 0
    every = 1 if a.sample_every is None else a.sample_every
    if not 1 <= every <= 1024:
        raise Bad("--sample-every has to be 1 to 1024")
    configs, _, metrics = lists
    for m in metrics:
        if m not in TRACE_METRICS:
            raise Bad(f"{m} is not traced")
    for i, c in enumerate(configs):
        if c.endswith("+i"):
            configs[i] = c[:-2]
        elif not c.startswith("TX"):
            raise Bad(f"only the +i build of {c} can be traced: --configs {c}+i")
    if "M7" in metrics and WARMUP + (TRACE_OPS + 1) * every > SPIN_INTERRUPTS:
        most = (SPIN_INTERRUPTS - WARMUP) // (TRACE_OPS + 1)
        raise Bad(f"M7 takes {SPIN_INTERRUPTS} interrupts, enough for --sample-every {most}")
    return every


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--configs", required=True)
    ap.add_argument("--loads", default="L0")
    ap.add_argument("--metrics", required=True)
    ap.add_argument("--boots", type=int, default=3)
    ap.add_argument("--seed", type=int, default=20261217)
    ap.add_argument("--profile", choices=("performance", "bounded"), default="performance")
    ap.add_argument("--out", required=True)
    ap.add_argument("--report", default="baseline.md", help="for summarize.py")
    ap.add_argument("--trace", action="store_true", help="record what decompose.py splits (task L)")
    ap.add_argument("--sample-every", type=int, metavar="N",
                    help="trace every Nth round, 1 (default) to 1024")
    ap.add_argument("--dry-run", action="store_true")
    # For the tests.
    ap.add_argument("--table", default=os.path.join(HERE, "metrics.tsv"),
                    help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.boots < 1:
        raise Bad("--boots must be positive")
    lists = [list(dict.fromkeys(words(x))) for x in (a.configs, a.loads, a.metrics)]
    # Its logs are for scripts/wcet/calibrate.py, and summarize.py does not know it.
    if "CALIB" in lists[2] and len(lists[2]) > 1:
        raise Bad("CALIB needs a plan of its own")
    if a.profile == "bounded" and not a.trace:  # which runs the +i build of every configuration
        lists[0] = list(dict.fromkeys(c.removesuffix("+i") for c in lists[0]))
    every = trace_lists(a, lists)
    keys, runs = expand(read_table(a.table), *lists, a.profile, a.boots, every)
    if not keys:
        raise Bad("the plan is empty")
    order = [(r, b) for r in runs for b in range(1, a.boots + 1)]
    random.Random(a.seed).shuffle(order)
    total = sum(duration(r) for r, _ in order)
    excluded = sum(k["applicable"] != "yes" for k in keys)
    print(f"matrix: {len(keys) - excluded} keys in {len(order)} boots, {excluded} "
          f"excluded, about {span(total)}", flush=True)
    if a.dry_run:
        sys.stdout.write(tsv(keys))
        for n, (r, b) in enumerate(order, 1):
            print(f"matrix: {n}: {r['name']}/b{b} {' '.join(r['args'])}")
        return 0

    plan = os.path.join(a.out, "plan.tsv")
    if os.path.exists(plan):
        with open(plan, encoding="utf-8") as f:
            if f.read() != tsv(keys):
                raise Bad(f"{plan} is of another plan; give a new --out")
    elif os.path.isdir(a.out) and os.listdir(a.out):
        raise Bad(f"{a.out} is not empty and has no plan.tsv")
    todo = []
    for r, b in order:
        d = os.path.join(a.out, r["name"], f"b{b}")
        done = finished(d)
        if done is False:
            raise Bad(f"{d} holds a boot that did not pass; move it away to repeat it")
        if done is None:
            todo.append((r, d))
    os.makedirs(a.out, exist_ok=True)
    if not os.path.exists(plan):
        with open(plan, "w", encoding="utf-8") as f:
            f.write(tsv(keys))
    if len(todo) < len(order):
        print(f"matrix: {len(order) - len(todo)} boots are there already")
    worst = 0
    for n, (r, d) in enumerate(todo, 1):
        print(f"matrix: {n}/{len(todo)} {d}", flush=True)
        cmd = [os.environ.get("RUN_SH") or os.path.join(HERE, "run.sh"),
               "--config", r["image"], "--mode", r["mode"],
               "--boots", "1", "--seed", str(a.seed), "--out", d,
               "--timeout", str(int(duration(r) * 2) + 300)]
        for x in r["args"]:
            cmd += ["--fixture-arg", x]
        if a.profile == "bounded":
            cmd += ["--bootarg", "rtmux.noprefetch=1"]
        rc = subprocess.run(cmd, check=False).returncode
        with open(os.path.join(a.out, "runs.tsv"), "a", encoding="utf-8") as f:
            f.write(f"{d}\t{rc}\n")
        worst = max(worst, rc if rc in (0, 1) else 2)
    if worst:
        print("matrix: not every boot passed, so there is no summary", file=sys.stderr)
        return worst
    if every:
        print(f"matrix: the traces are whole boots; now scripts/wcet/decompose.py --input {a.out} "
              "--untraced <the plain runs> --output <table>")
        return 0
    if lists[2] == ["CALIB"]:
        print(f"matrix: now scripts/wcet/calibrate.py --input {a.out} --output <calib.tsv>")
        return 0
    evidence = os.environ.get("EVIDENCE") or os.path.join(
        HERE, "../../docs/evidence/milkv-duo")
    return subprocess.run(
        [sys.executable, os.path.join(HERE, "summarize.py"), "--input", a.out,
         "--output", evidence, "--report", a.report, "--check-matrix"],
        check=False).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Bad, OSError) as e:
        print(f"matrix: {e}", file=sys.stderr)
        sys.exit(2)
