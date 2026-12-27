# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""What the scripts of the latency bound share: TSV tables and exit codes.

Exit 1 (Failed) is a check that did not hold, exit 2 (Invalid) input that is
missing or cannot be used. A line of a table that starts with # is a comment.
"""

import csv
import math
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


def number(s, what):
    try:
        x = float(s)
    except (TypeError, ValueError):
        x = math.nan
    if not math.isfinite(x):
        raise Invalid(f"{what}: {s!r} is not a number")
    return int(x) if x == int(x) else x


def show(x):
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
