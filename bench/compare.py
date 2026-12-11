#!/usr/bin/env python3
"""Compare two benchmark result files: python3 -I compare.py results/A.jsonl results/B.jsonl"""
import collections, json, sys

GROUPS = ["cloud_ok", "cloud_failed", "not_found", "control"]


def load(p):
    return {r["id"]: r for r in (json.loads(l) for l in open(p))}


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    a, b = load(sys.argv[1]), load(sys.argv[2])
    ids = sorted(set(a) & set(b))
    print(f"A = {sys.argv[1]}\nB = {sys.argv[2]}\ncommon URLs: {len(ids)}\n")
    print(f"| Group | URLs | A ok | B ok | change |\n|---|---|---|---|---|")
    for g in GROUPS:
        gi = [i for i in ids if a[i]["group"] == g]
        if not gi:
            continue
        x = sum(a[i]["status"] == "ok" for i in gi); y = sum(b[i]["status"] == "ok" for i in gi)
        print(f"| {g} | {len(gi)} | {x} ({100*x/len(gi):.0f}%) | {y} ({100*y/len(gi):.0f}%) | {y-x:+d} |")
    sc = [i for i in ids if a[i]["group"] != "not_found"]
    x = sum(a[i]["status"] == "ok" for i in sc); y = sum(b[i]["status"] == "ok" for i in sc)
    print(f"| **overall** | {len(sc)} | {x} ({100*x/len(sc):.0f}%) | {y} ({100*y/len(sc):.0f}%) | {y-x:+d} |\n")
    for title, cond in (("Fixed in B", lambda i: a[i]["status"] != "ok" and b[i]["status"] == "ok"),
                        ("Broken in B", lambda i: a[i]["status"] == "ok" and b[i]["status"] != "ok")):
        rows = [i for i in sc if cond(i)]
        print(f"{title}: {len(rows)}")
        for i in rows:
            print(f"  {i} {a[i]['group']:12} {a[i]['domain']:30} A={a[i]['reason'] or 'ok'} B={b[i]['reason'] or 'ok'}")
        print()
    for lab, d in (("A", a), ("B", b)):
        s = sorted(d[i]["secs"] for i in ids)
        print(f"latency {lab}: p50 {s[len(s)//2]:.1f} s, p90 {s[int(len(s)*0.9)]:.1f} s")


if __name__ == "__main__":
    main()
