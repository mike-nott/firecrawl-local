# Search

`/v2/search` (and the MCP tool `firecrawl_search`) is answered by the front door. It sends each search to Google and
Bing, renders their result pages in the server's own browser, and merges the results. Each result lists the engines
and ranks that found it; results found by both engines rank higher. Paid engines can be added per request.

Searching Google and Bing this way is free, but it is against their terms of service. Whether to use it, and how
much, is up to you. To turn an engine off completely, leave it out of `FC_SEARCH_ENGINES`.

## Options

On top of Firecrawl's own search options:

| Option | Meaning |
|---|---|
| `engines` | `["google"]`, `["bing"]` or both (the default: `FC_SEARCH_ENGINES`). Paid: `"parallel"`, `"exa"`, `"tavily"`. `["all"]` uses every engine that's on and has a key. |
| `depth` | 1 to 3 result pages per engine. Use 2 or 3 when collecting data. |
| `lang`, `country` | Language and region, e.g. `"de"`, `"de"`. Default: international (English), or `FC_SEARCH_COUNTRY` if set (see "Region" below). |
| `tbs` | Time filter: `qdr:h`, `qdr:d`, `qdr:w`, `qdr:m` or `qdr:y`. |
| `includeDomains`, `excludeDomains` | Keep or drop results by domain. |
| `scrapeOptions` | Scrape each result too, through the normal scrape path (with its failure reasons). |

**Region:** searches are international (English) unless the request says otherwise. There is no truly global setting
on Google or Bing, and leaving the region out makes them guess from the server's IP, so "international" means
English with the engines' US market; paid engines get no country at all.
- Pass `country` (e.g. `"gb"`, `"de"`) when results should be local: businesses, prices, laws, regulations,
  availability. `lang` follows the country unless you give it.
- `lang` alone (e.g. `"de"`) searches in that language and its usual country; `"en-GB"` means English in the UK.
- `frontdoor.language` shows what was used, e.g. `en (international)` or `de-DE`.
- `FC_SEARCH_COUNTRY` on the server makes a country the default for searches that don't pass one.

**The reply's `frontdoor` object:**
- `engines`: each engine's status (`ok`, `timeout`, `paused until HH:MM UTC`, `monthly cap reached`, ...);
- `counts`: results per engine;
- `google`: the Google session state;
- `paid`: the cost of this search and the month so far;
- `warnings`.

Results are cached for 24 hours (`maxAge: 0` searches again). News search isn't supported.

## Image search

`sources: ["images"]` searches images instead of web pages; `sources: ["web", "images"]` returns both.

```bash
curl -s https://<server>/v2/search -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"query": "red squirrel", "sources": ["images"], "limit": 20}'
```

**The reply** follows Firecrawl's own format, in `data.images`. Each image has:
- `imageUrl`: the full-size original on the site that hosts it, not the engine's thumbnail;
- `imageWidth` and `imageHeight`;
- `url`: the page the image appears on, and `title`, that page's title;
- `engines` and `position`, as for web results, and `thumbnailUrl`: the engine's small copy.

**Engines:**
- Bing by default: up to 35 images a search. English searches use Bing's US image market: its UK market returned
  unrelated images for many queries from a home server. Other languages use their own market.
- Google when named: `engines: ["google"]` or `["bing", "google"]`, up to 100 images. Google is left out by default
  because its slower pace and pauses are better kept for web search.
- With both, images are merged by file (ignoring resize parameters), and those found by both rank higher.
- Paid engines don't search images.

**Limits:**
- One results page per engine: Bing and Google ignore paging and date filters for a fresh visitor, so `depth` and
  `tbs` apply to web results only (with a warning).
- `includeDomains` and `excludeDomains` filter on the domain of the page the image is on.
- Facebook and Instagram images that Google lists through crawler-only links are left out: those links don't serve
  the image to anyone but a search engine.
- `frontdoor.images` has each image engine's status and count; `frontdoor.engines` stays for web search.

## Pacing and pauses

- **Each engine has its own queue.** Google gets one results page every 15 seconds (`GOOGLE_GAP_S`), and Bing one
  every 2 seconds (`BING_GAP_S`). A search waits for its turn, up to its own `timeout` (60 s by default). An engine
  that can't be reached in time shows as `timeout`, and the other engine's results are still returned.
- **If an engine refuses** (a 429, "unusual traffic" or a CAPTCHA), it is paused for 5 minutes, then 10, 20 and 40,
  up to an hour, while the others carry on. After the pause, the next real search is the test, and a normal answer
  clears it.
- **Frequent Google pauses mean the pace is too fast.** Raise `GOOGLE_GAP_S` (try 20) and run `sudo fcl up`.

## Google: anonymous or signed in

Google treats browsers it doesn't know with suspicion. For those, it hides every result's address behind an encrypted
`google.com/goto?url=...` link. Both modes work around this:

| | Anonymous (default) | Signed in |
|---|---|---|
| Set-up | none | a spare Google account, signed in once with `fcl google-signin` |
| How result links are found | the browser opens each `/goto` link, one at a time | Google gives the real links |
| Speed | up to about 30 s a search | about 7 s |
| Results | some are dropped (never returned as `/goto` links) | all |
| Cached | no (the next search tries again) | 24 hours |

**Anonymous mode is still useful.** The links it does resolve are real, and Bing fills the gaps. Searches report
`frontdoor.google.session: "none"` and how many results couldn't be resolved (`unresolved`).

**Signed in,** the session is used only for Google result pages. Any other Google page an agent scrapes (Docs, Maps,
anything else) is fetched signed out; the smoke test checks this.

### Setting up an account (once)

Use a **spare account you are happy to lose**, never your main one. Google may challenge or lock an account it thinks
is automated. In a normal browser, signed in to that account:

1. At https://myactivity.google.com, turn off **Web & App Activity**, so the account doesn't record the server's
   searches.
2. In Google's search settings, turn off **personal results**, so results don't drift towards past searches.

### Signing in (first time, and whenever the session lapses)

1. **On the server, in an interactive SSH session** (the one-time password must stay on screen):

   ```sh
   sudo fcl google-signin
   ```

   It prints a one-time VNC password and waits up to 15 minutes.
2. **Connect a VNC viewer** to `vnc://<FC_LAN_IP>:5900`. On a Mac, use Finder → Go → Connect to Server (⌘K). Enter the
   one-time password, and a browser window on the server appears.
3. **Sign in to Google** in that window. Phone codes and "is this you?" prompts are fine.
4. **Wait.** Once you're signed in, the tool runs a test search, saves the session and exits. It should end with
   `Signed in. Test search: ... all with real links`.
5. **Check:** `sudo fcl smoke`. It should include `PASS Google session signed in, every result has its real URL`.

**What the tool does:**
- It runs the same browser image as the scraping service, with a visible window on a virtual screen shared over VNC.
- VNC is published on `FC_LAN_IP:5900` only while the tool runs. The firewall accepts it only from your LAN, and the
  password is new each time.
- The browser uses one fixed identity for Google, so the session is always used by the same-looking browser.
- You type the Google password into Google's own page; nothing else sees it.

### When to sign in again

The session has lapsed if any of these happens:
- `/status` shows "Google search session: lapsed", with the command to run;
- search replies have `frontdoor.google.session: "lapsed"` and a warning;
- the smoke test fails "Google session signed in".

Until you sign in again, search carries on in anonymous mode.

### Switching account, or back to anonymous

```sh
sudo fcl compose exec stealth-browser rm -f /state/google-session.json
```

Then sign in with the new account, or leave it anonymous.

### Troubleshooting

- **"This browser or app may not be secure" at sign-in:** Google refused the browser. Nothing is saved, and search
  stays anonymous. Try again later, or with another account.
- **The VNC viewer can't connect:** check the tool is still waiting (it stops after 15 minutes) and that you're on
  the LAN.
- **A sign-in container left behind:** `sudo docker rm -f fc-google-signin`.
- **Is Google paused?**
  - `sudo fcl compose exec stealth-browser cat /state/google-pause.json`
  - `sudo fcl logs stealth-browser | grep -E "google_paused|google_resumed"`
- **Where things are stored** (in the `browser-state` Docker volume): `/state/google-session.json` (Google cookies
  only), `/state/google-identity.json` (the fixed browser identity) and `/state/google-pause.json`.

## Paid engines: Parallel, Exa, Tavily

These can be added to any search, e.g. `"engines": ["google", "bing", "exa"]`, or `"engines": ["all"]`. They are
**never used unless a request names them**. Their results are merged with Google's and Bing's and labelled the same
way.

**What they add:**
- **`excerpt`:** up to 2,000 characters of page text on each result they found (addresses, phone numbers, prices).
  This often saves scraping the page.
- **Speed:** 1 to 2 seconds, against Google's 7.

**Quality,** in our benchmark of 50 real queries (top 5 results read and scored 0 to 3): Exa 2.84, Google 2.84,
Parallel 2.64, Tavily 1.84.

**Cost,** at list price, counted on every call (a cached repeat costs nothing):

| Engine | Per search | Mode used |
|---|---|---|
| Parallel | $0.001 | `fast` |
| Exa | $0.007 | `auto` with highlights |
| Tavily | $0.008 | `basic` |

**Turning them on:**
1. Get an API key from the provider.
2. Put it in `/opt/firecrawl/secrets/search_keys.env` on the server, after `PARALLEL_SEARCH_API_KEY=`,
   `EXA_API_KEY=` or `TAVILY_API_KEY=`.
3. Run `sudo fcl restart frontdoor`.

Engines without a key don't appear in the MCP tool's list, and aren't included in `"all"`.

**Monthly cap:** `PAID_CAP_USD` per engine (default $50), per calendar month (UTC).
- At the cap, the engine shows `monthly cap reached` and isn't called again until the next month.
- The count doesn't subtract the providers' free allowances, so the real spend is lower.
- A refused key or failed payment (HTTP 401, 402 or 403) pauses that engine for an hour, and the log says why.

**Set a second limit with the providers too:** keep prepaid balances with auto-reload off, and use their spending
limits where offered.

**Where to see the spend:**
- `frontdoor.paid` in each reply;
- `/status` and `/stats`, for each engine this month: searches, dollars, cap and state, plus:
  - `used_pct`: the spend as a percentage of the cap;
  - `warn`: true from `PAID_WARN_PCT` of the cap (default 80%), so monitoring can alert before the engine stops;
  - `by_agent`: searches and dollars for each agent (client key and agent name), largest first. Searches from before
    this was recorded show as `(not recorded)`.
