#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test run.sh against a fake board: a pty that plays U-Boot and the guest.

The fake hub closes the pty and opens another behind the same path, as a USB
adapter does when its hub loses power. No hardware and no guest is involved.
"""

import csv
import hashlib
import os
import pty
import re
import subprocess
import sys
import tempfile
import threading
import time
import tty

HERE = os.path.dirname(os.path.abspath(__file__))
SHA_K, SHA_I, SHA_T = "a" * 64, "b" * 64, "e" * 64
SHA_M, SHA_C = "1" * 64, "2" * 64  # TXM: Thread-Metric, txm-context
KSIZE, ISIZE, TXSIZE = 1000, 2000, 100
TX_BUILD = "0123456789ab-ba9876543210"


class Board(threading.Thread):
    def __init__(self, tmp, fault):
        super().__init__(daemon=True)
        self.tmp, self.fault = tmp, fault
        self.serial = os.path.join(tmp, "tty")
        self.master = None
        self.commands = []
        self.stop = False
        self.plug()

    def plug(self):
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        link = self.serial + ".new"
        os.symlink(os.ttyname(slave), link)
        os.rename(link, self.serial)
        self.slave = slave

    def say(self, s):
        os.write(self.master, s.replace("\n", "\r\n").encode())

    def line(self):
        """One line of input, echoed as U-Boot does."""
        buf = b""
        while not buf.endswith(b"\n"):
            buf += os.read(self.master, 1)
        self.say(buf.decode())
        return buf.decode().strip()

    def run(self):
        while not self.stop:
            if os.path.exists(os.path.join(self.tmp, "cycle")):
                os.unlink(os.path.join(self.tmp, "cycle"))
                old = self.master, self.slave
                os.unlink(self.serial)
                for fd in old:
                    os.close(fd)
                time.sleep(0.2)
                self.plug()
                time.sleep(0.3)
                try:
                    self.boot()
                except OSError:
                    pass
            time.sleep(0.02)

    def boot(self):
        self.say("U-Boot 2021.10\nHit any key to stop autoboot:  1 ")
        while os.read(self.master, 1) != b" ":
            pass
        self.say("\nsoph# ")
        env = {"rtmux_args": ""}
        while True:
            full = self.line()
            cmd = full.split("; echo RC")[0]
            self.commands.append(cmd)
            rc = 0
            m = re.match(r"fatload mmc 0 \S+ (\S+)", cmd)
            if m:
                env["config"] = m.group(1).split("/")[0]
                size = {"kernel.bin": TXSIZE if env["config"] == "TXM" else KSIZE, "initramfs.cpio": ISIZE}.get(
                    m.group(1).split("/")[-1], TXSIZE
                )
                if self.fault == "short" and "initramfs" in cmd:
                    size -= 1
                if self.fault == "nofile" and "kernel" in cmd:
                    rc = 1
                    self.say("** Unable to read file **\n")
                else:
                    self.say(f"{size} bytes read in 12 ms\n")
            elif cmd.startswith("mw.l"):
                m = re.fullmatch(r"mw\.l 0x(\w+) 0x(\w+); md\.l 0x(\w+) 1", cmd)
                self.say(f"{int(m.group(3), 16):08x}: {int(m.group(2), 16):08x}      ....\n")
            elif cmd.startswith("env import"):
                env["rtmux_args"] = "-Dsbi --limit-ram=160M"
            elif cmd.startswith("setenv rtmux_args"):
                tok = re.search(r'\$\{rtmux_args\} (.*)"', cmd).group(1)
                env["rtmux_args"] += " " + tok
            elif cmd.startswith("setenv bootargs tx.run="):
                env["threadx"] = cmd.split("=", 1)[1]
            elif cmd.startswith("booti") and "threadx" in env:
                return self.threadx(env["config"], env["threadx"])
            elif cmd.startswith("booti"):
                return self.guest(env["rtmux_args"])
            n = re.search(r"echo RC(\d+)=", full)
            if n:
                self.say(f"RC{n.group(1)}={rc}\n")
            self.say("soph# ")

    def threadx(self, config, args):
        """An older image of the same configuration and size differs in its id."""
        mode = args.split(",")[0]
        build = "c" * 12 if self.fault == "build" else TX_BUILD
        self.say(f"Starting kernel ...\n\nimage: config={config} build={build}\n")
        self.say(f"ThreadX {mode}: BEGIN\nThreadX {mode}: PASS\n")

    def guest(self, args):
        f = self.fault
        mode = re.search(r"rtmux\.run=(\S+)", args).group(1)
        self.say(f"Starting kernel ...\nBoot command line: {args}\n")
        self.say("scounteren=2\n" if f == "scounteren" else "scounteren=3f\n")
        build = "c" * 12 if f == "build" else SHA_K[:12]
        self.say(f"image: config=R0 build={build}\n")
        self.say(f"RTMux {mode}: BEGIN\n")
        if f == "twice":
            self.say(f"RTMux {mode}: BEGIN\n")
        if f == "reboot":
            self.say("U-Boot 2021.10\nHit any key to stop autoboot:  1 ")
        if f == "crash":
            self.say("=== CRASH DUMP ===\n")
        if f in ("reboot", "crash", "hang"):
            return
        if mode == "tm-port-test":
            self.say("STATUS\tcreate\t0\nSTATUS\tresume\t1\n")
        if f == "case":
            self.say("CASE edge FAIL\n")
        self.say(f"RTMux {mode}: {'FAIL' if f == 'fail' else 'PASS'}\n")


def images(tmp, build=True):
    path = os.path.join(tmp, "images.tsv")
    rows = [
        ("config", "file", "load", "size", "sha256", "build", "record"),
        ("-", "fip.bin", "-", "1", "d" * 64, "-"),
        ("R0", "R0/kernel.bin", "0x80200000", str(KSIZE), SHA_K, "-"),
        ("R0", "R0/initramfs.cpio", "0x88000000", str(ISIZE), SHA_I, "-"),
        ("TX", "TX/tm_basic.bin", "0x80200000", str(TXSIZE), SHA_T, TX_BUILD),
        ("TXM", "TXM/kernel.bin", "0x80200000", str(TXSIZE), SHA_M, TX_BUILD),
        ("TXM", "TXM/txm-context.bin", "0x80200000", str(TXSIZE), SHA_C, TX_BUILD),
    ]
    with open(path, "w") as f:
        for n, r in enumerate(rows):
            if n:  # the hash of the build.txt that provenance() writes
                r = (*r, hashlib.sha256(f"flags_sha256={FLAGS_SHA}\n".encode()).hexdigest())
            print(*(r if build else r[:5] + r[6:]), sep="\t", file=f)
    return path


FLAGS = b"phase\ttool\tdirectory\tflags\toutput\tinputs\n"
FLAGS_SHA = hashlib.sha256(FLAGS).hexdigest()


def provenance(directory, text=""):
    """build.txt and flags.tsv as build.sh leaves them."""
    os.makedirs(directory, exist_ok=True)
    with open(f"{directory}/flags.tsv", "wb") as f:
        f.write(FLAGS)
    with open(f"{directory}/build.txt", "w") as f:
        f.write(f"{text}flags_sha256={FLAGS_SHA}\n")


WIRING = """header_pin\tpad\tbank\tbit\tdirection\tmux_register\tmux_value\tbase\tplic_irq
1\tA\t0\t28\tout\t0x1000\t0x3\t0x3020000\t60
2\tB\t0\t29\tin\t0x1004\t0x3\t0x3020000\t60
"""


def case(name, want, reason="", fault=None, extra=(), boots=1, timeout=20, payload=SHA_K):
    with tempfile.TemporaryDirectory() as tmp:
        hub = os.path.join(tmp, "hub")
        with open(hub, "w") as f:
            f.write("#!/bin/sh\n")
            f.write("exit 1\n" if fault == "hub" else f': >"{tmp}/cycle"\n')
        os.chmod(hub, 0o755)
        board = Board(tmp, fault)
        board.start()
        out = os.path.join(tmp, "out")
        env = dict(
            os.environ, SERIAL=board.serial, HUB="-l 1-1 -p 2", UHUBCTL=hub,
            IMAGES_TSV=images(tmp, name != "old images.tsv"),
            EVIDENCE=os.path.join(tmp, "ev"),
        )
        os.mkdir(os.path.join(tmp, "ev"))
        for c in ("R0", "TX", "TXM"):
            provenance(os.path.join(tmp, c))
        config = extra[extra.index("--config") + 1] if "--config" in extra else "R0"
        if name == "no flags":
            os.unlink(os.path.join(tmp, config, "flags.tsv"))
        if name == "changed flags":
            with open(os.path.join(tmp, config, "flags.tsv"), "a") as f:
                f.write("x\n")
        if name == "old manifest":
            with open(os.path.join(tmp, "ev", "manifest.tsv"), "w") as f:
                f.write("\t".join(OLD_HEADER) + "\n" + "\t".join(["x"] * len(OLD_HEADER)) + "\n")
        if name != "no wiring":
            with open(os.path.join(tmp, "ev", "wiring.tsv"), "w") as f:
                f.write(WIRING)
        cmd = [os.path.join(HERE, "run.sh"), "--mode", "rt-board", "--out", out]
        cmd += ["--boots", str(boots), "--timeout", str(timeout), *extra]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        board.stop = True
        text = r.stdout + r.stderr
        errs = []
        if r.returncode != want:
            errs.append(f"exit {r.returncode}, wanted {want}")
        if reason not in text:
            errs.append(f"no {reason!r} in the output")
        ran = name not in ("bad argument", "unknown config", "unknown mode", "no wiring",
                           "old images.tsv", "no flags", "changed flags") and "no image" not in name
        if not ran and os.path.exists(os.path.join(tmp, "ev", "manifest.tsv")):
            errs.append("the manifest has a row of a run without a boot")
        if ran:
            logs = [f"boot-{i}.log" for i in range(1, boots + 1)]
            if not all(os.path.getsize(os.path.join(out, x)) for x in logs):
                errs.append("a boot log is missing or empty")
            with open(os.path.join(tmp, "ev", "manifest.tsv")) as f:
                rows = f.read().splitlines()
            want_rows = 3 if name == "old manifest" else 2
            if len(rows) != want_rows or len(set(x.count("\t") for x in rows)) != 1:
                errs.append("the manifest has no well-formed row")
            elif payload not in rows[-1].split("\t"):
                errs.append("the manifest lacks the hash of the payload")
            elif rows[0].split("\t") != OLD_HEADER + ["flags_sha256"] or rows[-1].split("\t")[-1] != FLAGS_SHA:
                errs.append("the manifest lacks the hash of the flags")
            elif name == "old manifest" and rows[1].split("\t") != ["x"] * len(OLD_HEADER) + ["NA"]:
                errs.append("the row of the old manifest changed")
            else:
                with open(os.path.join(tmp, "ev", "flags", FLAGS_SHA + ".tsv"), "rb") as f:
                    if f.read() != FLAGS:
                        errs.append("the evidence lacks the flags")
        if name == "pass" and not errs:
            again = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if again.returncode != 2 or "already holds" not in again.stderr:
                errs.append("a rerun into the same directory was not refused")
            with open(os.path.join(out, "boot-1.log")) as f:
                log = f.read()
            for tok in ("rtmux.cycles=1 rtmux.hpm=1 rtmux.x=1",
                        "rtmux.fixture=--out=28 rtmux.fixture=--in=29 "
                        "rtmux.fixture=--base=0x3020000 rtmux.fixture=--irq=60",
                        "00001000: 00000003", "00001004: 00000003",
                        "rtmux.fixture=--a rtmux.fixture=b"):
                if tok not in log:
                    errs.append(f"{tok!r} did not reach the guest")
        if name == "status rows" and not errs:
            with open(os.path.join(out, "status.tsv")) as f:
                if f.read() != "create\t0\nresume\t1\n":
                    errs.append("status.tsv does not hold the rows")
        if name == "test pins" and not errs:
            with open(os.path.join(out, "boot-1.log")) as f:
                if "rtmux.fixture=--irq=60" not in f.read():
                    errs.append("the pins did not reach the guest")
        print(f"{'ok  ' if not errs else 'FAIL'} {name}" + "".join(f"; {e}" for e in errs))
        if errs:
            print(text)
        return not errs


def dry_run_order():
    """tm-all: 24 boots, each test three times, the order fixed by the seed."""
    def plan(seed):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, IMAGES_TSV=images(tmp), EVIDENCE=tmp)
            with open(os.path.join(tmp, "wiring.tsv"), "w") as f:
                f.write(WIRING)
            r = subprocess.run(
                [os.path.join(HERE, "run.sh"), "--mode", "tm-all", "--boots", "3",
                 "--seed", seed, "--out", tmp + "/x", "--dry-run"],
                env=env, capture_output=True, text=True)
            return re.findall(r"^run: boot \d+: (\S+)$", r.stdout, re.M)

    a, b, c = plan("1"), plan("1"), plan("2")
    ok = len(a) == 24 and a == b and a != c and all(a.count(x) == 3 for x in a)
    print(f"{'ok  ' if ok else 'FAIL'} tm-all order")
    return ok


def one_compiler():
    """build.sh without a compiler, and install-images.sh with two of them."""
    def sh(script, *args, **env):
        r = subprocess.run([os.path.join(HERE, script), *args], env=dict(os.environ, **env),
                           capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    with tempfile.TemporaryDirectory() as tmp:
        code, text = sh("build.sh", "--config", "R0", CROSS_COMPILE=tmp + "/none-")
        ok = code == 2 and "no compiler" in text
        os.mkdir(tmp + "/card")
        for f in ("fip.bin", "uEnv.txt"):
            open(f"{tmp}/card/{f}", "w").close()
        for c in ("R0", "R0x"):
            os.makedirs(f"{tmp}/img/{c}")
            with open(f"{tmp}/img/{c}/kernel.bin", "w") as f:
                f.write(c)
        for a, b, want, say in (("gcc 1", "gcc 1", 0, "2 configuration(s)"),
                                ("gcc 1", "gcc 2", 2, "built with gcc 2"),
                                ("gcc 1", "", 2, "names no compiler")):
            for c, x in (("R0", a), ("R0x", b)):
                provenance(f"{tmp}/img/{c}", f"config={c}\ncompiler={x}\n")
            code, out = sh("install-images.sh", "--images", tmp + "/img", "--mount", tmp + "/card")
            ok = ok and code == want and say in out
            text += out
        provenance(f"{tmp}/img/R0", "config=R0\ncompiler=gcc 1\n")
        provenance(f"{tmp}/img/R0x", "config=R0x\ncompiler=gcc 1\n")
        os.unlink(f"{tmp}/img/R0x/flags.tsv")
        code, out = sh("install-images.sh", "--images", tmp + "/img", "--mount", tmp + "/card")
        ok = ok and code == 2 and "lacks the flags.tsv" in out
        text += out
    print(f"{'ok  ' if ok else 'FAIL'} one compiler" + ("" if ok else "\n" + text))
    return ok


def installed_build():
    """The manifest describes the build that install-images.sh put on the card.

    Builds A and B of TX come from the same commits and are of the same size, so the
    board prints the same image line for both: only the host can tell them apart.
    """
    def write(path, text, mode=None):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        if mode:
            os.chmod(path, mode)

    def build(root, x):
        """What build.sh leaves for TX, with one flag that tells A from B."""
        image = f"image: config=TX build={TX_BUILD}\n{x}"
        flags = f"{FLAGS.decode()}compile\tgcc\t.\t-D{x}\t-\ta.c\n"
        write(f"{root}/TX/tm_basic.bin", image.ljust(TXSIZE, "."))
        write(f"{root}/TX/flags.tsv", flags)
        write(f"{root}/TX/build.txt", f"config=TX\ncompiler=gcc {x}\nconfig_sha256={x}\n"
              f"flags_sha256={hashlib.sha256(flags.encode()).hexdigest()}\n")

    bad = []
    with tempfile.TemporaryDirectory() as tmp:
        img, card, ev = tmp + "/img", tmp + "/card", tmp + "/ev"
        write(card + "/fip.bin", "fip")
        write(card + "/uEnv.txt", "")
        hub = tmp + "/hub"
        # "during" holds a build that lands while the board boots.
        write(hub, f'#!/bin/sh\n[ ! -d "{tmp}/during" ] || cp -r "{tmp}/during/." "{img}/"\n: >"{tmp}/cycle"\n', 0o755)
        board = Board(tmp, None)
        board.start()
        env = dict(os.environ, SERIAL=board.serial, HUB="-l 1-1 -p 2", UHUBCTL=hub,
                   IMAGES_TSV=img + "/images.tsv", EVIDENCE=ev)
        runs = 0

        def install():
            r = subprocess.run([os.path.join(HERE, "install-images.sh"), "--images", img, "--mount", card],
                               capture_output=True, text=True)
            if r.returncode:
                bad.append(f"install: {r.stderr}")

        def rows():
            if not os.path.exists(ev + "/manifest.tsv"):
                return []
            with open(ev + "/manifest.tsv", newline="") as f:
                return list(csv.DictReader(f, delimiter="\t"))

        def run(why, want, x=None):
            """A run records a row of build x, or with no x is refused before the boot."""
            nonlocal runs
            runs += 1
            out = f"{tmp}/out{runs}"
            before = rows()
            r = subprocess.run([os.path.join(HERE, "run.sh"), *TX, "--out", out, "--timeout", "20"],
                               env=env, capture_output=True, text=True, timeout=120)
            after = rows()
            ok = r.returncode == want
            if x is None:
                ok = ok and after == before and not os.path.exists(out + "/boot-1.log")
            else:
                ok = ok and len(after) == len(before) + 1 and after[:-1] == before and \
                    (after[-1]["compiler"], after[-1]["config_sha256"]) == (f"gcc {x}", x)
                if ok:
                    with open(f"{ev}/flags/{after[-1]['flags_sha256']}.tsv", "rb") as f:
                        table = f.read()
                    ok = f"-D{x}\t".encode() in table and \
                        hashlib.sha256(table).hexdigest() == after[-1]["flags_sha256"]
            if not ok:
                bad.append(f"{why}: exit {r.returncode}, rows {len(before)} -> {len(after)}: "
                           f"{after[len(before):]} {r.stderr.strip()}")

        build(img, "A")
        install()
        run("build A installed", 0, "A")
        build(img, "B")
        run("build B not installed", 2)
        install()
        run("build B installed", 0, "B")
        build(tmp + "/during", "C")
        run("build C lands during the boot", 0, "B")
        os.rename(tmp + "/during", tmp + "/gone")
        install()
        os.unlink(img + "/TX/flags.tsv")
        run("no flags.tsv", 2)
        build(img, "C")
        with open(img + "/images.tsv") as f:
            old = "".join("\t".join(line.split("\t")[:6]).rstrip("\n") + "\n" for line in f)
        write(img + "/images.tsv", old)
        run("images.tsv without the record column", 2)
        board.stop = True
    print(f"{'ok  ' if not bad else 'FAIL'} the manifest names the installed build" + "".join(f"\n      {b}" for b in bad))
    return not bad


def partial_build():
    """A build.sh that fails after it wrote images leaves no build.txt to install them with."""
    def write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)

    with tempfile.TemporaryDirectory() as tmp:
        for f in ("build.sh", "build-flags.py"):
            with open(os.path.join(HERE, f)) as h:
                write(f"{tmp}/rtmux/scripts/milkv-duo/{f}", h.read())
        write(f"{tmp}/bin/x-gcc", "#!/bin/sh\necho gcc 1\n")
        write(f"{tmp}/threadx/ports/risc-v64/gnu/example_build/milkv-duo256m/build.sh",
              '#!/bin/sh\nwhile [ "$1" != --out ]; do shift; done\necho new >"$2/tm_basic.bin"\nexit 1\n')
        write(f"{tmp}/tm/keep", "")
        write(f"{tmp}/ev/wiring.tsv", "")
        img = f"{tmp}/rtmux/build/milkv-duo/images/TX"
        write(img + "/build.txt", "config=TX\ncompiler=gcc 1\n")
        r = subprocess.run([f"{tmp}/rtmux/scripts/milkv-duo/build.sh", "--config", "TX"],
                           env=dict(os.environ, CROSS_COMPILE=f"{tmp}/bin/x-", TM_ROOT=tmp + "/tm",
                                    THREADX_ROOT=tmp + "/threadx", EVIDENCE=tmp + "/ev"),
                           capture_output=True, text=True)
        ok = r.returncode == 2 and os.path.exists(img + "/tm_basic.bin") and \
            not os.path.exists(img + "/build.txt")
    print(f"{'ok  ' if ok else 'FAIL'} a failed build leaves no build.txt" + ("" if ok else "\n" + r.stderr))
    return ok


def refused_install():
    """install-images.sh refuses a later configuration: nothing on the card changes."""
    def tree(d):
        found = {}
        for at, _, files in os.walk(d):
            found[at] = None
            for f in files:
                with open(os.path.join(at, f), "rb") as h:
                    found[os.path.join(at, f)] = h.read(), os.stat(h.fileno()).st_mtime_ns
        return found

    def write(path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def image(c, text, compiler="gcc 1", file="kernel.bin"):
        write(f"{img}/{c}/{file}", text)
        provenance(f"{img}/{c}", f"config={c}\ncompiler={compiler}\n")

    def install():
        r = subprocess.run([os.path.join(HERE, "install-images.sh"), "--images", img, "--mount", card],
                           capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    bad = []
    with tempfile.TemporaryDirectory() as tmp:
        img, card = tmp + "/img", tmp + "/card"
        write(card + "/fip.bin", "fip")
        write(card + "/uEnv.txt", "")
        image("R0", "old")
        image("TX", "image: config=TX build=abc\n")
        code, text = install()
        before = tree(card)
        if code or len(before) != 8:  # the card, two directories, five files
            bad.append(f"first install: exit {code}\n{text}")
        # R0 and a new R0x come before the one that is refused.
        image("R0", "new")
        image("R0x", "new")
        for why, *spoiled in (("built with gcc 2", "TX", "image: config=TX build=abc\n", "gcc 2"),
                              ("names no compiler", "TX", "image: config=TX build=abc\n", ""),
                              ("does not name one build", "TX", "no build line"),
                              ("holds no image", "TY", "-", "gcc 1", "notes.txt")):
            image(*spoiled)
            both = tree(card), tree(img)
            code, text = install()
            if code != 2 or why not in text or (tree(card), tree(img)) != both or both[0] != before:
                bad.append(f"{why}: exit {code}, card changed: {tree(card) != before}\n{text}")
            image("TX", "image: config=TX build=abc\n")
        for f in "notes.txt", "build.txt", "flags.tsv":
            os.unlink(f"{img}/TY/{f}")
        os.rmdir(img + "/TY")
        code, text = install()
        after = tree(card)
        rows = after[card + "/images.tsv"][0].decode().splitlines()
        if code or [r.split("\t")[1] for r in rows] != ["file", "fip.bin", "R0/kernel.bin", "R0x/kernel.bin",
                                                       "TX/kernel.bin"] or \
                after[card + "/R0/kernel.bin"][0] != b"new" or after[card + "/images.tsv"][0] != tree(img)[img + "/images.tsv"][0]:
            bad.append(f"good install: exit {code}\n{text}")
    print(f"{'ok  ' if not bad else 'FAIL'} a refused install changes nothing" + "".join(f"; {b}" for b in bad))
    return not bad


OLD_HEADER = ("run config mode boots seed status rtmux threadx thread_metric compiler "
              "fip_sha256 payload_sha256 initramfs_sha256 config_sha256").split()
TX = ("--config", "TX", "--mode", "tm-basic")
TXM = ("--config", "TXM", "--mode")


def main():
    ok = [
        case("pass", 0, "pass", boots=3,
             extra=("--bootarg", "rtmux.x=1", "--fixture-arg", "--a", "--fixture-arg", "b")),
        case("fail line", 1, "fail", fault="fail"),
        case("case fail under pass", 1, "CASE", fault="case"),
        case("hang", 2, "timeout", fault="hang", timeout=6),
        case("crash", 2, "crash", fault="crash"),
        case("reboot", 2, "unexpected reboot", fault="reboot"),
        case("wrong image", 2, "wrong image", fault="build"),
        case("ThreadX", 0, "pass", extra=TX, payload=SHA_T),
        case("ThreadX, wrong image", 2, "wrong image", fault="build", extra=TX, payload=SHA_T),
        case("ThreadX, no image", 2, "no image of TX", extra=("--config", "TX", "--mode", "m9")),
        case("TXM, Thread-Metric", 0, "pass", extra=(*TXM, "tm-basic"), payload=SHA_M),
        case("TXM, a mode of its own", 0, "pass", extra=(*TXM, "txm-context"), payload=SHA_C),
        case("TXM, no image", 2, "no image of TXM", extra=(*TXM, "txm-protection")),
        case("TXM, no image, dry run", 2, "no image of TXM",
             extra=(*TXM, "txm-protection", "--dry-run")),
        case("TXM, no image of a test", 2, "no image of TXM", extra=(*TXM, "tm-nosuch")),
        case("old images.tsv", 2, "no build column", extra=TX),
        case("two begins", 2, "2 BEGIN", fault="twice"),
        case("counters closed", 2, "scounteren", fault="scounteren"),
        case("short load", 2, "images.tsv says", fault="short"),
        case("missing file", 2, "command failed", fault="nofile"),
        case("hub error", 2, "uhubctl failed", fault="hub"),
        case("bad argument", 2, "would change", extra=("--bootarg", "a;b")),
        case("unknown config", 2, "not on the card", extra=("--config", "R9")),
        case("unknown mode", 2, "not a mode", extra=("--mode", "nosuch")),
        case("no flags", 2, "lacks the flags.tsv"),
        case("changed flags", 2, "lacks the flags.tsv", extra=TX),
        case("old manifest", 0, "pass"),
        case("no wiring", 2, "wiring.tsv"),
        case("status rows", 0, "pass", boots=2, extra=("--mode", "tm-port-test")),
        case("test pins", 0, "pass", extra=("--mode", "tm-interrupt-preemption")),
        dry_run_order(),
        one_compiler(),
        installed_build(),
        partial_build(),
        refused_install(),
    ]
    print(f"run-test: {'PASS' if all(ok) else 'FAIL'} ({sum(ok)}/{len(ok)})")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
