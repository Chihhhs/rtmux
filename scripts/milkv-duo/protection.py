#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Write protection.tsv: what the Thread-Metric workload can reach on TXM and RTMux.

usage: protection.py --images <images/TXM> --txm-reach <run> --txm-probes <run>
                     [--rtmux-reach <run> --rtmux-probes <run>] [--rtmux-config RA]
                     [--manifest <manifest.tsv>] [--origin board|qemu|synthetic]
                     --output <protection.tsv> [--report <protection.md>]

A run is the --out directory of run.sh: mode txm-reach and mode txm-protection for
TXM. The modes of RTMux may have any name; their logs have the same lines:

  REACH<tab><test>              starts what the workload tm-<test> can reach, for
                                each of the eight tests
  PTE<tab>...                   a mapping, as txm-pte.py describes it; those that
                                user mode cannot use may be left out
  OBJECT<tab><type><tab><name>  a kernel object, or shared memory, that it can use
                                and that it did not create itself. For TXM: one that
                                it can look up by name, see below
  SERVICE<tab><name>            a system service that it calls. TXM has none of these
                                lines: its services are read from the module ELF files
  CASE <probe>-<n> PASS|FAIL    each probe three times, n = 1 to 3. A PASS says that
                                the cause and the address were the expected ones, and
                                that only the offender was stopped:
      store-resident-data       a store to data of the kernel
      store-other-module        a store to data of another module or process
      store-own-text            a store to its own text
      fetch-unmapped            a fetch from a page that is not mapped

What belongs together is checked: the log names the build that its image holds, the
manifest has the run with the SHA-256 of that image, and the modules that txm-reach
loaded are, byte for byte, those of the Thread-Metric image and of the ELF files.

--origin says what the logs have to be, all of them: of the board (default), which
run.sh wrote, of QEMU, which are no evidence and need no manifest, or synthetic, which
start with "# synthetic" and serve the tests of this script. Every row has it.

The services of a module are those library functions that go to the kernel and can be
reached by calls, or by taking an address, from the entries in its preamble. That
may list one that no run calls, never the other way round.

An object that TXM lets a module look up is `discoverable`, which is no permission. The
module gets a pointer and no mapping: load and store stay refused wherever a PTE row
does not allow them. With the pointer it can only ask for services, and the module
manager checks each one: it refuses to control a thread of another owner and to delete
an object that the module did not allocate, and takes other services on a live object
of the right type. `reachable` is what a mapping, or RTMux's log, says can be used.

Without the RTMux runs the table has a row `missing` for everything they have to
give, and is not complete.

Exit 0 complete, and every probe passed; 1 written, but incomplete or with a probe
that failed; 2 an input that is missing, malformed, or of another build or origin:
nothing is written.
"""

import argparse
import csv
import glob
import hashlib
import importlib.util
import os
import re
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
TESTS = ("basic", "cooperative", "preemptive", "interrupt", "interrupt-preemption",
         "message", "synchronization", "memory")
PROBES = {"store-resident-data": "a store to data of the kernel",
          "store-other-module": "a store to data of another module or process",
          "store-own-text": "a store to the program's own text",
          "fetch-unmapped": "a fetch from a page that is not mapped"}
KINDS = {"mmio": "MMIO pages", "shared-object": "shared objects",
         "writable": "writable mappings", "service": "system services"}
COLUMNS = ("config", "origin", "test", "kind", "item", "access", "address", "size", "result",
           "image_sha256", "source")
SHARED = 0x84800000  # TXM_SHARED_PAGE
IRQ_TEST = "interrupt-preemption"  # the one that raises the interrupt itself
VIRT_IRQ_PAGE = 0x101000  # RTC_BASE of board-virt.h
USER_ENTRY = "_txm_module_manager_user_mode_entry"
DISPATCHER = "_txm_module_kernel_call_dispatcher"
REQUEST = "_txm_module_application_request"
REQUESTS = {1: "write", 2: "exit", 7: "event24"}  # requests.h of the ThreadX example
TIMEBASE = 25000000  # of the board; QEMU has 10000000

spec = importlib.util.spec_from_file_location("txm_pte", os.path.join(HERE, "txm-pte.py"))
txm_pte = importlib.util.module_from_spec(spec)
spec.loader.exec_module(txm_pte)
Invalid = txm_pte.Invalid


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# --- runs

class Run:
    """The boots of one run.sh run, and the image they were made with."""

    def __init__(self, path, system, config, origin, manifest, mode=None, may_fail=False):
        self.path = path
        logs = sorted(glob.glob(os.path.join(path, "boot-*.log")))
        if not logs:
            raise Invalid(f"{path}: no boot-*.log")
        self.texts, self.builds, modes = [], set(), set()
        for p in logs:
            with open(p, encoding="utf-8", errors="replace", newline="") as f:
                text = f.read().replace("\r", "")
            self.origin(p, text, system, origin)
            if re.findall(r"^image: config=(\S+)", text, re.M) != [config]:
                raise Invalid(f"{p}: not one boot of {config}")
            self.builds.add(re.search(r"^image: config=\S+ build=(\S+)", text, re.M)[1])
            said = re.findall(rf"^{system} (\S+): (BEGIN|PASS|FAIL)\b", text, re.M)
            if [x[1] for x in said] not in (["BEGIN", "PASS"], ["BEGIN", "FAIL"]) or \
                    said[0][0] != said[1][0]:
                raise Invalid(f"{p}: no mode that ran once to its verdict")
            if said[1][1] == "FAIL" and not may_fail:
                raise Invalid(f"{p}: {said[0][0]} failed")
            if (said[1][1] == "PASS") == bool(re.search(r"^CASE \S+ FAIL\b", text, re.M)):
                raise Invalid(f"{p}: the verdict is not that of the cases")
            modes.add(said[0][0])
            self.texts.append(text)
        if len(modes) != 1 or len(self.builds) != 1 or (mode and modes != {mode}):
            raise Invalid(f"{path}: modes {sorted(modes)}, builds {sorted(self.builds)}, "
                          f"wanted one of {mode or 'each'}")
        self.mode, self.build = modes.pop(), self.builds.pop()
        self.payload = self.recorded(manifest, config, len(logs), may_fail) \
            if origin == "board" else None

    @staticmethod
    def origin(path, text, system, want):
        timebase = re.search(r"^boot: .*\btimebase=(\d+)", text, re.M)
        if text.startswith("# synthetic"):
            got = "synthetic"
        elif text.startswith("# run.sh config="):
            got = "board"
            if system == "ThreadX" and (not timebase or int(timebase[1]) != TIMEBASE):
                raise Invalid(f"{path}: the image did not run on the board's timer")
        else:
            got = "qemu"
        if got != want:
            raise Invalid(f"{path}: a log of origin {got}, not {want}")

    def recorded(self, manifest, config, boots, may_fail):
        """The SHA-256 of the image, from the row that run.sh added for this run."""
        if "dirty" in self.build:
            raise Invalid(f"{self.path}: build {self.build} is not of a commit")
        with open(manifest, newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f, delimiter="\t")
                    if os.path.realpath(os.path.join(ROOT, r["run"])) == os.path.realpath(self.path)]
        if len(rows) != 1:
            raise Invalid(f"{manifest}: {len(rows)} rows of the run {self.path}")
        r = rows[0]
        if (r["config"], r["mode"], r["boots"]) != (config, self.mode, str(boots)) or \
                r["status"] not in (("0", "1") if may_fail else ("0",)):
            raise Invalid(f"{manifest}: the row of {self.path} says config={r['config']} "
                          f"mode={r['mode']} boots={r['boots']} status={r['status']}")
        if not re.fullmatch(r"[0-9a-f]{64}", r["payload_sha256"]):
            raise Invalid(f"{manifest}: no image of the run {self.path}")
        return r["payload_sha256"]

    def image(self, path):
        """SHA-256 of an image file, which has to be the one that ran."""
        with open(path, "rb") as f:
            data = f.read()
        if f"image: config=TXM build={self.build}\n".encode() not in data:
            raise Invalid(f"{path}: not of build {self.build}, which {self.path} ran")
        got = hashlib.sha256(data).hexdigest()
        if self.payload not in (None, got):
            raise Invalid(f"{path}: not the image that {self.path} ran")
        return got


def reached(run, services):
    """{test: (mappings, objects, services)}, the same in every boot."""
    boots = []
    for text in run.texts:
        parts = re.split(r"^REACH\t(.*)$", text, flags=re.M)
        found = {}
        for name, part in zip(parts[1::2], parts[2::2]):
            test = name.removeprefix("tm-")
            if test in found or test not in TESTS:
                raise Invalid(f"{run.path}: REACH {name!r} twice, or not a test")
            for line in re.findall(r"^(?:OBJECT|SERVICE).*", part, re.M):
                if not re.fullmatch(r"OBJECT\t[^\t]+\t[^\t]+|SERVICE\t[^\t]+", line):
                    raise Invalid(f"{run.path}: cannot read {line!r}")
            found[test] = (txm_pte.mappings(run.path, part),
                           sorted(re.findall(r"^OBJECT\t(.*)\t(.*)$", part, re.M)),
                           sorted(set(re.findall(r"^SERVICE\t(.*)$", part, re.M))))
            if not found[test][0] or bool(found[test][2]) != services:
                raise Invalid(f"{run.path}: {name} has no mappings, "
                              f"or {'no' if services else 'unexpected'} services")
        if set(found) != set(TESTS):
            raise Invalid(f"{run.path}: nothing about {sorted(set(TESTS) - set(found))}")
        boots.append(found)
    if any(b != boots[0] for b in boots):
        raise Invalid(f"{run.path}: the boots differ")
    return boots[0]


def probes(run):
    """{probe: (passed, run)} over all boots."""
    result = {}
    for p in PROBES:
        passed = 0
        for text in run.texts:
            got = re.findall(rf"^CASE {p}-(\S+) (PASS|FAIL)\b", text, re.M)
            if [x[0] for x in got] != ["1", "2", "3"]:
                raise Invalid(f"{run.path}: {p} ran as {[x[0] for x in got]}, wanted 1, 2, 3")
            passed += sum(x[1] == "PASS" for x in got)
        result[p] = passed, 3 * len(run.texts)
    return result


# --- module images

def tool(name, *args):
    cmd = os.environ.get("CROSS_COMPILE", "riscv-none-elf-") + name
    try:
        r = subprocess.run([cmd, *args], capture_output=True, text=True, check=False)
    except OSError as e:
        raise Invalid(f"{cmd}: {e.strerror}") from e
    if r.returncode:
        raise Invalid(f"{cmd}: {r.stderr.strip()}")
    return r.stdout


def segments(path):
    """[(address, bytes)] of an ELF file."""
    with open(path, "rb") as f:
        d = f.read()
    if d[:6] != b"\x7fELF\x02\x01":
        raise Invalid(f"{path}: not a 64-bit ELF file")
    off, = struct.unpack_from("<Q", d, 32)
    size, count = struct.unpack_from("<2H", d, 54)
    rows = [struct.unpack_from("<2I6Q", d, off + i * size) for i in range(count)]
    # By the physical address, as objcopy makes the image.
    return sorted((r[4], d[r[2]:r[2] + r[5]]) for r in rows if r[0] == 1 and r[5])


def embedded(path):
    """{name: bytes} of the modules in a resident, by the labels of images.S."""
    at = {m[2]: int(m[1], 16) for m in
          re.finditer(r"^(\w+) \w ([nse]\d+)$", tool("nm", path), re.M)}
    segs = segments(path)

    def read(a, b):
        for start, data in segs:
            if start <= a <= b <= start + len(data):
                return data[a - start:b - start]
        raise Invalid(f"{path}: {a:#x} is not in the file")
    found = {}
    for n in range(1, len(at) // 3 + 1):
        if not {f"n{n}", f"s{n}", f"e{n}"} <= set(at):
            raise Invalid(f"{path}: module {n} has no labels")
        a = at[f"n{n}"]
        name = read(a, at[f"s{n}"]).partition(b"\0")[0].decode("ascii", "replace")
        found[name] = read(at[f"s{n}"], at[f"e{n}"])
    return found


def flat(path):
    segs = segments(path)
    out = bytearray()
    for at, data in segs:
        out += bytes(at - segs[0][0] - len(out)) + data
    return segs[0][0], bytes(out)


def services(path, base, image):
    """What a module calls in the kernel, from its code."""
    code, name = {}, None
    for line in tool("objdump", "-d", "--no-show-raw-insn", path).splitlines():
        m = re.fullmatch(r"[0-9a-f]+ <(.+)>:", line)
        if m:
            name = m[1]
            code[name] = []
        elif name and re.match(r"\s*[0-9a-f]+:\t", line):
            code[name].append(line.split("\t", 1)[1])
    where = {int(a, 16): n for a, n in
             re.findall(r"^(\w+) [tT] (\S+)$", tool("nm", path), re.M) if n in code}
    # TXM_MODULE_PREAMBLE: the shell, the start, stop and callback entries.
    todo = []
    for word in (6, 7, 8, 11):
        entry, = struct.unpack_from("<I", image, 4 * word)
        if entry and base + entry not in where:
            raise Invalid(f"{path}: no function at the entry {base + entry:#x}")
        todo += [where[base + entry]] if entry else []
    # A function whose address is in the data may be called from anywhere.
    todo += [where[x] for i in range(0, len(image) - 7, 8)
             for x in struct.unpack_from("<Q", image, i) if x in where]
    seen, calls = set(), set()
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        for i, x in enumerate(code[f]):
            if re.match(r"ecall\b", x):
                raise Invalid(f"{path}: {f} has an ecall of its own")
            m = re.search(r"<([^>+]+)(?:\+0x[0-9a-f]+)?>$", x)
            if not m:
                continue
            if m[1] == DISPATCHER and x.startswith("ld\t") and f != REQUEST:
                calls.add(re.sub(r"^_?txe_", "tx_", f).lstrip("_"))
            elif m[1] == REQUEST and f != REQUEST and not x.startswith("auipc"):
                calls.add("txm_module_application_request " + request(path, f, code[f][:i]))
            if m[1] in code:
                todo.append(m[1])
    if not calls:
        raise Invalid(f"{path}: calls no service")
    return sorted(calls)


def request(path, f, before):
    """The number that the code before a call leaves in a0."""
    for x in reversed(before):
        m = re.match(r"li\ta0,(\d+)$", x)
        if m:
            return REQUESTS.get(int(m[1]), m[1])
        if re.match(r"\S+\ta0,", x) and not re.match(r"s[bhwd]\t", x) or re.match(r"(jalr?|call)\b", x):
            break
    raise Invalid(f"{path}: {f} makes a request whose number is not a constant")


def modules(images):
    """{test: (base, services)} of the image that Thread-Metric is measured with."""
    measured = embedded(os.path.join(images, "tm-all.elf"))
    loaded = embedded(os.path.join(images, "tests/txm-reach.elf"))
    # The boot images are what runs: they have to be these ELF files.
    for elf, image in ("tm-all.elf", "kernel.bin"), ("tests/txm-reach.elf", "txm-reach.bin"):
        with open(os.path.join(images, image), "rb") as f:
            if flat(os.path.join(images, elf))[1] != f.read():
                raise Invalid(f"{images}: {image} is not {elf}")
    files = {}
    for p in glob.glob(os.path.join(images, "tm_*.elf")):
        base, data = flat(p)
        files[data] = p, base
    result = {}
    for test in TESTS:
        data = measured.get(f"tm-{test}")
        if data is None or loaded.get(f"tm-{test}") != data:
            raise Invalid(f"{images}: txm-reach does not have tm-{test} of the measured image")
        if data not in files:
            raise Invalid(f"{images}: no tm_*.elf is tm-{test} of the measured image")
        path, base = files[data]
        result[test] = base, services(path, base, data)
    return result


# --- the table

def merged(rows):
    """One row `all` in place of eight that differ in the test only."""
    by = {}
    for test, *rest in rows:
        by.setdefault(tuple(rest), []).append(test)
    return [(t, *rest) for rest, tests in by.items()
            for t in (["all"] if sorted(tests) == sorted(TESTS) else tests)]


def reach_rows(found, base=None):
    """(test, kind, item, access, address, size, result) of what was reached; base: of TXM."""
    rows = []
    for test, (maps, objects, calls) in found.items():
        mine = {"mmio": [], "shared-object": [], "writable": [], "service": []}
        for m in maps:
            if "U" not in m["flags"] or m["root"] == 0:
                continue
            access = "".join(x.lower() for x in "RWX" if x in m["flags"])
            row = access, f"{m['va']:#x}", f"{m['size']:#x}", "reachable"
            if m["type"] == "device":
                mine["mmio"].append((f"page {m['pa']:#x}", *row))
            elif base and "G" not in m["flags"] and not \
                    base[test] <= m["va"] < base[test] + txm_pte.WINDOW:
                mine["shared-object"].append((f"memory {m['pa']:#x}", *row))
            elif "W" in m["flags"]:
                mine["writable"].append(("memory", *row))
        mine["shared-object"] += [(f"{t} {n}", "-", "-", "-",
                                   "discoverable" if base else "reachable") for t, n in objects]
        mine["service"] = [(x, "-", "-", "-", "called") for x in calls]
        if not mine["writable"]:
            raise Invalid(f"tm-{test} has no memory to write to")
        for kind in KINDS:
            rows += [(test, kind, *x) for x in mine[kind] or [("-", "-", "-", "-", "none")]]
    return merged(rows)


def irq_page(images, virt):
    """The device page that resident.c gives to the interrupt test, or None: on the board
    that of the GPIO of the wiring.h that the image was built with."""
    if virt:
        return VIRT_IRQ_PAGE
    try:
        with open(os.path.join(images, "wiring.h"), encoding="utf-8") as f:
            m = re.search(r"^#define GPIO_BASE\s+0x([0-9a-fA-F]+)UL$", f.read(), re.M)
    except OSError:
        return None  # an unwired image has none
    return int(m[1], 16) & ~0xfff if m else None


def given(test, irq):
    """The pages beside its window that a module of TXM may have: the shared page, which
    the resident can give to read or to write, and for the interrupt test the page irq."""
    pages = {SHARED: ("VR--U-AD", "VRW-U-AD")}
    if test == IRQ_TEST and irq is not None:
        pages[irq] = ("VRW-U-AD",)
    return pages


def entry_of(path):
    m = re.search(rf"^([0-9a-f]+) [tTA] {USER_ENTRY}$", tool("nm", path), re.M)
    if not m:
        raise Invalid(f"{path}: no {USER_ENTRY}")
    return int(m[1], 16)


def table(a):
    """The rows and, for the report, what each configuration's image was."""
    rows, shown = [], []

    def add(config, run, image, part):
        shown.append((config, run.mode, run.build, image, len(run.texts)))
        rows.extend((config, a.origin, *x, image, os.path.relpath(run.path, ROOT)) for x in part)

    def tried(run):
        return [("-", "probe", p, "-", "-", "-", f"{n} of {m}") for p, (n, m) in probes(run).items()]
    mods = modules(a.images)
    reach = Run(a.txm_reach, "ThreadX", "TXM", a.origin, a.manifest, "txm-reach")
    reach.image(os.path.join(a.images, "txm-reach.bin"))
    found = reached(reach, False)
    entry = entry_of(os.path.join(a.images, "tests/txm-reach.elf"))
    irq = irq_page(a.images, a.origin == "qemu")
    for test, (maps, objects, _) in found.items():
        bad = [f"{r['va']:#x} {r['flags']} {why}"
               for r, why in txm_pte.problems(maps, a.origin == "qemu", given(test, irq), entry)]
        if bad or {m["root"] for m in maps} != {0, 1}:
            raise Invalid(f"{a.txm_reach}: tm-{test}: {'; '.join(bad) or 'not two roots'}")
        found[test] = maps, objects, mods[test][1]
    # What is reached and called is that of the measured image, by its modules.
    kernel = os.path.join(a.images, "kernel.bin")
    with open(kernel, "rb") as f:
        if f"image: config=TXM build={reach.build}\n".encode() not in f.read():
            raise Invalid(f"{kernel}: not of build {reach.build}")
    add("TXM", reach, sha(kernel), reach_rows(found, {t: m[0] for t, m in mods.items()}))
    probe = Run(a.txm_probes, "ThreadX", "TXM", a.origin, a.manifest, "txm-protection", True)
    if probe.build != reach.build:
        raise Invalid(f"{a.txm_probes}: build {probe.build}, {a.txm_reach} has {reach.build}")
    add("TXM", probe, probe.image(os.path.join(a.images, "txm-protection.bin")), tried(probe))

    c = a.rtmux_config
    runs = []
    if a.rtmux_reach:
        runs.append(Run(a.rtmux_reach, "RTMux", c, a.origin, a.manifest))
        add(c, runs[-1], runs[-1].payload or "-", reach_rows(reached(runs[-1], True)))
    else:
        rows += [(c, "-", "all", k, "-", "-", "-", "-", "missing", "-", "-") for k in KINDS]
    if a.rtmux_probes:
        runs.append(Run(a.rtmux_probes, "RTMux", c, a.origin, a.manifest, None, True))
        add(c, runs[-1], runs[-1].payload or "-", tried(runs[-1]))
    else:
        rows += [(c, "-", "-", "probe", p, "-", "-", "-", "missing", "-", "-") for p in PROBES]
    for r in runs:
        # RTMux prints the start of the SHA-256 of kernel.bin.
        if r.build != runs[0].build or (r.payload and not r.payload.startswith(r.build)):
            raise Invalid(f"{r.path}: build {r.build} is not that of the other run or the manifest")
    return [dict(zip(COLUMNS, r)) for r in rows], shown


def passed(r):
    n, _, m = r["result"].partition(" of ")
    return n == m != ""


def report(rows, shown, origin, config):
    """The Markdown text beside the timing comparison."""
    missing = [r for r in rows if r["result"] == "missing"]
    out = ["# What the Thread-Metric workload can reach", "",
           "Generated by scripts/milkv-duo/protection.py from the same rows as protection.tsv.", ""]
    if origin != "board":
        out += [f"**Not evidence: the logs are {origin} ones, not of the board.**", ""]
    if missing:
        out += [f"**Not complete.** {config} lacks: " + ", ".join(
            KINDS.get(r["kind"], f"probe {r['item']}") for r in missing) + ".", ""]
    out += ["| Configuration | Mode | Build | Boots | Image SHA-256 |", "|---|---|---|---|---|"]
    out += [f"| {c} | {m} | `{b}` | {n} | `{i[:12]}` |" for c, m, b, i, n in shown]
    out += ["", "## Probes", "", f"| Probe | TXM | {config} |", "|---|---|---|"]
    equal = []
    for p, what in PROBES.items():
        got = {r["config"]: r for r in rows if r["kind"] == "probe" and r["item"] == p}
        out.append(f"| {what} | {got['TXM']['result']} | {got[config]['result']} |")
        if all(passed(r) for r in got.values()):
            equal.append(what)
    if origin == "board" and equal:
        out += ["", "Equal protection is claimed against these alone: " + "; ".join(equal) + "."]
    else:
        out += ["", "No equal protection is claimed."]
    for kind, title in KINDS.items():
        out += ["", f"## {title[0].upper() + title[1:]}", ""]
        if any(r["kind"] == kind and r["result"] == "discoverable" for r in rows):
            out += ["*Discoverable* is no access: a TXM module can look the object up by name and "
                    "gets a pointer, but no mapping of it. What it may ask the kernel to do with the "
                    "object is checked in each service. Control of a thread that it does not own and "
                    "deletion of an object that it did not allocate are refused.", ""]
        out += ["| Configuration | Test | Item | Access | Address | Size | Result |",
                "|---|---|---|---|---|---|---|"]
        out += [f"| {r['config']} | {r['test']} | " + (r["item"] if r["result"] not in
                ("none", "missing") else r["result"]) +
                f" | {r['access']} | {r['address']} | {r['size']} | {r['result']} |" for r in rows if r["kind"] == kind]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--images", required=True)
    ap.add_argument("--txm-reach", required=True)
    ap.add_argument("--txm-probes", required=True)
    ap.add_argument("--rtmux-reach")
    ap.add_argument("--rtmux-probes")
    ap.add_argument("--rtmux-config", default="RA")
    ap.add_argument("--manifest",
                    default=os.path.join(ROOT, "docs/evidence/milkv-duo/manifest.tsv"))
    ap.add_argument("--origin", choices=("board", "qemu", "synthetic"), default="board")
    ap.add_argument("--output", required=True)
    ap.add_argument("--report")
    a = ap.parse_args()
    rows, shown = table(a)
    with open(a.output, "w", encoding="utf-8") as f:
        if a.origin != "board":
            print(f"# {a.origin}: not evidence", file=f)
        print(*COLUMNS, sep="\t", file=f)
        for r in rows:
            print(*r.values(), sep="\t", file=f)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            f.write(report(rows, shown, a.origin, a.rtmux_config))
    missing = [f"{r['config']} {r['item'] if r['kind'] == 'probe' else r['kind']}"
               for r in rows if r["result"] == "missing"]
    failed = [f"{r['config']} {r['item']}: {r['result']}" for r in rows
              if r["kind"] == "probe" and r["result"] != "missing" and not passed(r)]
    print(f"protection: {len(rows)} rows, origin {a.origin}, "
          f"{'not complete' if missing else 'complete'}")
    for what, x in ("FAIL", failed), ("missing", missing):
        if x:
            print(f"protection: {what}: {', '.join(x)}", file=sys.stderr)
    return 1 if missing or failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Invalid, OSError) as e:
        print(f"protection: {e}", file=sys.stderr)
        sys.exit(2)
