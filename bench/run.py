#!/usr/bin/env python3
"""Run a URL list against a firecrawl-local (or any Firecrawl) endpoint and write results + a summary.

python3 -I bench/run.py --label NAME [--urls FILE] [--out DIR] [--endpoint URL] [--concurrency 5] [--limit N] [--ids a,b]
The URL list defaults to bench/urls.jsonl if you made one, else bench/example-urls.jsonl. See docs/benchmark.md.
"""
import argparse, collections, json, re, statistics, sys, threading, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
# page heads are kept for spotting errors; email addresses in them are not
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import client  # noqa: E402
CHALLENGE = re.compile(r"just a moment|verify (that )?you are (a )?human|access denied|captcha|"
                       r"enable javascript and cookies|attention required|are you a robot|"
                       r"checking your browser|request unsuccessful\. incapsula|pardon our interruption", re.I)
GROUPS = ["cloud_ok", "cloud_failed", "not_found", "control"]


def score(http, md, err):
    if err and http == 0:
        return "failed", ("timeout" if "timed out" in err.lower() or "timeout" in err.lower() else "engine_error")
    if http in (404, 410):
        return "not_found", f"http_{http}"
    if http >= 400:
        return "failed", f"http_{http}"
    if len(md) < 200:
        return "failed", "thin" if not err else "engine_error"
    if CHALLENGE.search(md[:3000]) and len(md) < 5000:
        return "failed", "challenge"
    return "ok", ""


def scrape(row, endpoint, key, ctx, per_domain):
    body = json.dumps({"url": row["url"], "formats": ["markdown"], "onlyMainContent": True, "timeout": 45000, "maxAge": 0}).encode()
    req = urllib.request.Request(f"{endpoint}/v2/scrape", data=body, method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Agent": "bench",
        "X-Frontdoor-No-Failfast": "1"})
    t0 = time.time(); http, md, title, err = 0, "", "", ""
    with per_domain[row["domain"]]:
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=75) as r:
                j = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                j = json.loads(e.read() or b"{}")
            except Exception:
                j = {}
            err = str(j.get("error") or f"gateway HTTP {e.code}")[:300]
        except Exception as e:
            j, err = {}, f"{type(e).__name__}: {e}"[:300]
    d = j.get("data") or {}
    meta = d.get("metadata") or {}
    md = d.get("markdown") or ""
    title = (meta.get("title") or "")[:150] if isinstance(meta.get("title"), str) else ""
    if j:
        http = int(meta.get("statusCode") or (0 if not j.get("success") else 200))
        if not j.get("success") and not err:
            err = str(j.get("error") or "unsuccessful")[:300]
    status, reason = score(http, md, err)
    fd = j.get("frontdoor") or {}
    return {**row, "status": status, "reason": reason, "http": http, "md_chars": len(md), "title": title,
            "secs": round(time.time() - t0, 2), "error": err, "md_head": EMAIL_RE.sub("[email]", md[:300]),
            "failureReason": j.get("failureReason"), "attempts": fd.get("attempts"), "retried": fd.get("retried")}


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "-"


def summarise(res, label, endpoint, started, path):
    L = [f"# Benchmark: {label}", "", f"- Endpoint: `{endpoint}`", f"- Started: {started}", f"- URLs: {len(res)}", ""]
    L += ["## Success by group", "", "| Group | URLs | Self-host ok | Cloud ok (ledger) | Not found | Failed |", "|---|---|---|---|---|---|"]
    for g in GROUPS:
        rs = [r for r in res if r["group"] == g]
        if not rs:
            continue
        ok = sum(r["status"] == "ok" for r in rs); nf = sum(r["status"] == "not_found" for r in rs)
        cloud = {"cloud_ok": "100%", "cloud_failed": "0%", "not_found": "0% (404/410)", "control": "n/a"}[g]
        L.append(f"| {g} | {len(rs)} | {ok} ({pct(ok, len(rs))}) | {cloud} | {nf} | {len(rs) - ok - nf} |")
    scored = [r for r in res if r["group"] != "not_found"]
    ok_all = sum(r["status"] == "ok" for r in scored)
    L += ["", f"**Overall scrape success (excluding the not_found group): {ok_all}/{len(scored)} = {pct(ok_all, len(scored))}**", ""]
    L += ["## Cloud vs self-host (ledger groups)", "", "| | Self-host ok | Self-host not ok |", "|---|---|---|"]
    co = [r for r in res if r["group"] == "cloud_ok"]; cf = [r for r in res if r["group"] == "cloud_failed"]
    L.append(f"| Cloud ok | both ok: {sum(r['status'] == 'ok' for r in co)} | only cloud ok: {sum(r['status'] != 'ok' for r in co)} |")
    L.append(f"| Cloud failed | only self-host ok: {sum(r['status'] == 'ok' for r in cf)} | both failed: {sum(r['status'] != 'ok' for r in cf)} |")
    L += ["", "## By project (cloud_ok + cloud_failed + control)", "", "| Project | URLs | ok |", "|---|---|---|"]
    for p in sorted({r["project"] for r in scored}):
        rs = [r for r in scored if r["project"] == p]; ok = sum(r["status"] == "ok" for r in rs)
        L.append(f"| {p} | {len(rs)} | {ok} ({pct(ok, len(rs))}) |")
    L += ["", "## Failure reasons (all groups)", "", "| Reason | Count |", "|---|---|"]
    for k, v in collections.Counter(r["reason"] for r in res if r["status"] != "ok").most_common():
        L.append(f"| {k or '-'} | {v} |")
    if any("failureReason" in r for r in res):
        L += ["", "## Front door failureReason (all non-ok)", "", "| failureReason | Count |", "|---|---|"]
        for k, v in collections.Counter(str(r.get("failureReason")) for r in res if r["status"] != "ok").most_common():
            L.append(f"| {k} | {v} |")
        missing = [r for r in res if r["status"] != "ok" and not r.get("failureReason")]
        L += ["", f"Failures without a failureReason: {len(missing)}" + ("" if not missing else " (" + ", ".join(r["domain"] for r in missing[:10]) + ")")]
        nfl = [r for r in res if r["group"] == "not_found"]
        L.append(f"not_found group labelled failureReason=not_found: {sum(r.get('failureReason') == 'not_found' for r in nfl)}/{len(nfl)}")
        L.append(f"URLs retried by the front door: {sum((r.get('attempts') or 1) > 1 for r in res)}; "
                 f"fixed by a retry (ok after more than one attempt): {sum((r.get('attempts') or 1) > 1 and r['status'] == 'ok' for r in res)}")
    nf = [r for r in res if r["group"] == "not_found"]
    L += ["", f"not_found group reported as not_found: {sum(r['status'] == 'not_found' for r in nf)}/{len(nf)}", ""]
    secs = sorted(r["secs"] for r in res)
    if secs:
        p90 = secs[min(len(secs) - 1, int(0.9 * len(secs)))]
        L += ["## Latency", "", f"p50 {statistics.median(secs):.1f} s, p90 {p90:.1f} s, max {secs[-1]:.1f} s", ""]
        L += ["Slowest 15:", ""] + [f"- {r['secs']:.1f} s {r['status']} {r['domain']}" for r in sorted(res, key=lambda r: -r["secs"])[:15]] + [""]
    miss = sorted((r for r in co if r["status"] != "ok"), key=lambda r: (r["reason"], r["domain"]))
    L += ["## Only cloud ok (targets for the next steps)", ""] + [f"- {r['domain']} ({r['project']}): {r['reason']} http={r['http']} chars={r['md_chars']}" for r in miss]
    path.write_text("\n".join(L) + "\n")
    return ok_all, len(scored)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default=None, help="default: from ~/.config/firecrawl-local/client.env")
    ap.add_argument("--urls", default=None, help="JSONL with id, url, domain, group")
    ap.add_argument("--out", default=str(HERE / "results"))
    ap.add_argument("--label", required=True)
    ap.add_argument("--concurrency", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", default="")
    a = ap.parse_args()
    a.endpoint = client.endpoint(a.endpoint)
    urls = Path(a.urls) if a.urls else (HERE / "urls.jsonl" if (HERE / "urls.jsonl").exists() else HERE / "example-urls.jsonl")
    rows = [json.loads(l) for l in open(urls) if l.strip()]
    if a.ids:
        want = set(a.ids.split(",")); rows = [r for r in rows if r["id"] in want]
    if a.limit:
        rows = rows[:: max(1, len(rows) // a.limit)][: a.limit]
    key = client.api_key()
    ctx = client.ssl_context(a.endpoint)
    per_domain = collections.defaultdict(lambda: threading.BoundedSemaphore(2))
    started = datetime.now().strftime("%Y-%m-%d %H:%M")
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    out_dir = Path(a.out); out_dir.mkdir(parents=True, exist_ok=True)
    jpath, mpath = out_dir / f"{stamp}-{a.label}.jsonl", out_dir / f"{stamp}-{a.label}.md"
    res, lock, done = [], threading.Lock(), [0]

    def work(row):
        r = scrape(row, a.endpoint, key, ctx, per_domain)
        with lock:
            res.append(r); done[0] += 1
            with open(jpath, "a") as f:
                f.write(json.dumps(r) + "\n")
            if done[0] % 25 == 0 or done[0] == len(rows):
                print(f"  {done[0]}/{len(rows)} done, ok so far {sum(x['status'] == 'ok' for x in res)}", flush=True)
        return r

    print(f"running {len(rows)} urls against {a.endpoint} as '{a.label}', concurrency {a.concurrency}", flush=True)
    with ThreadPoolExecutor(a.concurrency) as ex:
        list(ex.map(work, rows))
    res.sort(key=lambda r: r["id"])
    ok, n = summarise(res, a.label, a.endpoint, started, mpath)
    print(f"overall ok {ok}/{n} ({pct(ok, n)}); results {jpath.name}; summary {mpath.name}")


if __name__ == "__main__":
    main()
