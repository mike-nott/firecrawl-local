# Design notes

Why the pieces are the way they are, and what we measured on the way. All of it was built in small steps, each
measured against a fixed benchmark ([benchmark.md](benchmark.md)) and an ever-growing smoke test.

The overall design follows Mark Tempest's [self-hosted-firecrawl](https://github.com/mtempest99/self-hosted-firecrawl),
which we worked from as a guide; the README's Credits section lists what we took and where we differ.

## Firecrawl, mostly stock

- **The API** is Firecrawl's own published image (v2.11), pinned by digest.
  - Building the API from source fails at this version, so it is not built.
  - The stock `playwright-service` and `nuq-postgres` have no versioned images, so they are built from Firecrawl's
    source at the same tag.
  - The experimental FoundationDB services are left out.
- **Markdown comes from Firecrawl's Go converter** (`USE_GO_MARKDOWN_PARSER=true`), which ships in the image but is off
  by default.
  - The default JavaScript converter's table handling slows down so badly on huge tables that it never finishes.
    A 26 MB page with a 74,000-row table froze the API for 45 minutes, because the conversion runs in the process that
    answers every request.
  - The Go converter does that page in about 3 seconds, and gives the same words and links on ordinary pages.
  - The smoke test checks that it is still in use after each update.
- **Nothing in Firecrawl is patched.** Everything this project adds sits in front of the API (the front door) or
  behind it (the stealth browser, which implements Firecrawl's browser-service contract).
  - **Upgrading Firecrawl** means changing the pins and the tag.
  - **The licences stay separate:** Firecrawl is AGPL-3.0, this project is MIT.

## The stealth browser (Camoufox)

**Stock Firecrawl reached 60%** of our benchmark pages: real pages, most of which had already refused a plain fetch.
Its headless Chromium is easy to spot.

**Camoufox** is a Firefox build that resists fingerprinting. Wrapped in a small aiohttp service with Firecrawl's
`playwright-service` contract, it reached **79%**. Firecrawl uses it through one environment variable. How it's set up:

- **Display and fingerprint:** a virtual display (Xvfb) rather than headless mode, a Windows fingerprint, human-like
  input timing, and WebRTC blocked.
- **The locale is pinned** to the server's language, because left to geolocation it picks odd combinations.
- **Smart waits:** network idle, then stable text, then up to 15 s more for challenge pages.
- **The status reported** is that of the last main document, not the first redirect.
- **Lighter pages:** images, media and fonts are blocked.
- **Cookies are kept per site.**
- **Its own check refuses private addresses.**
- **Fallback:** the stock browser is used only when Camoufox itself breaks.

**Phone and crawler identities run in Playwright's Chromium,** launched only when needed and closed after 10 idle
minutes. Real device emulation (touch, screen, client hints) is more convincing there than a Firefox pretending to be
Safari.

## The front door

A single standard-library Python service between the gateway and the API. It took the benchmark from **79% to 81%**.
More importantly, it made every failure explainable.

- **`failureReason` on every failure,** with a fixed vocabulary that agents can act on ([api.md](api.md)).
- **Retries within a time budget:**
  - thin pages get a longer wait, then the full page instead of only the main content;
  - transient errors are retried once.

  All of it fits inside 1.5 times the caller's timeout, so a caller's own timeout is respected.
- **Memory per site:**
  - sites that needed a long wait get it straight away next time;
  - sites that block repeatedly fail fast for a few hours, instead of wasting every agent's time.
- **Cache:** 12 hours for scrapes and 24 hours for searches, keyed on everything that changes the result, including
  the identity.
- **Map fallback:** when Firecrawl's map finds almost nothing, it crawls the home page's links.
- **Usage by agent:** `/status` and `/stats`. Agents are told apart by their key and an `X-Agent` header.

## Search through the browser

**SearXNG came first, and failed.**
- Its scripted requests were refused by Google, and got CAPTCHAs from DuckDuckGo.
- Its Bing engine often matched only the first word of a query.
- About 3 in 50 queries had a relevant top-3 result.

**Rendering the real result pages in Camoufox fixed it:** about 43 of 45 queries had a relevant top result, read by
hand.

**Google's hidden links.** For browsers it doesn't trust, Google replaces each result's address with an encrypted
`/goto` link.
- Fresh cookies, honest identities and plain fetching all still got `/goto` links, or were blocked.
- **A signed-in session gets the real links.** That is why the server can sign in a spare account.
- **Without one, the browser opens each link in turn.** It is slower, and some results are dropped, but it still works.

**Pacing:**
- Google refuses sustained searching at about one page every 4 seconds, so it gets one every 15.
- Refusals pause that engine, with the pause doubling each time, while the other engines carry on.

**Merging:** reciprocal-rank fusion. Each result keeps the engines and ranks that found it.

**Paid engines,** scored by reading the top 5 results for 50 real queries (0 to 3):

| Engine | Score |
|---|---|
| Exa | 2.84 |
| Google | 2.84 |
| Parallel | 2.64 |
| Tavily | 1.84 |

They are opt-in per request and capped monthly. Their own marketing pages are filtered out of their results.

## The LLM bridge

**What it does:** Firecrawl's AI features call an LLM from inside the API. Here, the front door answers them instead,
using models listed in `config/models.json`:
- the AI formats on a scrape;
- `/v2/extract`;
- `/v2/classify`, which is new.

**Why the front door does this:**
- **One place decides which model answers.** Each request can choose a model, and models are discovered live, so a
  machine that is off or serving something else is skipped, and a fallback answers.
- **The firewall can be exact.** Only the front door, at its fixed address, may reach the model ports.

**What we measured on 10 real pages:**
- **Reading the whole page matters.** Contact details were missing in nearly every main-content answer, and present
  with the whole page, so extraction reads the whole page by default.
- **Thinking off is the right default.** Both test models returned correct JSON in well under a second.

## MCP

The official `firecrawl-mcp` server runs unmodified, on the internal network, with no key of its own. The front door
does the rest:
- it relays it;
- trims its tool list to what works locally;
- adds this server's options to the tool schemas, and notes to its instructions;
- answers search;
- gives each agent its own internal token.

So the server's real configuration reaches the agent, and the agent's usage is attributed.

## Isolation first

The browser opens whatever pages agents ask for, from inside your network. So:
- **two Docker networks,** with the browsers on the side that can't reach the gateway or MCP;
- **an egress firewall** that blocks every private and tailnet address for every container;
- **remote access only through Tailscale,** with Tailscale's own firewall rules kept out of the way
  ([security.md](security.md)).
