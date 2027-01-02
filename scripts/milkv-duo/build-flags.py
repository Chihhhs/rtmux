#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Record the compiler and linker flags that a build really used.

  build-flags.py wrap --cross <prefix> --dir <tools> --log <log>
      fill <tools> with a toolchain that runs the one of <prefix> and notes in
      <log> every successful gcc, g++, as and ld; print the prefix to build with
  build-flags.py collect --log <log> --out <flags.tsv> [--path <NAME>=<dir>]...
      turn the notes into one table; each <dir> is written as $NAME

Each row of flags.tsv is one set of flags: phase, tool, directory it ran in,
flags, output and inputs. Compilations that share their flags share a row. A
link has a row per output, with its inputs in the order the linker got them.
Exit status: 0 done, 2 no toolchain, or notes that name no compilation or link.
"""

import argparse
import os
import re
import shlex
import shutil
import sys

WRAPPED = ("gcc", "g++", "c++", "as", "ld", "ld.bfd")
# Options whose value is the next argument, which is therefore not an input.
TAKES_VALUE = {
    "-o", "-I", "-isystem", "-idirafter", "-iquote", "-include", "-imacros", "-D", "-U",
    "-T", "-MF", "-MT", "-MQ", "-L", "-l", "-x", "-u", "-z", "-e", "-m", "-Map", "-h",
    "-soname", "-rpath", "--defsym", "--wrap", "-Xlinker", "-Xassembler", "--param",
}
INPUT = re.compile(r"\.(c|S|s|o|a|so(\.\d+)*)$")


def die(msg):
    print(f"build-flags: {msg}", file=sys.stderr)
    sys.exit(2)


def wrap(args):
    gcc = shutil.which(args.cross + "gcc")
    if not gcc:
        die(f"no compiler {args.cross}gcc")
    bindir, prefix = os.path.dirname(os.path.abspath(gcc)), os.path.basename(args.cross)
    tools, log = os.path.abspath(args.dir), os.path.abspath(args.log)
    os.makedirs(tools, exist_ok=True)
    os.makedirs(log, exist_ok=True)
    for name in os.listdir(bindir):
        if not name.startswith(prefix):
            continue
        tool, real, new = name[len(prefix):], os.path.join(bindir, name), os.path.join(tools, name)
        if tool not in WRAPPED and not re.fullmatch(r"gcc-[\d.]+", tool):
            os.symlink(real, new)
            continue
        with open(new, "w") as f:
            f.write("#!/bin/sh\n"
                    f'{shlex.quote(real)} "$@" || exit\n'
                    f"note=$(mktemp {shlex.quote(log)}/XXXXXXXXXX) || exit\n"
                    f"printf '%s\\0' {shlex.quote(tool)} \"$PWD\" \"$@\" >\"$note\"\n")
        os.chmod(new, 0o755)
    print(os.path.join(tools, prefix))


def parse(tool, argv):
    """(phase, flags, output, inputs) of a command, or None if it built nothing."""
    flags, inputs, out = [], [], None
    it = iter(argv)
    for a in it:
        if a == "-o":
            out = next(it, None)
        elif a.startswith("-o") and len(a) > 2:
            out = a[2:]
        elif a in ("-MF", "-MT", "-MQ"):
            next(it, None)  # names this object's dependency file
        elif a in TAKES_VALUE:
            value = next(it, None)
            flags += [a] if value is None else [a, value]
        elif not a.startswith("-") and INPUT.search(a):
            inputs.append(a)
        else:
            # Every link names its own map; that it has one is what counts.
            flags.append(re.sub(r"^(-Wl,(?:.*,)?-Map[,=])[^,]+", r"\1<map>", a))
    # Version queries and the feature probes of a configuration step.
    if not inputs or out == "/dev/null" or all(i == "/dev/null" for i in inputs):
        return None
    if tool.startswith("ld"):
        phase = "link"
    elif "-E" in flags:
        phase = "preprocess"
    elif tool == "as" or ("-c" in flags and all(i.endswith((".s", ".S")) for i in inputs)):
        phase = "assemble"
    elif "-c" in flags or "-S" in flags:
        phase = "compile"
    elif any(i.endswith((".c", ".s", ".S")) for i in inputs):
        phase = "compile+link"
    else:
        phase = "link"
    return phase, flags, out, inputs


def collect(args):
    paths = []
    for p in args.path:
        name, _, at = p.partition("=")
        # A directory may be reached by more than one spelling.
        for spelling in {os.path.abspath(at), os.path.realpath(at)}:
            paths.append((spelling, "$" + name))
    paths.sort(key=lambda p: len(p[0]), reverse=True)

    def named(s):
        for at, name in paths:
            # Not the start of a longer name, such as rtmux in rtmux-flags.
            s = re.sub(re.escape(at) + r"(?![\w.+-])", lambda _: name, s)
        if "\t" in s or "\n" in s:
            die(f"an argument holds a tab or a newline: {s!r}")
        return s

    rows = {}
    for note in os.listdir(args.log):
        with open(os.path.join(args.log, note), "rb") as f:
            words = f.read().decode("utf-8", "surrogateescape").split("\0")
        if len(words) < 3 or words.pop() != "":
            die(f"incomplete note {note}")
        tool, cwd, argv = words[0], words[1], words[2:]
        expanded = []
        for a in argv:
            if a.startswith("@") and os.path.isfile(os.path.join(cwd, a[1:])):
                with open(os.path.join(cwd, a[1:])) as f:
                    expanded += shlex.split(f.read())
            else:
                expanded.append(a)
        command = parse(tool, expanded)
        if not command:
            continue
        phase, flags, out, inputs = command
        inputs = [named(i) for i in inputs]
        linked = "link" in phase
        key = (phase, tool, named(cwd), named(shlex.join(flags)),
               named(out or "a.out") if linked else "-")
        if linked:
            rows[key] = inputs
        else:
            rows.setdefault(key, set()).update(inputs)

    phases = {k[0] for k in rows}
    if not phases & {"compile", "compile+link"}:
        die("the notes name no compilation")
    if not phases & {"link", "compile+link"}:
        die("the notes name no link")
    with open(args.out, "w", encoding="utf-8", errors="surrogateescape") as f:
        print("phase", "tool", "directory", "flags", "output", "inputs", sep="\t", file=f)
        for key in sorted(rows):
            inputs = rows[key]
            if isinstance(inputs, set):
                inputs = sorted(inputs)
            print(*key, shlex.join(inputs), sep="\t", file=f)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(required=True)
    w = sub.add_parser("wrap")
    w.add_argument("--cross", required=True)
    w.add_argument("--dir", required=True)
    w.add_argument("--log", required=True)
    w.set_defaults(run=wrap)
    c = sub.add_parser("collect")
    c.add_argument("--log", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--path", action="append", default=[])
    c.set_defaults(run=collect)
    args = p.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
