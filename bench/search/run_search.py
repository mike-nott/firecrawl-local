#!/usr/bin/env python3
"""Run a query list through the server's /v2/search.
python3 -I bench/search/run_search.py --label NAME [--queries FILE] [--out DIR] [--engines google,bing | parallel | all]
    [--depth 1] [--concurrency 1] [--sample N]
The query list defaults to bench/search/queries.jsonl if you made one, else bench/search/example-queries.jsonl.
One query at a time by default: the front door paces each engine itself, and bursts only queue up."""
import argparse, collections, json, statistics, sys, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import client  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--label", required=True); ap.add_argument("--provider", default="local")
ap.add_argument("--endpoint", default=None); ap.add_argument("--concurrency", type=int, default=1)
ap.add_argument("--queries", default=None); ap.add_argument("--out", default=str(HERE / "results"))
ap.add_argument("--engines", default="google,bing"); ap.add_argument("--depth", type=int, default=1)
ap.add_argument("--sample", type=int, default=0, help="run only N queries, evenly spread over the set")
a = ap.parse_args()
a.endpoint = client.endpoint(a.endpoint)
key = client.api_key()
ctx = client.ssl_context(a.endpoint)
qf = Path(a.queries) if a.queries else (HERE / "queries.jsonl" if (HERE / "queries.jsonl").exists() else HERE / "example-queries.jsonl")
rows = [json.loads(l) for l in open(qf) if l.strip()]
if a.sample:
    rows = rows[::max(1, len(rows) // a.sample)][:a.sample]

def run(r):
    body = json.dumps({"query": r["query"], "limit": 10, "maxAge": 0, "provider": a.provider,
                       "engines": a.engines.split(","), "depth": a.depth}).encode()
    req = urllib.request.Request(f"{a.endpoint}/v2/search", data=body, method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Agent": "bench-search"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=150) as resp:
            j = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        j = json.loads(e.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        j = {"success": False, "error": str(e)}
    web = (j.get("data") or {}).get("web") or []
    fd = j.get("frontdoor") or {}
    return {**r, "ok": bool(web), "n": len(web), "secs": round(time.time() - t0, 2), "failureReason": j.get("failureReason"),
            "engines": fd.get("engines"), "counts": fd.get("counts"), "google": fd.get("google"), "paid": fd.get("paid"),
            "results": [{"url": x["url"], "title": x.get("title", ""), "description": (x.get("description") or "")[:300],
                         "excerpt_len": len(x.get("excerpt") or ""),
                         "found_by": [e["engine"] for e in x.get("engines", [])]} for x in web[:10]]}

with ThreadPoolExecutor(a.concurrency) as ex:
    res = list(ex.map(run, rows))
stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
jp, mp = out / f"{stamp}-{a.label}.jsonl", out / f"{stamp}-{a.label}.md"
# Snippets quote page text (sometimes people's names and contact details), so they go to a git-ignored sidecar file
# that only the scoring sheet reads; the committed run file keeps URLs, titles and provenance.
sp = out / f"{stamp}-{a.label}.snippets.jsonl"
with open(jp, "w") as f, open(sp, "w") as g:
    for r in res:
        g.write(json.dumps({"id": r["id"], "descriptions": [x.pop("description") for x in r["results"]]}) + "\n")
        f.write(json.dumps(r) + "\n")
ok = sum(r["ok"] for r in res); secs = sorted(r["secs"] for r in res)
eng = collections.Counter(); 
for r in res:
    for e, st in (r["engines"] or {}).items():
        eng[(e, "ok" if st == "ok" else "not ok")] += 1
cost = sum(v.get("usd", 0) for r in res for v in (r.get("paid") or {}).values())
L = [f"# Search benchmark: {a.label}", "", f"- Provider: {a.provider}; engines {a.engines}; depth {a.depth}", f"- Queries: {len(res)}",
     f"- Paid engines' cost for this run: ${cost:.3f}", "",
     f"**Non-empty: {ok}/{len(res)} ({100*ok/len(res):.0f}%)**, median results {statistics.median(r['n'] for r in res)}, "
     f"latency p50 {statistics.median(secs):.1f} s, p90 {secs[int(0.9*len(secs))]:.1f} s", "",
     "| Engine | answered | not |", "|---|---|---|"]
for e in sorted({e for r in res for e in (r["engines"] or {})}):
    L.append(f"| {e} | {eng[(e,'ok')]} | {eng[(e,'not ok')]} |")
L += ["", "## By project", "", "| Project | Queries | Non-empty |", "|---|---|---|"]
for p in sorted({r["project"] for r in res}):
    rs = [r for r in res if r["project"] == p]; L.append(f"| {p} | {len(rs)} | {sum(r['ok'] for r in rs)} |")
L += ["", "## Empty queries", ""] + [f"- {r['id']} ({r['project']}): {r['query']} -> {r['failureReason']}" for r in res if not r["ok"]]
L += ["", "## Top result per query", ""] + [f"- {r['id']} {r['query'][:70]} -> {r['results'][0]['url'][:90] if r['results'] else '-'}" for r in res]
mp.write_text("\n".join(L) + "\n")
print(f"non-empty {ok}/{len(res)}; {jp.name}")
