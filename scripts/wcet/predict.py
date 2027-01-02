#!/usr/bin/env python3
# RTMux is freely redistributable under the Apache License. See the file
# "LICENSE" for information on usage and redistribution of this file.
#
# SPDX-License-Identifier: Apache-2.0
"""Predict every key of an option from the baseline and its deltas (task N).

usage: predict.py --baseline baseline.tsv --plan plan.tsv --decomposition d.tsv
                  --costs calib.tsv --deltas deltas-<option>.tsv --out p.tsv
                  [--cycles-per-tick <n>] [--config R0]
       predict.py --check p.tsv --matrix matrix.tsv --config R1 --out verdict.tsv

decomposition: config load metric variant test component invocations cost; a
key's components times their costs are the cycles of one operation (for a metric
that counts something, the cost is 1). Only the rows of --config count, or those
of its +i twin, which is the one that can be traced; it is an error when there
are none, or both. deltas: load metric variant test component
d_invocations cost source, where * stands for any key and cost is `-` (as before),
a number, or calib:<class>.

A throughput becomes baseline * cycles / predicted cycles, anything else moves by
the difference. A key that no delta touches is written as unchanged. Changes at
or below max(2 * MAD, one unit) are noise.

--check compares the changes: |d_obs - d_pred| <= 0.15 |d_pred|. Where the
prediction is noise the observed change has to be, too, and a predicted zero
needs an observed one.

Exit 0 written and, with --check, every key within the rule; 1 one is not; 2 bad
input, such as a delta that touches no key.
"""

import argparse

import tables as t

KEY = ("load", "metric", "variant", "test", "build")
OUT = ("config",) + KEY + ("unit", "statistic", "baseline", "predicted", "d_pred",
                           "threshold", "kind", "sources")
LIMIT = 0.15


def index(rows, what):
    out = {}
    for r in rows:
        k = tuple(r[c] for c in KEY)
        if k in out:
            raise t.Invalid(f"{what} has {' '.join(k)} twice")
        out[k] = r
    return out


def noise(b):
    mad = t.number(b["mad_p50"], "mad_p50")
    if b["mad_p50_kind"] == "rel":
        mad *= abs(t.number(b["p50"], "p50"))
    return max(2 * mad, 1)


def predict(a):
    plan = t.read(a.plan, ("config",) + KEY + ("applicable",))
    base = index([r for r in t.read(a.baseline, ("config",) + KEY + (
        "status", "unit", "p50", "mad_p50", "mad_p50_kind"))
        if r["config"] == a.config and r["status"] == "ok"], a.baseline)
    costs = {}
    for r in t.read(a.costs, ("class", "median")):
        costs[r["class"]] = max(costs.get(r["class"], 0), t.number(r["median"], r["class"]))
    parts = {}
    rows = t.read(a.decomposition, ("config",) + KEY[:4] + ("component", "invocations", "cost"))
    twins = {r["config"] for r in rows} & {a.config, a.config + "+i"}
    if len(twins) != 1:
        raise t.Invalid(f"{a.decomposition} has {'both builds' if twins else 'no rows'} "
                        f"of {a.config}")
    for r in (r for r in rows if r["config"] in twins):
        what = f"{a.decomposition}: {r['component']}"
        mine = parts.setdefault(tuple(r[c] for c in KEY[:4]), {})
        if r["component"] in mine:
            raise t.Invalid(f"{what} is twice in {r['metric']} {r['test']}")
        mine[r["component"]] = (t.number(r["invocations"], what), t.number(r["cost"], what))
    deltas = t.read(a.deltas, KEY[:4] + ("component", "d_invocations", "cost", "source"))
    used, rows = set(), []
    keys = [k for k in plan if k["config"] == a.config and k["applicable"] == "yes"]
    if not keys:
        raise t.Invalid(f"{a.plan} has no key of {a.config}")
    for k in keys:
        b = base.get(tuple(k[c] for c in KEY))
        if not b:
            raise t.Invalid(f"{a.baseline} lacks {' '.join(k[c] for c in KEY)}")
        row = {c: k[c] for c in KEY}
        row.update(config=a.config, unit=b["unit"], statistic="p50", baseline=b["p50"])
        mine = [(i, d) for i, d in enumerate(deltas)
                if all(d[c] in ("*", k[c]) for c in KEY[:4])]
        comp = parts.get(tuple(k[c] for c in KEY[:4]), {})
        hit, new = [], dict(comp)
        for i, d in mine:
            c = d["component"]
            if c not in comp:
                if "*" in (d["metric"], d["variant"], d["test"], d["load"]):
                    continue  # a delta for all keys, and this one has no such part
                raise t.Invalid(f"{a.decomposition}: no {c} in {' '.join(k[x] for x in KEY[:4])}")
            if c in hit:
                raise t.Invalid(f"{a.deltas}: two deltas for {c} of {k['metric']} {k['test']}")
            if d["source"] in ("", "-"):
                raise t.Invalid(f"{a.deltas}: {c} has no source")
            used.add(i)
            hit.append(c)
            n = new[c][0] + t.number(d["d_invocations"], f"{a.deltas}: {c}")
            if n < 0:
                raise t.Invalid(f"{a.deltas}: {c} would run {n} times")
            cost = new[c][1]
            if d["cost"].startswith("calib:"):
                if d["cost"][6:] not in costs:
                    raise t.Invalid(f"{a.costs}: no class {d['cost'][6:]}")
                cost = costs[d["cost"][6:]]
            elif d["cost"] != "-":
                cost = t.number(d["cost"], f"{a.deltas}: {c}")
            new[c] = (n, cost)
            row["sources"] = "; ".join(x for x in (row.get("sources"), d["source"]) if x)
        if b["p50"] == "NA":
            row.update(predicted="NA", d_pred="NA", threshold="NA", kind="unchanged")
            if hit:
                raise t.Invalid(f"{' '.join(k[x] for x in KEY)} has no baseline to change")
            rows.append(row)
            continue
        p50, limit = t.number(b["p50"], "p50"), noise(b)
        was, now = (sum(n * c for n, c in x.values()) for x in (comp, new))
        if not hit or was == now:
            value, kind = p50, "unchanged"
        elif k["metric"] == "M1":
            if was <= 0 or now <= 0:
                raise t.Invalid(f"{k['test']}: the cycles of an operation are not positive")
            value, kind = p50 * was / now, "change"
        else:
            diff = now - was
            if b["unit"] == "time tick":
                if not a.cycles_per_tick:
                    raise t.Invalid("M3 changes, so --cycles-per-tick is needed")
                diff /= a.cycles_per_tick
            value, kind = p50 + diff, "change"
        if kind == "change" and abs(value - p50) <= limit:
            kind = "noise"
        if value == 0:
            kind = "zero"
        row.update(predicted=value, d_pred=value - p50, threshold=limit, kind=kind)
        rows.append(row)
    if len(used) != len(deltas):
        lost = [d["component"] for i, d in enumerate(deltas) if i not in used]
        raise t.Invalid(f"{a.deltas}: these deltas touch no key: {', '.join(lost)}")
    t.write(a.out, OUT, rows)
    print(f"predict: {len(rows)} keys, {sum(r['kind'] == 'change' for r in rows)} change")
    return 0


def check(a):
    seen = index([r for r in t.read(a.matrix, ("config",) + KEY + ("status", "p50"))
                  if r["config"] == a.config], a.matrix)
    rows, bad = [], 0
    for p in t.read(a.check, OUT):
        o = seen.get(tuple(p[c] for c in KEY))
        if not o or o["status"] != "ok":
            raise t.Invalid(f"{a.matrix} lacks {a.config} {' '.join(p[c] for c in KEY)}")
        if p["predicted"] == "NA":
            ok, d = o["p50"] == "NA", "NA"
        elif o["p50"] == "NA":
            ok, d = False, "NA"
        else:
            value = t.number(o["p50"], "p50")
            d, want = value - float(p["baseline"]), float(p["d_pred"])
            if p["kind"] == "zero":
                ok = value == 0
            elif p["kind"] == "change":
                ok = abs(d - want) <= LIMIT * abs(want)
            else:
                ok = abs(d) <= float(p["threshold"])
        bad += not ok
        rows.append({**{c: p[c] for c in KEY}, "config": a.config, "kind": p["kind"],
                     "d_pred": p["d_pred"], "d_obs": d, "verdict": "pass" if ok else "fail"})
    t.write(a.out, ("config",) + KEY + ("kind", "d_pred", "d_obs", "verdict"), rows)
    if bad:
        raise t.Failed(f"{bad} of {len(rows)} predictions are outside the rule, see {a.out}")
    print(f"predict: {len(rows)} predictions hold")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    for x in ("baseline", "plan", "decomposition", "costs", "deltas", "check", "matrix"):
        ap.add_argument(f"--{x}")
    ap.add_argument("--out", required=True)
    ap.add_argument("--config", default="R0")
    ap.add_argument("--cycles-per-tick", type=float)
    a = ap.parse_args()
    need = ("matrix",) if a.check else ("baseline", "plan", "decomposition", "costs", "deltas")
    for x in need:
        if not getattr(a, x):
            ap.error(f"--{x} is required")
    return check(a) if a.check else predict(a)


if __name__ == "__main__":
    t.run(main)
