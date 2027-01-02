#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Synthetic-input test of protection.py. No log here is of a board or of QEMU, and
every one that does not test the check of the origin says so in its first line.

The modules and the residents are real ELF files of a few instructions, so this
needs the compiler of CROSS_COMPILE. Exit 0 passed, 1 failed, 2 no compiler.
"""

import csv
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CROSS = os.environ.get("CROSS_COMPILE", "riscv-none-elf-")
TESTS = ("basic cooperative preemptive interrupt interrupt-preemption message "
         "synchronization memory").split()
PROBES = "store-resident-data store-other-module store-own-text fetch-unmapped".split()
results = []
tmp = tempfile.mkdtemp()

MODULE = """
    .text
base:
    .rept 6
    .word 0
    .endr
    .word shell - base, start - base, 0, 0, 0, callback - base
    .rept 20
    .word 0
    .endr
shell:
    la      a5, _txm_module_kernel_call_dispatcher
    sd      a0, 0(a5)
    call    start
    ret
start:
    la      a0, by_address
    call    _txe_thread_create
    {extra}
    li      a0, {request}
    {spoil}
    call    _txm_module_application_request
    ret
callback:
    tail    _txe_queue_receive
by_address:
    tail    _txe_thread_sleep
by_data:
    tail    _txe_mutex_put
{functions}
_txm_module_application_request:
    ld      a5, _txm_module_kernel_call_dispatcher
    jr      a5
    .section .rodata
    .balign 8
    .dword  by_data
    .asciz  "{test}"
    .bss
    .globl  _txm_module_kernel_call_dispatcher
_txm_module_kernel_call_dispatcher: .space 8
"""
CALLED = "thread_create queue_receive thread_sleep mutex_put".split()
NEVER = "thread_terminate"
ENTRY = "_txm_module_manager_user_mode_entry"


def build(out, source, at):
    with open(out + ".S", "w") as f:
        f.write(source)
    with open(out + ".ld", "w") as f:
        f.write(f"SECTIONS {{ . = {at:#x}; .text : {{ *(.text) }} .rodata : {{ *(.rodata) }} "
                ".bss : { *(.bss) } /DISCARD/ : { *(.riscv.attributes) } }\n")
    subprocess.run([CROSS + "gcc", "-march=rv64gc", "-mabi=lp64d", "-nostdlib", "-static",
                    "-T", out + ".ld", "-Wl,--no-relax,--build-id=none,--no-warn-rwx-segments", "-o", out + ".elf", out + ".S"], check=True)
    subprocess.run([CROSS + "objcopy", "-O", "binary", out + ".elf", out + ".bin"], check=True)


def image_set(name, build_id="abc", reach_module=None, module=None, entry=0x80201000):
    """images/TXM. module: what to change in tm-message, in both residents;
    reach_module: in the one of txm-reach alone."""
    d = f"{tmp}/{name}"
    os.makedirs(d + "/tests")
    functions = "\n".join(f"_txe_{f}:\n ld a5, _txm_module_kernel_call_dispatcher\n jr a5"
                          for f in (*CALLED, NEVER))
    def make(path, test, kw):
        build(path, MODULE.format(**{"extra": "", "spoil": "", "request": 1, "test": test,
                                     "functions": functions, **(kw or {})}), 0x84000000)
    with open(d + "/wiring.h", "w") as f:
        f.write("#define GPIO_BASE    0x03020000UL\n")
    for t in TESTS:
        make(f"{d}/tm_{t}", t, module if t == "message" else None)
        make(f"{d}/tests/{t}", t, (reach_module or module) if t == "message" else None)
    for out, where in ("tm-all", f"{d}/tm_"), ("tests/txm-reach", f"{d}/tests/"):
        s = f'.section .rodata\n.asciz "image: config=TXM build={build_id}\\n"\n'
        for i, t in enumerate(TESTS, 1):
            s += f'n{i}: .asciz "tm-{t}"\n.balign 16\ns{i}: .incbin "{where}{t}.bin"\ne{i}:\n'
        s += f".globl {ENTRY}\n.set {ENTRY}, {entry:#x}\n"
        build(f"{d}/{out}", s, 0x80200000)
    shutil.copy(f"{d}/tm-all.bin", f"{d}/kernel.bin")
    shutil.copy(f"{d}/tests/txm-reach.bin", f"{d}/txm-reach.bin")
    with open(f"{d}/txm-protection.bin", "w") as f:
        f.write(f"image: config=TXM build={build_id}\n")
    return d


def maps(test):
    """The resident and the loaded module, as txm-reach prints them on the board."""
    rows = []
    for root in (0, 1):
        u = "U" if root else "-"
        rows += [[root, "0x80200000", "0x80200000", "0x1000", 0, "VR-X-GAD", "0xe"],
                 [root, "0x80201000", "0x80201000", "0x1000", 0, "V--XUGAD", "0xe"],
                 [root, "0x80202000", "0x80202000", "0x8000", 0, "VRW--GAD", "0xe"],
                 [root, "0x84000000", "0x84000000", "0x1000", 0, f"VR-X{u}-AD", "0xe"],
                 [root, "0x84002000", "0x84002000", "0x1000", 0, f"VRW-{u}-AD", "0xe"],
                 [root, "0x84800000", "0x84800000", "0x1000", 0, "VRW---AD", "0xe"],
                 [root, "0x2003020000", "0x3020000", "0x1000", 0, "VRW--GAD", "0x12"]]
        if root and test == "interrupt-preemption":
            rows.append([root, "0x3020000", "0x3020000", "0x1000", 0, "VRW-U-AD", "0x12"])
    return rows


def log(config, mode, lines, first="# synthetic", build_id=None, verdict="PASS", timebase=25000000):
    system = "ThreadX" if config == "TXM" else "RTMux"
    return "\r\n".join([first, f"image: config={config} build={build_id or 'abc'}",
                        f"boot: hart=0 timebase={timebase}", f"{system} {mode}: BEGIN", *lines,
                        f"{system} {mode}: {verdict}", ""])


def reach_lines(config, change=None):
    """change(test, rows) spoils the mappings of a test."""
    out = []
    for t in TESTS:
        rows = maps(t)
        if change:
            change(t, rows)
        out += [f"REACH\ttm-{t}"] + ["\t".join(["PTE", *map(str, r)]) for r in rows]
        out += ["OBJECT\tsemaphore\ttm-irq"]
        out += [] if config == "TXM" else ["SERVICE\tfutex_wait"]
    return out


def probe_lines(fail=None, drop=None):
    return [f"CASE {p}-{n} {'FAIL' if (p, n) == fail else 'PASS'}"
            for p in PROBES for n in (1, 2, 3) if (p, n) != drop]


def run(name, want, needle="", *, images=None, reach=None, probes=None, rtmux=True, boots=1,
        origin="synthetic", edit=None, manifest=None, rows=(), absent=(), claim=None, **kw):
    """reach, probes: arguments of reach_lines() and probe_lines(); edit(where, boot, text)
    changes a log; manifest(rows) makes the run records wrong; kw goes to log()."""
    d = tempfile.mkdtemp(dir=tmp)
    images = images or GOOD
    rid = "0" * 12
    made = {"reach": ("TXM", "txm-reach", reach_lines("TXM", **(reach or {})), "PASS"),
            "probes": ("TXM", "txm-protection", probe_lines(**(probes or {})),
                       "FAIL" if probes and probes.get("fail") else "PASS")}
    if rtmux:
        made["rreach"] = "RA", "reach", reach_lines("RA"), "PASS"
        made["rprobes"] = "RA", "probes", probe_lines(), "PASS"
    record = []
    for where, (config, mode, lines, verdict) in made.items():
        os.makedirs(f"{d}/{where}")
        for b in range(1, boots + 1):
            text = log(config, mode, lines, **{"verdict": verdict, "build_id":
                       rid if config == "RA" else kw.get("build_id"), **{k: v for k, v in
                       kw.items() if k != "build_id"}})
            if edit:
                text = edit(where, b, text)
            with open(f"{d}/{where}/boot-{b}.log", "w", newline="") as f:
                f.write(text)
        image = {"reach": "txm-reach.bin", "probes": "txm-protection.bin"}.get(where)
        if image:
            with open(f"{images}/{image}", "rb") as f:
                payload = hashlib.sha256(f.read()).hexdigest()
        else:
            payload = rid + "1" * 52
        record.append({"run": f"{d}/{where}", "config": config, "mode": mode, "boots": boots,
                       "status": int(verdict == "FAIL"), "payload_sha256": payload})
    if manifest:
        manifest(record)
    with open(f"{d}/manifest.tsv", "w", newline="") as f:
        w = csv.DictWriter(f, ["run", "config", "mode", "boots", "status", "payload_sha256"],
                           delimiter="\t")
        w.writeheader()
        w.writerows(record)
    args = ["--images", images, "--txm-reach", f"{d}/reach", "--txm-probes", f"{d}/probes",
            "--origin", origin, "--manifest", f"{d}/manifest.tsv", "--output", f"{d}/p.tsv",
            "--report", f"{d}/p.md"]
    if rtmux:
        args += ["--rtmux-reach", f"{d}/rreach", "--rtmux-probes", f"{d}/rprobes"]
    r = subprocess.run([sys.executable, f"{HERE}/protection.py", *args], capture_output=True,
                       text=True, check=False)
    text, table, shown = r.stdout + r.stderr, "", ""
    if os.path.exists(f"{d}/p.tsv"):
        with open(f"{d}/p.tsv") as f, open(f"{d}/p.md") as g:
            table, shown = f.read(), g.read()
    ok = r.returncode == want and needle in text and bool(table) == (want != 2) and \
        all(x in table for x in rows) and not any(x in table for x in absent) and \
        (claim is None or claim == ("Equal protection is claimed" in shown))
    results.append(ok)
    print(f"{'ok  ' if ok else 'FAIL'} {name}" +
          ("" if ok else f": exit {r.returncode}, wanted {want}\n{text}{table}"))


def swap(where, a, b, boot=1):
    def edit(w, n, text):
        if w == where and n == boot:
            assert a in text, a
            return text.replace(a, b)
        return text
    return edit


def row(i, column, value, test="message"):
    def change(t, rows):
        if t == test:
            rows[i][column] = value
    return {"change": change}


def rows_of(t, value, *at):
    """Like row(), for the flags of several rows."""
    def change(test, rows):
        if test == t:
            for i in at:
                rows[i][5] = value
    return {"change": change}


def record(i, **new):
    return lambda rows: rows[i].update(new)


def tests():
    kinds = ["\tinterrupt-preemption\tmmio\tpage 0x3020000\trw\t", "\tbasic\tmmio\t-\t-\t-\t-\tnone\t",
             "TXM\tsynthetic\tall\tshared-object\tsemaphore tm-irq\t-\t-\t-\tdiscoverable",
             "RA\tsynthetic\tall\tshared-object\tsemaphore tm-irq\t-\t-\t-\treachable", "\tall\twritable\tmemory\trw\t0x84002000\t"]
    called = [f"TXM\tsynthetic\tall\tservice\ttx_{f}\t" for f in CALLED]
    run("complete, two boots", 0, "complete", boots=2, claim=False, absent=(NEVER, "missing"),
        rows=(*kinds, *called, "application_request write", "RA\tsynthetic\tall\tservice\tfutex_wait\t",
              "store-own-text\t-\t-\t-\t6 of 6", "# synthetic: not evidence"))
    run("without RTMux", 1, "missing: RA mmio", rtmux=False, claim=False, rows=(
        *called, "RA\t-\tall\tservice\t-\t-\t-\t-\tmissing", "fetch-unmapped\t-\t-\t-\tmissing"))
    run("a probe that failed", 1, "TXM store-own-text: 2 of 3",
        probes={"fail": ("store-own-text", 2)}, rows=("\t2 of 3\t",))
    run("shared memory of a module", 0, reach=row(12, 5, "VRW-U-AD"),
        rows=("\tmessage\tshared-object\tmemory 0x84800000\trw\t0x84800000\t0x1000\treachable",))

    # Where the logs are from.
    board = dict(origin="board", first="# run.sh config=x mode=y")
    run("synthetic logs are not of the board", 2, "origin synthetic, not board", origin="board")
    run("logs of QEMU are not of the board", 2, "origin qemu, not board", origin="board",
        first="image of QEMU")
    run("logs of QEMU under the header of run.sh", 2, "the board's timer", timebase=10000000, **board)
    run("a log of the board is not synthetic", 2, "origin board", first=board["first"])
    # These three have what a board run has, to get as far as the manifest.
    run("the record of a run", 0, "origin board, complete", claim=True, **board)
    run("no claim with a probe that failed: still one for the others", 1, claim=True,
        probes={"fail": ("store-own-text", 2)}, **board)
    run("no claim without RTMux", 1, rtmux=False, claim=False, **board)
    run("no record", 2, "0 rows of the run", manifest=lambda x: x.pop(0), **board)
    run("a record of another image", 2, "not the image that", manifest=record(0, payload_sha256="2" * 64),
        **board)
    run("a record of a failed run", 2, "status=1", manifest=record(0, status=1), **board)
    run("a record with fewer boots", 2, "boots=1", manifest=record(0, boots=1), boots=2, **board)
    run("a record of another RTMux image", 2, "is not that of",
        manifest=record(2, payload_sha256="3" * 64), **board)
    run("an uncommitted build", 2, "not of a commit", images=image_set("dirty", "abc-dirty"),
        build_id="abc-dirty", **board)

    # Logs.
    run("another configuration", 2, "not one boot of TXM", edit=swap("reach", "config=TXM", "config=TX"))
    run("another mode", 2, "modes ['txm-context']", edit=swap("reach", "txm-reach", "txm-context"))
    run("a cut log", 2, "no mode that ran once", edit=swap("reach", "ThreadX txm-reach: PASS", ""))
    run("a failed reach run", 2, "txm-reach failed",
        edit=swap("reach", "txm-reach: PASS", "txm-reach: FAIL"))
    run("a PASS over a failed case", 2, "not that of the cases",
        edit=swap("probes", "text-2 PASS", "text-2 FAIL"))
    run("a probe run twice only", 2, "wanted 1, 2, 3", probes={"drop": ("fetch-unmapped", 3)})
    run("a test without lines", 2, "nothing about ['memory']",
        edit=swap("reach", "REACH\ttm-memory", ""))
    run("boots that differ", 2, "boots differ", boots=2,
        edit=swap("reach", "semaphore\ttm-irq", "semaphore\tother", 2))
    run("a cut object line", 2, "cannot read", edit=swap("reach", "semaphore\ttm-irq", "semaphore"))
    run("a cut mapping", 2, "cannot read", reach=row(4, 6, "0x"))
    run("services in a log of TXM", 2, "unexpected services",
        edit=swap("reach", "OBJECT\tsemaphore\ttm-irq", "SERVICE\tx"))
    run("RTMux without services", 2, "no services", edit=swap("rreach", "SERVICE\tfutex_wait", ""))
    run("two builds of RTMux", 2, "is not that of",
        edit=swap("rprobes", "build=" + "0" * 12, "build=" + "0" * 11 + "1"))
    run("two builds of TXM", 2, "has abc", edit=swap("probes", "build=abc", "build=abd"))
    # Mappings that break a rule of txm-pte.py.
    run("writable and executable", 2, "writable and executable", reach=row(11, 5, "VRWXU-AD"))
    run("a cacheable device", 2, "device needs 0x12", reach=row(6, 6, "0xe"))
    run("no writable memory", 2, "no memory to write to", reach=row(11, 5, "VR--U-AD"))

    # Mappings for user mode. Rows 0 to 6 are the resident's, 7 to 13 the module's: text,
    # user entry page, resident data, module text and data, shared page, GPIO; then the
    # GPIO page of the interrupt test.
    irq, no = "interrupt-preemption", "a user page that no module may have"
    run("resident data for user mode", 2, "0x80202000 VRW-UGAD is " + no, reach=rows_of("message", "VRW-UGAD", 2, 9))
    run("resident data for one module", 2, "0x80202000 VRW-U-AD is " + no, reach=row(9, 5, "VRW-U-AD"))
    run("the window of another module", 2, "0x84202000 VRW-U-AD is " + no, reach={"change": lambda t, rows:
        rows.append([1, "0x84202000", "0x84202000", "0x1000", 0, "VRW-U-AD", "0xe"])})
    run("module data for the resident's root", 2, "0x84002000 VRW-U-AD is " + no, reach=row(4, 5, "VRW-U-AD"))
    for flags in "VR-XUGAD", "VRW-UGAD":
        run(f"user entry page {flags}", 2, f"0x80201000 {flags} is " + no, reach=rows_of("message", flags, 1, 8))
    run("shared page that is executable", 2, "0x84800000 VR-XU-AD is " + no, reach=row(12, 5, "VR-XU-AD"))
    run("the GPIO page in another test", 2, "tm-message: 0x3020000 VRW-U-AD is " + no, reach={"change":
        lambda t, rows: t == "message" and rows.append([1, "0x3020000", "0x3020000", "0x1000", 0, "VRW-U-AD", "0x12"])})
    run("the GPIO page through the alias", 2, "0x2003020000 VRW-U-AD is " + no, reach=row(13, 5, "VRW-U-AD", irq))
    for flags in "VR-XU-AD", "VRW-UGAD", "VR--U-AD":
        run(f"GPIO page {flags}", 2, f"0x3020000 {flags} is " + no, reach=row(14, 5, flags, irq))
    run("more than the GPIO page", 2, "0x3020000 VRW-U-AD is " + no, reach=row(14, 3, "0x2000", irq))
    run("another device", 2, "0x3021000 VRW-U-AD is " + no, reach={"change": lambda t, rows: t == irq and
        rows[14].__setitem__(slice(1, 3), ["0x3021000"] * 2)})
    other_bank = {"change": lambda t, rows: [
        r.__setitem__(slice(1, 3), [r[1].replace("3020", "3021"), "0x3021000"]) for r in rows if r[6] == "0x12"]}
    run("a device page that the wiring does not name", 2, "0x3021000 VRW-U-AD is " + no, reach=other_bank)
    run("shared page that is read-only", 0, reach=row(12, 5, "VR--U-AD"))
    run("more than the shared page", 2, "0x84800000 VRW-U-AD is " + no, reach={"change": lambda t, rows:
        t == "message" and rows[12].__setitem__(3, "0x2000") or t == "message" and rows[12].__setitem__(5, "VRW-U-AD")})
    run("user entry page elsewhere than in the ELF", 2, "0x80201000 V--XUGAD is " + no,
        images=image_set("entry", entry=0x80208000))

    # Images.
    run("images of another build", 2, "not of build", images=image_set("other", "abd"))
    other = {"extra": "call _txe_" + NEVER}
    run("a module that calls one more service", 0, rows=(f"TXM\tsynthetic\tmessage\tservice\ttx_{NEVER}\t",),
        images=image_set("more", module=other))
    run("txm-reach has another module", 2, "does not have tm-message",
        images=image_set("reach", reach_module=other))
    run("an ecall of its own", 2, "an ecall of its own", images=image_set("ecall", module={"extra": "ecall"}))
    run("a request that is not constant", 2, "not a constant",
        images=image_set("request", module={"spoil": "add a0, a0, a1"}))
    run("a request without a name", 0, rows=("application_request 77",),
        images=image_set("77", module={"request": 77}))
    for name, file, needle in ("bin", "kernel.bin", "is not tm-all.elf"), \
            ("elf", "tm_message.elf", "no tm_*.elf is tm-message"):
        d = shutil.copytree(GOOD, f"{tmp}/{name}")
        if name == "bin":
            with open(f"{d}/{file}", "r+b") as f:
                f.seek(200)
                f.write(b"\x55")
        else:
            shutil.copy(f"{d}/tm_basic.elf", f"{d}/{file}")
        run(f"another {file}", 2, needle, images=d)


if __name__ == "__main__":
    try:
        subprocess.run([CROSS + "gcc", "--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        print(f"protection-test: no {CROSS}gcc", file=sys.stderr)
        sys.exit(2)
    try:
        GOOD = image_set("good")
        tests()
    finally:
        shutil.rmtree(tmp)
    print(f"protection-test: {'PASS' if all(results) else 'FAIL'} ({sum(results)}/{len(results)})")
    sys.exit(0 if all(results) else 1)
