# The API: what the front door adds

The server speaks [Firecrawl's v2 API](https://docs.firecrawl.dev/api-reference/introduction) at `https://<server>`,
so Firecrawl's SDKs and tools work with it: set the API URL to your server and use your key. Every request needs
`Authorization: Bearer <key>`.

Everything goes through the **front door**, which adds the following on top of Firecrawl.

## On every request

- **Input clean-up:**
  - fields this server doesn't support are removed;
  - `proxy: "stealth"` or `"enhanced"` becomes `"basic"`, because there are no proxies;
  - the LLM formats (`query`, `question`, `highlights`) are removed.

  Each change is listed in `frontdoor.warnings` in the reply.
- **`X-Agent` header (optional):** a name for the calling program or machine. `/status` groups usage by the key's
  client name and this agent name.

## Scrape (`/v2/scrape`)

### Failure reasons

A failed scrape always has a `failureReason`, telling the caller what to do next:

| failureReason | Meaning | What to do |
|---|---|---|
| `llm_unavailable`, `llm_failed` | Only an AI format failed (no model up, or a bad answer); the rest of the scrape is there | See [llm.md](llm.md) |
| `antibot` | A bot wall, challenge page, or a refusal typical of bot protection | Use a cloud scraper; don't retry here |
| `js_empty` | The page came back nearly empty (it needs JavaScript time) | Retry once with `waitFor: 3000` |
| `dns` | The host name doesn't exist (checked before scraping) | Fix the URL |
| `not_found` | 404 or 410 | Fix the URL |
| `timeout` | No answer in time | Retry once later |
| `site_error` | The site returned a 5xx error | Retry once later |
| `engine_failed` | The browser itself failed | Retry once later |
| `tls` | The site's certificate is broken | Use `skipTlsVerification` only if you trust it |
| `blocked_target` | A private or local address: the server won't fetch those | None |
| `unsupported` | A file type or URL the engines can't read | Use another tool |
| `other` | Anything else; see `error` | |

### Retries, memory and limits

- **Retries happen within the request's time budget:**
  - a thin page is retried with a longer wait, then with the full page instead of only the main content;
  - transient errors and bot walls are retried once.

  `frontdoor.retried` lists what was tried, and `frontdoor.attempts` how many times.
- **Per-site memory:**
  - a site that needed a longer wait gets it straight away next time;
  - a site that refused three times in 24 hours fails fast with `antibot` for 6 hours (`frontdoor.failfast`), so agents don't waste time on it.
- **Politeness:** at most 2 requests to the same host at once.

### Cache

- **Successful scrapes are cached for 12 hours.**
  - Firecrawl's `maxAge` (in milliseconds) asks for a fresher copy; `maxAge: 0` always fetches.
  - The reply says `frontdoor.cached`, and the `X-Frontdoor-Cache: HIT|MISS` header says the same.
- **Each identity is cached separately,** so a mobile copy is never served for a desktop request.

### Output caps

- Markdown is cut at 150,000 characters by default (`data.truncated: true`). Ask for less with the header
  `X-Max-Chars: 20000`.
- HTML is capped at 1,000,000 characters, and duplicate links and images are removed.

### Identities: language, mobile and user agent

By default every scrape looks like one desktop browser: Firefox on Windows, in the server's language and time zone
(`FC_LANG`, `FC_TZ`). A scrape, a crawl's or search's `scrapeOptions`, and the MCP `firecrawl_scrape` tool can ask for
another:

- **`location`** (Firecrawl's own option): `{"country": "de"}`, or `{"country": "ca", "languages": ["fr-CA"]}`. The
  browser uses that language, region and time zone, and sends the matching `Accept-Language`.
- **`mobile: true`:** a phone (Firefox for Android, with a phone-sized screen and touch).
- **`identity`:**

  | Identity | What it is |
  |---|---|
  | `windows-firefox`, `mac-firefox`, `linux-firefox` | Desktop Firefox (Camoufox), with a consistent fingerprint for that OS |
  | `mobile` | Firefox for Android (Camoufox), phone screen and touch |
  | `iphone`, `pixel` | Device emulation in Chromium (iPhone 15, Pixel 7) |
  | `googlebot`, `googlebot-mobile`, `bingbot` | The crawlers' user agents, rendered in Chromium as the real crawlers are |

- **A custom user agent:** `"headers": {"User-Agent": "..."}` (or `userAgent` in the MCP tool). The browser matches
  its other properties to it as far as it can.

`frontdoor.identity` in the reply shows the identity, user agent and language used.

**Limits:**
- **The IP address doesn't change.** Sites that choose content by IP still show your own country's version.
- **Crawler identities from a home IP:** big sites check that Googlebot and Bingbot really come from Google's or
  Microsoft's addresses, and may refuse them. A refused crawler scrape doesn't count against the site for normal
  scraping.

```sh
# what a German visitor on an iPhone sees
curl -s --cacert ca.crt https://192.0.2.10/v2/scrape -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.de/", "identity": "iphone", "location": {"country": "de"}}'
```

## Map (`/v2/map`)

When Firecrawl's own map finds fewer than 5 links (common on sites without a sitemap), the front door crawls the
home page's links itself and returns those instead (`frontdoor.fallback: "link_crawl"`).

## Search (`/v2/search`)

Search is answered by the front door: Google and Bing rendered in the browser, plus optional paid engines.
`sources: ["images"]` searches images (results in `data.images`). The options and results are in
[search.md](search.md).

## Crawl and batch scrape

These pass through to Firecrawl, with the same input clean-up and identities, and the crawl's `scrapeOptions` work
like a scrape's. Poll `/v2/crawl/<id>` as usual.

## AI features: json, summary, question, highlights, extract, classify

With your own language models in `config/models.json`, Firecrawl's AI formats work on a single scrape:
`json`, `summary`, `question`/`query` and `highlights`. So do `/v2/extract`, and three additions:
- **`/v2/ask`:** a short answer to one question, with quotes checked against the page;
- **`/v2/classify`:** classification with probabilities;
- **`/v2/models`:** which models are up.

A scrape may add `model` (default `"auto"`) and `think`. The reply's `frontdoor.llm` says which model answered and
how long it took. For more, see [llm.md](llm.md).

In crawls, batch scrapes and search `scrapeOptions`, the AI formats are removed with a warning. Use a scrape, or
`/v2/extract`.

## Not available

- **Proxies:** every request goes out from the server's own IP address.
- **Firecrawl Cloud's agent tools:** the MCP tools for these are refused.

## Status and stats

| Path | Auth | What |
|---|---|---|
| `/healthz` | none | `{"ok": true}` when the gateway is up |
| `/status` | none (read-only; a key is accepted) | An HTML page: requests and success by day and agent, failure reasons, cache hits, the Google session, and paid-engine spend this month |
| `/stats` | none (read-only; a key is accepted) | The same as JSON (last 30 days) |
| `/v2/models` | none (read-only) | The language models and whether each is up ([llm.md](llm.md)) |

`/stats` also has `now`: totals across every agent and endpoint, for dashboards:

```json
"now": {
  "today":     {"requests": 812, "ok": 760, "cache_hits": 140, "median_secs": 2.1, "p95_secs": 14.8},
  "last_hour": {"requests": 37, "ok": 35, "median_secs": 1.9, "p95_secs": 9.2},
  "in_flight": 2
}
```

- **"today"** is the UTC day, like the rows in `by_day_agent`.
- **`in_flight`** counts the requests being worked on right now, including extract jobs.

These read-only pages need no key: only your own network (LAN and tailnet) can reach the server. Everything that
does work (scrape, search, crawl, map, extract, classify, MCP) needs a key.
