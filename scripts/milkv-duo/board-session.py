#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Serial dialogue of run.sh: power-cycle, drive U-Boot, judge each boot.

A boot is `pass`, `fail` (it ran to its FAIL line) or `incomplete` (timeout,
crash, reboot, wrong image, or a check on the log that does not hold). The exit
status is 0, 1 or 2 by the worst boot.
"""

import argparse
import csv
import errno
import os
import random
import re
import select
import shlex
import subprocess
import sys
import termios
import time

TM_TESTS = (
    "basic",
    "cooperative",
    "preemptive",
    "interrupt",
    "interrupt-preemption",
    "message",
    "synchronization",
    "memory",
)
# The other two, which tm-all leaves out.
TM_CHECKS = ("port-test", "capacity")
PROMPT = "soph#"
# Modes whose fixture takes the pins of task C as arguments. The ThreadX images
# have them compiled in.
PIN_MODES = ("gpio-loopback", "rt-board", "chan-load", "cost-calib", "tm-interrupt-preemption")
UENV_ADDR = "0x81000000"
# U-Boot's default console buffer; a longer line would be cut without a word.
UBOOT_LINE_MAX = 255
UBOOT_STEP_S = 60
BOOT_S = 40  # power-on to the start of the mode, for the projection
# scripts/crash-signatures.sh, through run.sh, and OpenSBI's own trap report.
CRASH_RE = re.compile(os.environ.get("RTMUX_BAD_RE", "CRASH DUMP") + "|sbi_trap_error")


class Incomplete(Exception):
    pass


class Port:
    """The console, reopened when the USB adapter goes away with the power."""

    def __init__(self, path, log):
        self.path, self.log = path, log
        self.fd = None
        self.text = ""
        self.open(time.monotonic() + 10)

    def open(self, deadline):
        while True:
            try:
                fd = os.open(self.path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
                a = termios.tcgetattr(fd)
                a[0] = a[1] = a[3] = 0
                a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
                a[4] = a[5] = termios.B115200
                a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
                termios.tcsetattr(fd, termios.TCSANOW, a)
                self.fd = fd
                return
            except (OSError, termios.error):
                if time.monotonic() > deadline:
                    raise Incomplete(f"serial port {self.path} did not come back")
                time.sleep(0.05)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def pump(self, deadline):
        """Read what is there, waiting at most until deadline."""
        wait = max(0.0, min(0.5, deadline - time.monotonic()))
        try:
            ready, _, _ = select.select([self.fd], [], [], wait)
            data = os.read(self.fd, 65536) if ready else None
            if data == b"":  # hang-up
                raise OSError(errno.EIO, "hang-up")
        except BlockingIOError:
            return
        except OSError:
            self.close()
            # Not the caller's deadline, which may be one short poll.
            self.open(time.monotonic() + 15)
            return
        if data:
            self.log.write(data)
            self.log.flush()
            self.text += data.decode("utf-8", "replace").replace("\r", "")

    def send(self, s):
        data = s.encode()
        while data:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                select.select([], [self.fd], [], 1)

    def expect(self, pattern, start, deadline, what):
        """Match of pattern in the text from start on."""
        rx = re.compile(pattern, re.M)
        while True:
            m = rx.search(self.text, start)
            if m:
                return m
            if time.monotonic() >= deadline:
                raise Incomplete(f"timeout waiting for {what}")
            self.pump(deadline)


def uboot(port, cmd, deadline):
    """Run one U-Boot command; raise unless it succeeds. Returns its output.

    The status is printed as RC<n>=<status>; the echo of the command itself
    reads RC<n>=$?, so it cannot be taken for the answer.
    """
    uboot.n += 1
    line = f"{cmd}; echo RC{uboot.n}=$?"
    if len(line) > UBOOT_LINE_MAX:
        raise Incomplete(f"U-Boot command of {len(line)} characters: {cmd[:60]}...")
    start = len(port.text)
    port.send(line + "\n")
    limit = min(deadline, time.monotonic() + UBOOT_STEP_S)
    m = port.expect(rf"^RC{uboot.n}=(\d+)$", start, limit, f"U-Boot: {cmd[:60]}")
    if m.group(1) != "0":
        raise Incomplete(f"U-Boot command failed: {cmd[:80]}")
    port.expect(re.escape(PROMPT), m.end(), limit, "the U-Boot prompt")
    return port.text[start:m.start()]


uboot.n = 0


def fatload(port, image, deadline):
    out = uboot(port, f"fatload mmc 0 {image['load']} {image['file']}", deadline)
    m = re.search(r"^(\d+) bytes read", out, re.M)
    if not m or m.group(1) != image["size"]:
        raise Incomplete(
            f"{image['file']}: {m.group(1) if m else 'no'} bytes loaded, "
            f"images.tsv says {image['size']}"
        )


def read_wiring(path):
    """(U-Boot commands, fixture arguments) for the two pins of task C."""
    with open(path, newline="") as f:
        by = {r["direction"]: r for r in csv.DictReader(f, delimiter="\t")}
    i, o = by["in"], by["out"]
    cmds = []
    for r in (o, i):
        reg, val = int(r["mux_register"], 0), int(r["mux_value"], 0)
        # Set, then read back: check-wiring.py looks for md.l's line.
        cmds.append(f"mw.l {reg:#x} {val:#x}; md.l {reg:#x} 1")
    pins = [f"--out={int(o['bit'], 0)}", f"--in={int(i['bit'], 0)}"]
    pins += [f"--base={int(i['base'], 0):#x}", f"--irq={int(i['plic_irq'], 0)}"]
    return cmds, pins


def threadx_image(images, cfg, mode):
    """The row of images.tsv that a ThreadX mode boots, None when no image has it."""
    if not mode.startswith("tm-"):
        return images.get(f"{cfg}/{mode}.bin")
    # TXM is one image that holds every Thread-Metric test as a module.
    if cfg.startswith("TXM"):
        return images.get(f"{cfg}/kernel.bin") if mode[3:] in TM_TESTS + TM_CHECKS else None
    return images.get(f"{cfg}/tm_{mode[3:]}.bin")


def boot(port, args, images, mode, bootargs, fixture, deadline):
    threadx = args.config.startswith("TX")
    system = "ThreadX" if threadx else "RTMux"
    cfg = args.config

    port.expect(r"stop autoboot", 0, deadline, "U-Boot")
    port.send(" ")
    port.expect(re.escape(PROMPT), 0, deadline, "the U-Boot prompt")
    for cmd in args.mux:
        uboot(port, cmd, deadline)

    if threadx:
        image = threadx_image(images, cfg, mode)
        fatload(port, image, deadline)
        run = ",".join([mode] + bootargs + fixture)
        uboot(port, f"setenv bootargs tx.run={run}", deadline)
        go = f"booti {image['load']} - ${{fdtcontroladdr}}"
    else:
        kernel = images.get(f"{cfg}/kernel.bin")
        initrd = images.get(f"{cfg}/initramfs.cpio")
        if not kernel or not initrd:
            raise Incomplete(f"{cfg} lacks kernel.bin or initramfs.cpio in images.tsv")
        uboot(port, f"fatload mmc 0 {UENV_ADDR} uEnv.txt", deadline)
        uboot(port, f"env import -t -r {UENV_ADDR} ${{filesize}}", deadline)
        extra = [f"rtmux.run={mode}", "rtmux.cycles=1", "rtmux.hpm=1"]
        extra += bootargs + [f"rtmux.fixture={a}" for a in fixture]
        # One token per command keeps every line short.
        for tok in extra:
            uboot(port, f'setenv rtmux_args "${{rtmux_args}} {tok}"', deadline)
        uboot(port, "setenv initrd_high 0xffffffffffffffff", deadline)
        uboot(port, 'setenv bootargs "${rtmux_args}"', deadline)
        fatload(port, kernel, deadline)
        fatload(port, initrd, deadline)
        go = f"booti {kernel['load']} {initrd['load']}:${{filesize}} ${{fdtcontroladdr}}"

    start = len(port.text)
    port.send(go + "\n")
    verdict = re.compile(rf"^{system} {re.escape(mode)}: (PASS|FAIL)\b", re.M)
    while True:
        text = port.text[start:]
        # The board came back to its firmware by itself.
        if re.search(r"stop autoboot|^U-Boot 20\d\d", text, re.M):
            raise Incomplete("unexpected reboot")
        m = CRASH_RE.search(text)
        if m:
            until = time.monotonic() + 2  # keep the rest of the report
            while time.monotonic() < until:
                port.pump(until)
            raise Incomplete(f"crash: {m.group(0)}")
        m = verdict.search(text)
        if m:
            break
        if time.monotonic() >= deadline:
            raise Incomplete(f"timeout: no {system} {mode} verdict")
        port.pump(deadline)

    body = text[: m.end()]
    begins = len(re.findall(rf"^{system} {re.escape(mode)}: BEGIN\b", body, re.M))
    if begins != 1:
        raise Incomplete(f"{begins} BEGIN lines")
    ident = re.search(r"^image: config=(\S+) build=(\S+)", body, re.M)
    if not ident:
        raise Incomplete("the payload did not print its image line")
    # A ThreadX payload cannot carry its own hash, so it prints the commits it
    # was built from, which install-images.sh read from the same file.
    want = image["build"] if threadx else kernel["sha256"][:12]
    if ident.groups() != (cfg, want):
        raise Incomplete(
            f"wrong image: config={ident.group(1)} build={ident.group(2)}, "
            f"wanted {cfg} {want}"
        )
    if not threadx:
        if "--limit-ram=160M" not in body:
            raise Incomplete("the kernel was not booted with --limit-ram=160M")
        sc = re.search(r"^scounteren=([0-9a-f]+)", body, re.M)
        if not sc or int(sc.group(1), 16) & 0x3F != 0x3F:
            raise Incomplete(f"scounteren={sc.group(1) if sc else 'missing'}, wanted 3f")
    # ThreadX and RTMux must report the same rows, so they are kept for cmp.
    rows = "".join(f"{r}\n" for r in re.findall(r"^STATUS\t(.*)$", body, re.M))
    if rows:
        path = os.path.join(args.out, "status.tsv")
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write(rows)
        else:
            with open(path) as f:
                if f.read() != rows:
                    return "fail", "STATUS rows differ from an earlier boot"
    if m.group(1) == "PASS" and re.search(r"^CASE \S+ FAIL\b", body, re.M):
        return "fail", "a CASE failed under a PASS"
    return ("pass", "") if m.group(1) == "PASS" else ("fail", "")


def seconds(s):
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True)
    ap.add_argument("--mode", required=True)
    ap.add_argument("--boots", type=int, required=True)
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--timeout", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--images", required=True)
    ap.add_argument("--wiring")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    bootargs = [a for a in os.environ.get("BOOTARGS", "").split("\n") if a]
    fixture = [a for a in os.environ.get("FIXTURE_ARGS", "").split("\n") if a]
    args.mux, pins = [], []
    if args.wiring:
        try:
            args.mux, pins = read_wiring(args.wiring)
        except (OSError, KeyError, TypeError, ValueError) as e:
            print(f"run: {args.wiring}: {e!r}", file=sys.stderr)
            return 2
    # These would be split or expanded by U-Boot or the guest's init.
    for a in bootargs + pins + fixture + [args.mode]:
        if not re.fullmatch(r"[A-Za-z0-9_.,:=+/-]+", a):
            print(f"run: argument {a!r} has characters U-Boot would change", file=sys.stderr)
            return 2

    with open(args.images, newline="") as f:
        images = {r["file"]: r for r in csv.DictReader(f, delimiter="\t")}
    if any(not r.get("build") for r in images.values()):
        print(f"run: {args.images} has no build column; run install-images.sh again",
              file=sys.stderr)
        return 2
    if args.mode == "tm-all":
        plan = [f"tm-{t}" for t in TM_TESTS for _ in range(args.boots)]
        random.Random(args.seed).shuffle(plan)
    else:
        plan = [args.mode] * args.boots
    if args.config.startswith("TX"):
        for m in sorted(set(plan)):
            if not threadx_image(images, args.config, m):
                print(f"run: no image of {args.config} in {args.images} has the mode {m}",
                      file=sys.stderr)
                return 2
    each = [BOOT_S + (310 if m.startswith("tm-") else 60) for m in plan]
    print(
        f"run: {len(plan)} boot(s) of {args.config}, about {seconds(sum(each))}, "
        f"at most {seconds(len(plan) * args.timeout)}",
        flush=True,
    )
    if args.dry_run:
        for n, m in enumerate(plan, 1):
            print(f"run: boot {n}: {m}")
        return 0

    worst = 0
    cycle = shlex.split(os.environ["UHUBCTL"]) + shlex.split(os.environ["HUB"])
    cycle += ["-a", "cycle"]
    with open(os.path.join(args.out, "boots.tsv"), "w") as tsv:
        print("boot\tmode\tresult\treason", file=tsv, flush=True)
        for n, mode in enumerate(plan, 1):
            use_pins = mode in PIN_MODES and not args.config.startswith("TX")
            fargs = (pins if use_pins else []) + fixture
            with open(os.path.join(args.out, f"boot-{n}.log"), "wb") as log:
                log.write(
                    f"# run.sh config={args.config} mode={mode} seed={args.seed} "
                    f"bootargs={bootargs} fixture-args={fargs}\n".encode()
                )
                port = None
                try:
                    # Capture from power-off: open first, then cut the power.
                    port = Port(os.environ["SERIAL"], log)
                    termios.tcflush(port.fd, termios.TCIFLUSH)
                    deadline = time.monotonic() + args.timeout
                    power = subprocess.Popen(
                        cycle, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
                    )
                    while power.poll() is None:
                        port.pump(time.monotonic() + 0.1)
                        if time.monotonic() > deadline:
                            power.kill()
                    if power.returncode:
                        msg = power.stdout.read().decode("utf-8", "replace").strip()
                        raise Incomplete(f"uhubctl failed: {msg[-200:]}")
                    result, why = boot(
                        port, args, images, mode, bootargs, fargs, deadline
                    )
                except Incomplete as e:
                    result, why = "incomplete", str(e)
                finally:
                    if port:
                        port.close()
            worst = max(worst, {"pass": 0, "fail": 1, "incomplete": 2}[result])
            print(f"{n}\t{mode}\t{result}\t{why}", file=tsv, flush=True)
            print(f"run: boot {n} {mode}: {result}{' - ' + why if why else ''}", flush=True)
    return worst


if __name__ == "__main__":
    sys.exit(main())
