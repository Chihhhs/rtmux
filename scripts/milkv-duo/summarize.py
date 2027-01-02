#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Reduce the raw logs of matrix.sh to one result per key (task I).

usage: summarize.py --input <raw dir> --output <evidence dir> --report <name>
                    [--check-matrix] [--images <dir>]

<raw dir>/plan.tsv names the keys and the run of each. Percentiles are
nearest-rank, index ceil(p*n)-1. Writes to <evidence dir>:

  <name>.tsv, <name>.md    one row per key: the result, or why there is none
  matrix.tsv, bounded.tsv  the results alone, by profile
  irqoff.tsv               M6: every interrupts-off lock class (+i)
  SHA256SUMS               the raw logs and the files above

p50 to p999 are medians over the boots of each boot's figure, min and max are
over everything. Event 0x24 beside an M2 run is in cycles per edge, lock
acquisitions are per Thread-Metric operation. mad_* is median(|x - median|) over
the boots divided by |median|, or undivided where the median is 0 (mad_kind abs).

--check-matrix fails when a key was not measured on the image its build column
names. Exit 0: a result for every applicable key; 1: a run was rejected; 2:
missing or unreadable input.
"""

import argparse
import csv
import hashlib
import importlib.util
import math
import os
import re
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location(
    "decode_samples", os.path.join(HERE, "decode-samples.py"))
ds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ds)

KEY = ("config", "load", "metric", "variant", "test", "build", "profile")
STATS = ("n", "min", "p50", "p99", "p999", "max")
OUT = KEY + ("status", "unit", "boots") + STATS + (
    "boots_p50", "mad_p50", "mad_p50_kind", "boots_p99", "mad_p99", "mad_p99_kind",
    "image", "elf_sha256", "reason")
INTERVAL = 750_000_000  # 30 s of `time` at 25 MHz
FIELD = {"t1": 1, "t2": 2, "t2b": 3, "t3": 4,          # M2
         "late": 4, "round-trip": 4,                   # M3, M4
         ("sem", "get"): 2, ("sem", "pair"): 4,        # M5
         ("lock", "empty"): 1, ("lock", "pair-bare"): 2, ("lock", "pair"): 4}


class Missing(Exception):
    """Input that is not there: exit 2."""


class Rejected(Exception):
    """A run that was made but breaks a rule: exit 1."""


def percentile(ordered, p):
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def spread(xs):
    """(median, absolute deviation, 'rel' or 'abs')"""
    m = statistics.median(xs)
    d = statistics.median(abs(x - m) for x in xs)
    return (m, d / abs(m), "rel") if m else (m, d, "abs")


def ints(pattern, text):
    return [int(x) for x in re.findall(pattern, text, re.M)]


class Boot:
    """What one log holds."""

    def __init__(self, path, mode):
        try:
            self.text = ds.read_text(path)
        except OSError as e:
            raise Missing(str(e)) from e
        self.path = path
        m = re.search(r"^image: config=(\S+) build=(\S+)", self.text, re.M)
        if not m:
            raise Rejected(f"{path}: no image line")
        self.config, self.image = m.groups()
        verdicts = re.findall(rf"^(?:RTMux|ThreadX) {re.escape(mode)}: (BEGIN|PASS|FAIL)\b",
                              self.text, re.M)
        if verdicts != ["BEGIN", "PASS"]:
            raise Rejected(f"{path}: the verdict lines are {verdicts}")
        if re.search(r"^(ERROR|FATAL|CASE \S+ FAIL)", self.text, re.M):
            raise Rejected(f"{path}: an error under a PASS")
        if re.search(r"^TRACE begin ", self.text, re.M):
            raise Rejected(f"{path}: a traced run, whose figures hold the cost of the trace")
        try:
            self.sets = ds.decode(self.text, path)
            for _, rec in self.sets:
                ds.check_sequence(rec, path)
        except ds.Invalid as e:
            raise Rejected(str(e)) from e
        self.text = "\n".join(x for x in self.text.split("\n") if x[:2] != "R ")

    def column(self, metric, field, count):
        sets = [r for h, r in self.sets if h["metric"] == metric]
        if len(sets) != 1:
            raise Rejected(f"{self.path}: {len(sets)} record sets of {metric}")
        rec = sets[0]
        if count is not None and len(rec) != count:
            raise Rejected(f"{self.path}: {len(rec)} records kept, wanted {count}")
        xs = [r[field] for r in rec]
        if metric == "M3":
            return [x - (1 << 32) if x >> 31 else x for x in xs]
        if ds.NONE in xs:
            raise Rejected(f"{self.path}: record {xs.index(ds.NONE)} lacks the span")
        # A counter that went backward leaves a span near 2^32.
        if xs and max(xs) >= 1 << 31:
            raise Rejected(f"{self.path}: a counter went backward at record "
                           f"{xs.index(max(xs))}")
        return xs

    def intervals(self, config, count):
        """Thread-Metric counts, after the checks that make an interval count."""
        totals = ints(r"^Time Period Total: +(\d+)\s*$", self.text)
        spans = ints(r"^interval: time_ticks=(\d+)", self.text)
        if len(totals) != count or len(spans) != count:
            raise Rejected(f"{self.path}: {len(totals)} totals and {len(spans)} "
                           f"intervals, wanted {count}")
        # One timer tick. RTMux rounds a sleep up to the next tick and is woken
        # after that one, so its interval may take a second one.
        tick = 250_000 if config == "TX100" else 25_000 if config[0] == "T" else 50_000
        for i, s in enumerate(spans):
            if abs(s - INTERVAL) > tick:
                raise Rejected(f"{self.path}: interval {i} took {s} time ticks")
        if 0 in totals:
            raise Rejected(f"{self.path}: an interval counted nothing")
        return totals

    def ordered(self):
        """Every M2 record has t1 <= t2 <= t2b <= t3, among the stamps it has."""
        for r in self.sets[0][1]:
            s = [x for x in r[1:] if x != ds.NONE]
            if s != sorted(s):
                raise Rejected(f"{self.path}: the stamps of sample {r[0]} are out of order")


def values(k, b):
    """(unit, the numbers of key k in boot b)"""
    metric, variant, test = k["metric"], k["variant"], k["test"]
    count = None if k["samples"] == "-" else int(k["samples"])
    if metric == "M1":
        return "operations", b.intervals(k["config"], count)
    if variant == "acquisitions":
        ops, acq = b.intervals(k["config"], count), ints(r"^OUTERACQ total=(\d+)", b.text)
        if len(acq) != count:
            raise Rejected(f"{b.path}: {len(acq)} OUTERACQ lines, wanted {count}")
        return "per operation", [x / n for x, n in zip(acq, ops)]
    if variant == "event24":
        if k["mode"].startswith("tm-"):
            b.intervals(k["config"], count)
            xs = ints(r"^EVENT24 metric=M1 total=(\d+)", b.text)
            if len(xs) != count:
                raise Rejected(f"{b.path}: {len(xs)} EVENT24 lines, wanted {count}")
            return "cycle", xs
        if test == "pmu":
            return "cycle", b.column("M6", 1, count)
        m = re.findall(r"^EVENT24 metric=M2 total=(\d+) edges=(\d+)", b.text, re.M)
        if len(m) != 1 or not int(m[0][1]):
            raise Rejected(f"{b.path}: no EVENT24 line with edges")
        return "cycle per edge", [int(m[0][0]) / int(m[0][1])]
    if variant == "irqoff":
        rows = classes(b)
        return "cycle", [max(r["max"] for r in rows)]
    if metric == "M7":
        if test == "count":
            xs = ints(r"^(?:tickless-active|m7-spin): .*\binterrupts=(\d+)", b.text)
            if len(xs) != 1:
                raise Rejected(f"{b.path}: no interrupt count")
            return "interrupts", xs
        return "cycle", b.column("M7", 1, None)
    if metric == "M2":
        b.ordered()
        if test == "t2b-t2":  # TXM: from the resident's ISR to the module's thread
            return "cycle", [x - y for x, y in zip(b.column(metric, FIELD["t2b"], count),
                                                   b.column(metric, FIELD["t2"], count))]
    field = FIELD.get(test) or FIELD[variant, test]
    return "time tick" if metric == "M3" else "cycle", b.column(metric, field, count)


def classes(b):
    rows = [{f: int(v) for f, v in re.findall(r"(\w+)=(\d+)", x)}
            for x in re.findall(r"^IRQOFF (.*)$", b.text, re.M)]
    if not rows or any({"class", "n", "max", "p99"} - set(r) for r in rows):
        raise Rejected(f"{b.path}: no IRQOFF lines")
    return rows


def reduce_key(k, unit, boots):
    """The statistics of a key from the numbers of each boot."""
    flat = sorted(x for xs in boots for x in xs)
    r = {"status": "ok", "unit": unit, "boots": len(boots), "n": len(flat)}
    if not flat:  # M7 without an interrupt has no cycle figure
        r.update({s: "NA" for s in STATS[1:]}, reason="no interrupt was taken")
        return r
    per = [sorted(xs) for xs in boots]
    r["min"], r["max"] = flat[0], flat[-1]
    if k["metric"] == "M1":  # the median of the 30 intervals, with the range
        r["p50"] = statistics.median(flat)
        r["p99"] = r["p999"] = "NA"
        medians = [statistics.median(xs) for xs in per]
        _, r["mad_p50"], r["mad_p50_kind"] = spread(medians)
        r["boots_p50"] = ",".join(map(show, medians))
        return r
    if any(not xs for xs in per):
        raise Rejected("one boot has no sample and another has")
    for name, p in (("p50", 0.5), ("p99", 0.99), ("p999", 0.999)):
        each = [percentile(xs, p) for xs in per]
        r[name], mad, kind = spread(each)
        if name != "p999":
            r[f"boots_{name}"] = ",".join(map(show, each))
            r[f"mad_{name}"], r[f"mad_{name}_kind"] = mad, kind
    return r


def show(x):
    if isinstance(x, float):
        if not math.isfinite(x):
            raise Rejected("a figure is not finite")
        return str(int(x)) if x == int(x) else f"{x:.6g}"
    return str(x)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for part in iter(lambda: f.read(1 << 20), b""):
            h.update(part)
    return h.hexdigest()


def elf_of(images, config, mode, image):
    """SHA-256 of the ELF of the image that the log names."""
    d = os.path.join(images, config)
    try:
        if config.startswith("TX"):
            # One ELF per mode, and one for all of Thread-Metric on TXM. It holds
            # the line that it prints.
            name = f"fixtures/{mode}.elf"
            if mode.startswith("tm-"):
                name = "tm-all.elf" if config == "TXM" else f"tm_{mode[3:]}.elf"
            with open(os.path.join(d, name), "rb") as f:
                if f"\nimage: config={config} build={image}\n".encode() in f.read():
                    return sha256(os.path.join(d, name))
            return "NA"
        if sha256(os.path.join(d, "kernel.bin")).startswith(image):
            return sha256(os.path.join(d, "kernel.elf"))
    except OSError:
        pass
    return "NA"


def table(path, header, rows):
    with open(path, "w", encoding="utf-8") as f:
        print(*header, sep="\t", file=f)
        for r in rows:
            print(*(show(r.get(c, "-")) for c in header), sep="\t", file=f)


def markdown(path, title, rows):
    good = [r for r in rows if r["status"] == "ok"]
    with open(path, "w", encoding="utf-8") as f:
        print(f"# {title}\n\nWritten by `scripts/milkv-duo/summarize.py`; do not edit. "
              "p50 to p99.9 are medians over the boots, max is over every sample.", file=f)
        for m in sorted({r["metric"] for r in rows}):
            print(f"\n## {m}\n", file=f)
            mine = [r for r in good if r["metric"] == m]
            if mine:
                print("| Config | Load | Variant | Test | Build | Unit | n | min | p50 | p99 "
                      "| p99.9 | max | MAD of p50 |\n|" + "---|" * 13, file=f)
            for r in mine:
                mad = r.get("mad_p50", "-")
                if r.get("mad_p50_kind") == "rel":
                    mad = f"{mad * 100:.2f}%"
                print("| " + " | ".join(show(x) for x in (
                    r["config"], r["load"], r["variant"], r["test"], r["build"], r["unit"],
                    r["n"], r["min"], r["p50"], r["p99"], r["p999"], r["max"], mad)) + " |",
                      file=f)
            out = [r for r in rows if r["metric"] == m and r["status"] != "ok"]
            if out:
                print("\nNot measured:\n", file=f)
            for r in out:
                print(f"- {r['config']} {r['load']} {r['variant']} {r['test']}: "
                      f"{r['reason']}", file=f)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--check-matrix", action="store_true")
    ap.add_argument("--images", default=os.path.join(HERE, "../../build/milkv-duo/images"))
    a = ap.parse_args()
    try:
        with open(os.path.join(a.input, "plan.tsv"), newline="", encoding="utf-8") as f:
            keys = list(csv.DictReader(f, delimiter="\t"))
    except OSError as e:
        raise Missing(str(e)) from e
    if keys and "sample_every" in keys[0]:
        raise Missing(f"{a.input}/plan.tsv is of traced runs, which are for decompose.py")
    if not keys or set(KEY) - set(keys[0]):
        raise Missing(f"{a.input}/plan.tsv is not a plan of matrix.sh")
    if len({tuple(k[c] for c in KEY) for k in keys}) != len(keys):
        raise Missing(f"{a.input}/plan.tsv has a key twice")

    by_run, rows, bad, off, raw = {}, {}, [], [], []
    for i, k in enumerate(keys):
        if k["applicable"] == "yes":
            by_run.setdefault(k["run"], []).append(i)
        else:
            rows[i] = dict(k, status="excluded")
    for run, members in sorted(by_run.items()):
        first = keys[members[0]]
        nums = {i: [] for i in members}
        images, seen = set(), {}
        try:
            for n in range(1, int(first["boots"]) + 1):
                path = os.path.join(a.input, run, f"b{n}", "boot-1.log")
                b = Boot(path, first["mode"])
                raw.append(path)
                twin = seen.setdefault(sha256(path), path)
                if twin != path:
                    raise Rejected(f"{path}: the same log as {twin}")
                images.add(b.image)
                want = first["config"] + ("+i" if first["build"] == "+i" else "")
                if a.check_matrix and b.config != want:
                    raise Rejected(f"{path}: measured on {b.config}, planned for {want}")
                for i in members:
                    nums[i].append(values(keys[i], b))
                irq = next((keys[i] for i in members if keys[i]["variant"] == "irqoff"), None)
                if irq:
                    off += [dict(irq, boot=n, **{"class": c["class"], "count": c["n"],
                                                 "max": c["max"], "p99": c["p99"]})
                            for c in classes(b)]
            if len(images) != 1:
                raise Rejected(f"{run}: the boots ran different images")
            image = images.pop()
            elf = elf_of(a.images, first["config"] + ("+i" if first["build"] == "+i" else ""),
                         first["mode"], image)
            for i in members:
                r = reduce_key(keys[i], nums[i][0][0], [xs for _, xs in nums[i]])
                rows[i] = {**keys[i], **r, "image": image, "elf_sha256": elf}
        except Rejected as e:
            bad.append(str(e))
    if bad:
        # No report: a table with holes would be read as a complete one.
        for e in bad:
            print(f"summarize: REJECTED {e}", file=sys.stderr)
        return 1

    ordered = [rows[i] for i in range(len(keys))]
    os.makedirs(a.output, exist_ok=True)
    name = a.report[:-3] if a.report.endswith(".md") else a.report
    profile = keys[0]["profile"]
    results = "bounded.tsv" if profile == "bounded" else "matrix.tsv"
    files = [f"{name}.tsv", f"{name}.md", results]
    table(os.path.join(a.output, files[0]), OUT, ordered)
    markdown(os.path.join(a.output, files[1]), f"{name} ({profile} profile)", ordered)
    table(os.path.join(a.output, results), OUT, [r for r in ordered if r["status"] == "ok"])
    if off:
        files.append("irqoff.tsv")
        table(os.path.join(a.output, "irqoff.tsv"),
              KEY + ("boot", "class", "count", "max", "p99"), off)
    with open(os.path.join(a.output, "SHA256SUMS"), "w", encoding="utf-8") as f:
        for p in sorted(raw):
            print(f"{sha256(p)}  {os.path.relpath(p, a.output)}", file=f)
        for p in files:
            print(f"{sha256(os.path.join(a.output, p))}  {p}", file=f)
    ok = sum(r["status"] == "ok" for r in ordered)
    print(f"summarize: {ok} results, {len(ordered) - ok} excluded keys in {files[0]}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Missing as e:
        print(f"summarize: {e}", file=sys.stderr)
        sys.exit(2)
