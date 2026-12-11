# Benchmark

Before and after any change (a new browser version, different sizing, a front door tweak), run the same list of
pages and compare. The tools run on your computer and use the same client settings as the MCP launcher
(`~/.config/firecrawl-local/client.env`, plus the key in the Keychain or key file; see [mcp.md](mcp.md)).

## Scraping

```sh
python3 -I bench/run.py --label before
# ...make the change...
python3 -I bench/run.py --label after
python3 -I bench/compare.py bench/results/<before>.jsonl bench/results/<after>.jsonl
```

**Options:**
- `--urls FILE`, `--out DIR`, `--endpoint URL`;
- `--concurrency N` (default 5);
- `--limit N`: an even sample of N URLs;
- `--ids a,b`: only these URLs.

**Scoring:** a page counts as a success when it returns HTTP status below 400 and at least 200 characters of
markdown. A short page that looks like a bot wall counts as a failure. Each run writes a `.jsonl` file with one row
per URL, and a `.md` summary.

### Your own URL list

`bench/example-urls.jsonl` is a 10-page example. The benchmark is only as good as its list, so build your own from
pages your agents actually need, especially ones a plain fetch fails on. Save it as `bench/urls.jsonl`; it is
git-ignored and is used by default when present. One JSON object per line:

```json
{"id": "u001", "url": "https://...", "domain": "example.com", "project": "my-project", "group": "cloud_ok"}
```

**`group` lets the summary split results:**
- `cloud_ok` and `cloud_failed`: pages a cloud scraper did or didn't get;
- `not_found`: pages known to be gone, which should come back as `not_found`;
- `control`: easy pages that should always work.

`project` is only a label. Use one URL per domain, so one site's bot wall doesn't dominate. Re-runs vary by a few
percent on bot-protected sites, so compare runs of at least 100 URLs.

## Search

```sh
python3 -I bench/search/run_search.py --label browser                     # Google + Bing
python3 -I bench/search/run_search.py --label exa --engines exa --concurrency 4
python3 -I bench/search/compare_search.py bench/search/results/<a>.jsonl bench/search/results/<b>.jsonl
```

- **Queries:** `bench/search/example-queries.jsonl` is a 10-query example. Put your own in
  `bench/search/queries.jsonl` (`{"id": "q01", "query": "...", "project": "..."}`).
- **Pacing:** searches run one at a time by default, because the server paces Google itself. 50 queries take about
  13 minutes at Google's 15 s pace.
- **Scoring:** `compare_search.py` scores relevance with a simple heuristic (query terms in the top results' titles
  and URLs). It is strict on long queries.
  - `--sheet` writes a sheet for scoring the top 5 by reading them;
  - `--scores` summarises a scored sheet.
- **Snippets:** result text quotes other people's pages, so the runner keeps snippets in a separate `.snippets.jsonl`
  file next to each run. Keep these out of anything you publish.

## What we measured

Our numbers come from 250 real pages, 200 of which had already refused a plain fetch, on an 8 vCPU / 24 GB VM:

| Setup | Success |
|---|---|
| Stock Firecrawl v2.11 (Chromium) | 60% |
| With the Camoufox stealth browser | 79% |
| With the front door (retries, memory) | 81% |
