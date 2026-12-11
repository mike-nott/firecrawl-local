#!/usr/bin/env python3
"""Score search benchmark runs the same way, so runs with different engines can be compared.
python3 -I compare_search.py results/OLD.jsonl results/NEW.jsonl [> results/compare.md]
python3 -I compare_search.py --sheet sheet.md RUN[:engine] ...     top 5 per query per run, for scoring by reading
python3 -I compare_search.py --scores scores.json RUN[:engine] ... summary from the scores (0-3 per query)
RUN:engine keeps only the results that engine found, in the merged order (a run of several engines split up).

Relevance heuristic (no model involved): a query's distinctive terms are its model-number-like tokens (letters and
digits) and words of 4+ letters that are not stop words; domain-like tokens are dropped. A result matches when at
least half of those terms appear in its title or URL. A query counts as relevant when 2 of its top 3 results match.
"""
import collections, json, math, re, statistics, sys
from urllib.parse import urlparse

STOP = set("""about above after again also among another best between both cost costs does done down each every from
have here into just like make many more most much must near need only other over same should some such than that their
them then there these they this those through under until very what when where which while will with within without
would your guide guides review reviews price prices list near uk 2024 2025 2026""".split())


def terms(q):
    out = []
    for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-./]*", q):
        if "." in t and re.search(r"[a-z]\.[a-z]", t.lower()):
            continue  # a domain name
        tl = t.lower().strip("-./")
        if re.search(r"\d", tl) and re.search(r"[a-z]", tl) and len(tl) >= 3:
            out.append(re.sub(r"[-./]", "", tl))
        elif tl.isalpha() and len(tl) >= 4 and tl not in STOP:
            out.append(tl)
    return list(dict.fromkeys(out))


def matches(ts, r):
    hay = (r.get("title", "") + " " + r.get("url", "")).lower()
    flat = re.sub(r"[-./_ ]", "", hay)
    hit = sum(1 for t in ts if t in hay or (re.search(r"\d", t) and t in flat))
    return hit >= math.ceil(len(ts) / 2)


def score(path):
    rows = [json.loads(l) for l in open(path)]
    rel = scored = 0
    uniq = collections.Counter()
    for r in rows:
        ts = terms(r["query"])
        top = r["results"][:3]
        if ts and r["results"]:
            scored += 1
            rel += sum(matches(ts, x) for x in top) >= 2
        elif ts:
            scored += 1
        for x in r["results"]:
            fb = x.get("found_by")
            if fb is not None:
                uniq["both" if len(set(fb)) > 1 else (fb[0] if fb else "?")] += 1
    secs = sorted(r["secs"] for r in rows)
    return {"queries": len(rows), "non_empty": sum(r["ok"] for r in rows), "relevant": rel, "scored": scored,
            "median_results": statistics.median(r["n"] for r in rows), "p50": statistics.median(secs),
            "p90": secs[int(0.9 * len(secs))], "unique": dict(uniq), "rows": rows}


def load(spec):
    path, _, eng = spec.partition(":")
    rows = [json.loads(l) for l in open(path)]
    side = path[:-len(".jsonl")] + ".snippets.jsonl"  # git-ignored page snippets written by run_search.py
    try:
        snips = {d["id"]: d["descriptions"] for d in map(json.loads, open(side))}
        for r in rows:
            for x, d in zip(r["results"], snips.get(r["id"], [])):
                x["description"] = d
    except OSError:
        pass
    if eng:
        rows = [{**r, "results": [x for x in r["results"] if eng in (x.get("found_by") or [])]} for r in rows]
    one = {e for r in rows for e in (r.get("engines") or {})}
    name = eng or (one.pop() if len(one) == 1 else path.split("/")[-1].rsplit(".", 1)[0])
    return name, {r["id"]: r for r in rows}


def nurl(u):
    p = urlparse(u.split("#")[0])
    h = (p.hostname or "").lower()
    return (h[4:] if h.startswith("www.") else h) + p.path.rstrip("/")


if sys.argv[1:2] == ["--sheet"]:
    out, runs = sys.argv[2], [load(x) for x in sys.argv[3:]]
    L = ["# Search scoring sheet", "", "Score each run's top 5 per query, 0-3: 0 useless, 1 marginal, 2 useful, "
         "3 exactly what the query needs.", ""]
    for qid, r in runs[0][1].items():
        L += [f"## {qid} ({r['project']}): {r['query']}", ""]
        for name, rows in runs:
            L.append(f"**{name}**")
            for i, x in enumerate((rows.get(qid) or {}).get("results", [])[:5], 1):
                L.append(f"{i}. {x.get('title', '')[:90]} <{x['url'][:100]}>  \n   {(x.get('description') or '')[:120]}")
            L.append("")
    open(out, "w").write("\n".join(L) + "\n")
    print(f"wrote {out}")
    sys.exit(0)

if sys.argv[1:2] == ["--scores"]:
    sc, runs = json.load(open(sys.argv[2])), [load(x) for x in sys.argv[3:]]
    print("| Engine | Mean score (0-3) | Queries scoring 2+ | URLs no other engine found (top 10) | p50 s | p95 s | Cost per search |")
    print("|---|---|---|---|---|---|---|")
    for name, rows in runs:
        s_ = [sc[name][q] for q in rows if q in sc.get(name, {})]
        uniq = 0
        for q, r in rows.items():
            others = {nurl(x["url"]) for n2, rr in runs if n2 != name for x in (rr.get(q) or {}).get("results", [])}
            uniq += sum(1 for x in r["results"] if nurl(x["url"]) not in others)
        secs = sorted(r["secs"] for r in rows.values())
        cost = [sum(v.get("usd", 0) for v in r["paid"].values()) for r in rows.values() if r.get("paid")]
        c = f"${statistics.mean(cost):.3f}" if cost else "free"
        print(f"| {name} | {statistics.mean(s_):.2f} | {sum(v >= 2 for v in s_)}/{len(s_)} | {uniq} | "
              f"{statistics.median(secs):.1f} | {secs[min(len(secs) - 1, int(0.95 * len(secs)))]:.1f} | {c} |")
    sys.exit(0)

runs = [(p.split("/")[-1].rsplit(".", 1)[0], score(p)) for p in sys.argv[1:]]
print("# Search benchmark comparison\n")
print("| Run | Non-empty | Relevant (heuristic) | Median results | p50 s | p90 s | Results found by |")
print("|---|---|---|---|---|---|---|")
for name, s in runs:
    u = ", ".join(f"{k} {v}" for k, v in sorted(s["unique"].items())) or "n/a"
    print(f"| {name} | {s['non_empty']}/{s['queries']} | {s['relevant']}/{s['scored']} | {s['median_results']} | "
          f"{s['p50']:.1f} | {s['p90']:.1f} | {u} |")
if len(runs) == 2:
    (n1, a), (n2, b) = runs
    print(f"\n## Queries where the relevance verdict differs ({n1} vs {n2})\n")
    for ra, rb in zip(a["rows"], b["rows"]):
        ts = terms(ra["query"])
        va = bool(ts and ra["results"] and sum(matches(ts, x) for x in ra["results"][:3]) >= 2)
        vb = bool(ts and rb["results"] and sum(matches(ts, x) for x in rb["results"][:3]) >= 2)
        if va != vb:
            print(f"- {ra['id']} {ra['query'][:80]}: {'yes' if va else 'no'} -> {'yes' if vb else 'no'}")
