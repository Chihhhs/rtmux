#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Test build-flags.py with a toolchain of stubs. No compiler is needed."""

import csv
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def tool(*args):
    return subprocess.run([sys.executable, os.path.join(HERE, "build-flags.py"), *args],
                          capture_output=True, text=True)


def build(tmp, commands, name):
    """The flags.tsv of <commands>, run through a wrapped toolchain."""
    real, src = f"{tmp}/{name}/real/bin", f"{tmp}/{name}/src"
    os.makedirs(real)
    os.makedirs(src)
    for t in ("gcc", "ld", "nm"):
        with open(f"{real}/x-{t}", "w") as f:
            # A stub that fails when asked to, so that a failed command is seen.
            f.write('#!/bin/sh\nfor a; do [ "$a" != -fail ] || exit 1; done\n')
        os.chmod(f"{real}/x-{t}", 0o755)
    tools, log, out = f"{tmp}/{name}/tools", f"{tmp}/{name}/log", f"{tmp}/{name}/flags.tsv"
    wrapped = tool("wrap", "--cross", real + "/x-", "--dir", tools, "--log", log).stdout.strip()
    assert wrapped == tools + "/x-", wrapped
    assert os.path.islink(wrapped + "nm"), "a tool that takes no flags is wrapped"
    statuses = [subprocess.run([wrapped + c[0], *c[1:]], cwd=src).returncode for c in commands]
    r = tool("collect", "--log", log, "--out", out, "--path", f"SRC={src}")
    if r.returncode:
        return r.returncode, r.stderr, statuses
    with open(out, newline="") as f:
        return 0, list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)), statuses


def main():
    ok = True

    def check(name, holds, detail=""):
        nonlocal ok
        ok = ok and holds
        print(f"{'ok  ' if holds else 'FAIL'} {name}" + ("" if holds else f"; {detail}"))

    with tempfile.TemporaryDirectory() as tmp:
        c = ["gcc", "-O2", "-DNAME=\"a b\"", "-MMD", "-MF", "a.d", "-c"]
        commands = [
            [*c, "-o", "a.o", "a.c"],
            ["gcc", "-O2", "-DNAME=\"a b\"", "-MMD", "-MF", "b.d", "-c", "-o", "b.o", "b.c"],
            [*c, "-ffixed-tp", "-o", "k.o", "k.c"],  # one component has a flag more
            ["gcc", "-D__ASSEMBLY__", "-c", "-o", "s.o", "s.S"],
            ["ld", "-T", "k.ld", "-o", "k.elf", "z.o", "a.o"],
            ["gcc", "-nostdlib", "-Wl,-z,now,-Map,u.map", "-o", "u.elf", "a.o", "b.o"],
            ["gcc", "--version"],
            ["gcc", "-Werror", "-c", "-o", "/dev/null", "probe.c"],
            ["gcc", "-fail", "-c", "-o", "f.o", "f.c"],
        ]
        code, rows, statuses = build(tmp, commands, "one")
        check("a failed command fails and the rest do not", statuses == [0] * 8 + [1], statuses)
        assert code == 0, rows
        by = {(r["phase"], r["flags"], r["output"]): r["inputs"] for r in rows}
        want = {
            ("compile", "-O2 '-DNAME=\"a b\"' -MMD -c", "-"): "a.c b.c",
            ("compile", "-O2 '-DNAME=\"a b\"' -MMD -c -ffixed-tp", "-"): "k.c",
            ("assemble", "-D__ASSEMBLY__ -c", "-"): "s.S",
            ("link", "-T k.ld", "k.elf"): "z.o a.o",
            ("link", "-nostdlib '-Wl,-z,now,-Map,<map>'", "u.elf"): "a.o b.o",
        }
        check("flags grouped, probes and failures left out, link order kept", by == want, by)
        check("directory written by name", {r["directory"] for r in rows} == {"$SRC"}, rows)

        code, again, _ = build(tmp, [commands[i] for i in (1, 0, 2, 3, 4, 5)], "two")
        with open(f"{tmp}/one/flags.tsv", "rb") as a, open(f"{tmp}/two/flags.tsv", "rb") as b:
            check("the same flags give the same file, whatever the order", a.read() == b.read())

        changed = [[w.replace("-O2", "-O3") for w in x] for x in commands[:6]]
        code, other, _ = build(tmp, changed, "three")
        check("another configuration gives another table", code == 0 and other != rows, other)

        code, text, _ = build(tmp, [["gcc", "--version"]], "none")
        check("no compilation is an error", code == 2 and "no compilation" in text, text)
        code, text, _ = build(tmp, commands[:4], "nolink")
        check("no link is an error", code == 2 and "no link" in text, text)
        r = tool("wrap", "--cross", tmp + "/none-", "--dir", tmp + "/t", "--log", tmp + "/l")
        check("no compiler is an error", r.returncode == 2 and "no compiler" in r.stderr, r.stderr)

    print(f"build-flags-test: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
