#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Check wiring.tsv against the vendor DTB (task C).

usage: check-wiring.py --dts <vendor.dts> --wiring <wiring.tsv> [--log <boot log>]
                       [--no-readback]

wiring.tsv has one `out` row and one `in` row with the columns
  header_pin pad bank bit direction mux_register mux_value base plic_irq
  trigger idle_voltage document analyzer_channel
run.sh sets the pin mux in U-Boot before gpio-loopback and reads it back with
md.l, so the readbacks are in that run's log: raw/C/boot-1.log beside wiring.tsv
unless --log names another. --no-readback checks a wiring before it is used.

Exit 0 when the wiring agrees with the DTB and the readbacks, 1 when it does
not, 2 when a file, row, column or readback is missing.
"""

import argparse
import csv
import os
import re
import sys

COLUMNS = ("header_pin", "pad", "bank", "bit", "direction", "mux_register", "mux_value",
           "base", "plic_irq", "trigger", "idle_voltage", "document", "analyzer_channel")
# docs/milkv-duo.md: UART0 and its ground.
RESERVED_PINS = {"16", "17", "18"}


class Incomplete(Exception):
    pass


def parse_dts(text):
    """Tree of (name, props, children) for dtc's own output."""
    root = ("", {}, [])
    stack = [root]
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    for m in re.finditer(r'((?:[\w,.+-]+:\s*)*)([\w,.+@/-]+)\s*\{|\}\s*;|'
                         r'([\w,.+#?-]+)\s*(?:=\s*((?:"[^"]*"|[^;"])*))?;', text):
        if m.group(2):
            node = (m.group(2), {}, [])
            stack[-1][2].append(node)
            stack.append(node)
        elif m.group(3):
            stack[-1][1][m.group(3)] = (m.group(4) or "").strip()
        elif len(stack) > 1:
            stack.pop()
    return root


def cells(value):
    return [int(x, 0) for g in re.findall(r"<([^>]*)>", value or "") for x in g.split()]


def banks(node, ac=2, sc=1):
    """{base: irq} of every DesignWare GPIO controller."""
    found = {}
    name, props, children = node
    if '"snps,dw-apb-gpio"' in props.get("compatible", ""):
        reg = cells(props.get("reg"))
        base = 0
        for c in reg[:ac]:
            base = base << 32 | c
        for _, p, _ in children:
            if "snps,dw-apb-gpio-port" in p.get("compatible", "") and p.get("interrupts"):
                found[base] = cells(p["interrupts"])[0]
    ac = (cells(props.get("#address-cells")) or [2])[0]
    sc = (cells(props.get("#size-cells")) or [1])[0]
    for c in children:
        found.update(banks(c, ac, sc))
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--dts", required=True)
    ap.add_argument("--wiring", required=True)
    ap.add_argument("--log")
    ap.add_argument("--no-readback", action="store_true")
    args = ap.parse_args()
    bad = []
    try:
        with open(args.dts) as f:
            gpio = banks(parse_dts(f.read()))
        if not gpio:
            raise Incomplete("the DTB has no snps,dw-apb-gpio bank with a port interrupt")
        with open(args.wiring, newline="") as f:
            rows = list(csv.DictReader(f, delimiter="\t"))
        for r in rows:
            for c in COLUMNS:
                if not (r.get(c) or "").strip():
                    raise Incomplete(f"wiring.tsv: no {c} in the {r.get('direction')} row")
        by = {r["direction"]: r for r in rows}
        if len(rows) != 2 or set(by) != {"in", "out"}:
            raise Incomplete("wiring.tsv needs exactly one `in` and one `out` row")
        i, o = by["in"], by["out"]
        num = lambda r, k: int(r[k], 0)

        if (i["bank"], num(i, "base")) != (o["bank"], num(o, "base")):
            bad.append("the two pins are not on one bank")
        if num(i, "bit") == num(o, "bit"):
            bad.append("the two pins are the same bit")
        for r in rows:
            if not 0 <= num(r, "bit") < 32:
                bad.append(f"bit {r['bit']} is outside the bank")
            if r["header_pin"] in RESERVED_PINS:
                bad.append(f"header pin {r['header_pin']} belongs to the console")
            irq = gpio.get(num(r, "base"))
            if irq is None:
                bad.append(f"no GPIO bank at {r['base']} in the DTB")
            elif irq != num(r, "plic_irq"):
                bad.append(f"PLIC interrupt {r['plic_irq']}, the DTB says {irq}")
        if not args.no_readback:
            log = args.log or os.path.join(os.path.dirname(args.wiring), "raw/C/boot-1.log")
            with open(log, encoding="utf-8", errors="replace") as f:
                log = f.read()
            seen = {int(a, 16): int(b, 16) for a, b in
                    re.findall(r"^([0-9a-f]{8,16}): ([0-9a-f]{8})\b", log.replace("\r", ""), re.M)}
            for r in rows:
                got = seen.get(num(r, "mux_register"))
                if got is None:
                    raise Incomplete(f"no readback of mux register {r['mux_register']}")
                if got != num(r, "mux_value"):
                    bad.append(f"mux {r['mux_register']} reads {got:#x}, wanted {r['mux_value']}")
    except (Incomplete, OSError, ValueError) as e:
        print(f"check-wiring: {e}", file=sys.stderr)
        return 2
    for b in bad:
        print(f"check-wiring: {b}")
    if args.no_readback:
        # Both readbacks are part of the gate, so this is never a PASS.
        print("check-wiring: the mux readbacks were not checked")
        return 1 if bad else 2
    print(f"check-wiring: {'FAIL' if bad else 'PASS'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
