# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""What the scripts of the latency bound share: TSV tables and exit codes.

Exit 1 (Failed) is a check that did not hold, exit 2 (Invalid) input that is
missing or cannot be used. A line of a table that starts with # is a comment.
"""

import csv
import fractions
import hashlib
import math
import re
import struct
import sys


class Failed(Exception):
    pass


class Invalid(Exception):
    pass


def read(path, columns, optional=()):
    """The rows of a TSV as dicts; every named column has to be there."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            rd = csv.DictReader((x for x in f if not x.startswith("#")), delimiter="\t")
            missing = set(columns) - set(rd.fieldnames or ())
            if missing:
                raise Invalid(f"{path}: no column {', '.join(sorted(missing))}")
            rows = list(rd)
    except OSError as e:
        raise Invalid(str(e)) from e
    for r in rows:
        if None in r or None in r.values():
            raise Invalid(f"{path}: a row has another number of columns: {list(r.values())}")
        for c in optional:
            r.setdefault(c, "-")
    return rows


def loaded_sha(path, build_id=""):
    """SHA-256 of what an ELF puts in memory: code, constants, data and layout.

    Two builds of the same code agree in it and differ in the SHA-256 of the file:
    the debug sections, which are not loaded, have the path of the tree, and the
    kernel has build_id, the commit, as a string. That string alone counts as a
    placeholder, and only if the read-only data has it as a whole string exactly once:
    with a second one nothing says which is the field, and both count as they are. Any
    other byte, size, address or flag of a loaded section or segment makes a
    difference, as a constant can steer a loop and an address a cache set.
    """
    with open(path, "rb") as f:
        d = f.read()
    try:
        if d[:6] != b"\x7fELF\x02\x01":
            raise Invalid(f"{path}: not a 64-bit little-endian ELF file")
        entry, phoff, shoff = struct.unpack_from("<3Q", d, 24)
        phsize, phnum, shsize, shnum, names = struct.unpack_from("<5H", d, 54)
        sections = [struct.unpack_from("<2I6Q", d, shoff + i * shsize) for i in range(shnum)]
        ident = re.compile(rb"(?<![^\0])" + re.escape(build_id.encode()) + rb"(?=\0)")
        fields = [(s[4] + m.start(), s[4] + m.end()) for s in sections
                  if build_id and s[1] != 8 and s[2] & 7 == 2  # SHF_ALLOC alone of W, A, X
                  for m in ident.finditer(d[s[4]:s[4] + s[5]])]
        h = hashlib.sha256(struct.pack("<Q", entry))
        for i in range(phnum):
            kind, flags, _, va, pa, size, room, align = struct.unpack_from(
                "<2I6Q", d, phoff + i * phsize)
            h.update(struct.pack("<2I5Q", kind, flags, va, pa, size, room, align))
        for name, kind, flags, at, offset, size, _, align in sections:
            if not flags & 2:  # SHF_ALLOC
                continue
            name += sections[names][4]
            what = b"" if kind == 8 else d[offset:offset + size]  # SHT_NOBITS
            if kind != 8 and len(what) != size:
                raise Invalid(f"{path}: a section ends after the file")
            if len(fields) == 1 and offset <= fields[0][0] < offset + size:
                a, b = (x - offset for x in fields[0])
                what = what[:a] + b"?" * (b - a) + what[b:]
            h.update(d[name:d.index(b"\0", name) + 1])
            h.update(struct.pack("<I4Q", kind, flags, at, size, align) + what)
    except (struct.error, IndexError, ValueError) as e:
        raise Invalid(f"{path}: a broken ELF file: {e}") from e
    return h.hexdigest()


def allocated(path):
    """The bytes of each loaded segment of an ELF file."""
    with open(path, "rb") as f:
        d = f.read()
    off, = struct.unpack_from("<Q", d, 32)
    size, n = struct.unpack_from("<2H", d, 54)
    heads = [struct.unpack_from("<2I6Q", d, off + k * size) for k in range(n)]
    return [d[h[2]:h[2] + h[5]] for h in heads if h[0] == 1]


def number(s, what):
    try:
        x = float(s)
    except (TypeError, ValueError):
        x = math.nan
    if not math.isfinite(x):
        raise Invalid(f"{what}: {s!r} is not a number")
    return int(x) if x == int(x) else x


def exact(s, what):
    """The value that a table writes, without the rounding of a float.

    A float stands for the shortest decimal that gives it, which is what was written.
    """
    try:
        if "/" in str(s) and not isinstance(s, fractions.Fraction):
            raise ValueError
        x = fractions.Fraction(s if isinstance(s, (int, fractions.Fraction)) else str(s).strip())
    except (ValueError, ZeroDivisionError) as e:
        raise Invalid(f"{what}: {s!r} is not a number") from e
    return int(x) if x.denominator == 1 else x


PLACES = 6  # of a cycle, in what show() writes of an exact value


def show(x):
    """How a table writes x. A Fraction is an exact cost or bound: it is rounded up."""
    if isinstance(x, fractions.Fraction):
        n = math.ceil(x * 10 ** PLACES)
        text = f"{'-' * (n < 0)}{abs(n) // 10 ** PLACES}.{abs(n) % 10 ** PLACES:0{PLACES}d}"
        return text.rstrip("0").rstrip(".")
    if isinstance(x, float):
        return str(int(x)) if x == int(x) else f"{x:.6g}"
    return str(x)


def write(path, columns, rows):
    with open(path, "w", encoding="utf-8") as f:
        print(*columns, sep="\t", file=f)
        for r in rows:
            print(*(show(r.get(c, "-")) for c in columns), sep="\t", file=f)


def run(main):
    name = sys.argv[0].rsplit("/", 1)[-1].removesuffix(".py")
    try:
        sys.exit(main())
    except Failed as e:
        print(f"{name}: FAIL {e}", file=sys.stderr)
        sys.exit(1)
    except (Invalid, OSError) as e:
        print(f"{name}: {e}", file=sys.stderr)
        sys.exit(2)
