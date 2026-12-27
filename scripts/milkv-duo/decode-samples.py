#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Decode the sample records that a fixture prints (rt-record.h, record.c).

usage: decode-samples.py [--count <n>] <boot log> [<output.tsv>]

Every block's CRC-32 has to match, and the number of records has to be the one
announced, and <n> when that is given. The sequence numbers have to run from 0
without a gap or a repeat. Exit 0 when they do, 2 when anything is missing.
"""

import argparse
import base64
import binascii
import re
import struct
import sys

NONE = 0xFFFFFFFF
RECORD = struct.Struct("<5I")
FIELDS = ("seq", "d1", "d2", "d2b", "d3")
BLOCK = 4096


class Invalid(Exception):
    pass


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().replace("\r", "")


def decode(text, name="log"):
    """All record sets of a log: a list of (header dict, list of 5-tuples)."""
    sets, head, data, part = [], None, None, None
    for line in text.split("\n"):
        if line.startswith("RECORDS begin "):
            if head:
                raise Invalid(f"{name}: records began twice")
            head = dict(x.split("=", 1) for x in line.split()[2:] if "=" in x)
            if not {"metric", "variant", "count", "warmup", "unit"} <= set(head):
                raise Invalid(f"{name}: bad header: {line}")
            data, part, blocks = bytearray(), bytearray(), 0
        elif not head:
            continue
        elif re.fullmatch(r"R [A-Za-z0-9+/]+={0,2}", line):
            try:
                part += base64.b64decode(line[2:], validate=True)
            except binascii.Error as e:
                raise Invalid(f"{name}: block {blocks}: {e}") from e
        elif m := re.fullmatch(r"C (\d+) ([0-9a-f]{8})", line):
            if int(m.group(1)) != blocks:
                raise Invalid(f"{name}: block {m.group(1)} where {blocks} was due")
            if binascii.crc32(part) != int(m.group(2), 16):
                raise Invalid(f"{name}: block {blocks} has a bad CRC")
            data += part
            part, blocks = bytearray(), blocks + 1
        elif m := re.fullmatch(r"RECORDS end metric=(\S+) blocks=(\d+)", line):
            want = int(head["count"])
            if m.group(1) != head["metric"] or int(m.group(2)) != blocks or part:
                raise Invalid(f"{name}: the end line does not match: {line}")
            if len(data) != want * RECORD.size:
                raise Invalid(f"{name}: {len(data) / RECORD.size:g} records, "
                              f"{want} announced")
            sets.append((head, list(RECORD.iter_unpack(data))))
            head = None
    if head:
        raise Invalid(f"{name}: the records of {head['metric']} end early")
    return sets


def check_sequence(records, name="log"):
    for i, r in enumerate(records):
        if r[0] != i:
            what = "repeats" if r[0] < i else "is missing before"
            raise Invalid(f"{name}: sequence number {min(i, r[0])} {what} record {i}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int)
    ap.add_argument("log")
    ap.add_argument("output", nargs="?")
    a = ap.parse_args()
    try:
        sets = decode(read_text(a.log), a.log)
        if not sets:
            raise Invalid(f"{a.log}: no records")
        for head, rec in sets:
            check_sequence(rec, a.log)
            if a.count is not None and len(rec) != a.count:
                raise Invalid(f"{a.log}: {len(rec)} records, wanted {a.count}")
    except (Invalid, OSError) as e:
        print(f"decode-samples: {e}", file=sys.stderr)
        return 2
    out = open(a.output, "w", encoding="utf-8") if a.output else sys.stdout
    print("metric", "variant", "unit", *FIELDS, sep="\t", file=out)
    for head, rec in sets:
        key = (head["metric"], head["variant"], head["unit"])
        for r in rec:
            print(*key, *("" if v == NONE else v for v in r), sep="\t", file=out)
    if a.output:
        out.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
