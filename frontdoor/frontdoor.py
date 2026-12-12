"""Front door for the self-hosted Firecrawl: input clean-up, retries, failureReason, cache, per-site memory,
politeness, output caps, map fallback and usage stats. Talks to Firecrawl only through its REST API.
Standard library only.
"""
import hashlib, html, http.client, json, os, re, secrets, socket, sqlite3, statistics, threading, time, urllib.error, urllib.parse, urllib.request, zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlparse

import llm

API = os.environ.get("API_URL", "http://api:3002")
SEARCH_TTL = 24 * 3600
MCP_HOST = os.environ.get("MCP_HOST", "firecrawl-mcp")
MCP_PORT = int(os.environ.get("MCP_PORT", "3000"))
LOCAL_TOOLS = {"firecrawl_scrape", "firecrawl_map", "firecrawl_crawl", "firecrawl_check_crawl_status", "firecrawl_search"}
LOCAL_INSTRUCTIONS = """

SELF-HOSTED SERVER NOTES (these override anything above that conflicts):
- This is a self-hosted Firecrawl run by the person or team who gave you access, not Firecrawl Cloud. It costs nothing
  per request; prefer it.
- Available here: firecrawl_scrape, firecrawl_map, firecrawl_crawl, firecrawl_check_crawl_status, firecrawl_search.
- firecrawl_search searches @FREE@ through a real browser on this server, free, about 5-10 seconds a search.
  Results are merged; each result lists which engines found it. Results are international (English) by default. When
  the question is about a place (local businesses, prices, laws, regulations, availability), pass country (e.g. "gb",
  "de") and, for another language, lang (e.g. "de"). For collecting data (more results), pass depth: 2 or 3.
  You can limit engines, e.g. engines: ["@FIRST@"]. On failureReason search_providers_empty, or an engine shown as
  paused or captcha in frontdoor.engines, rephrase once, then use your normal web search tool.
  Image search: sources: ["images"] (Bing; add engines: ["google"] for Google) returns data.images with the full-size
  imageUrl, its size and the page it is on; ["web", "images"] returns both.
@PAID@- Scraping identity: firecrawl_scrape accepts identity (windows-firefox, mac-firefox, linux-firefox, mobile, iphone,
  pixel, googlebot, googlebot-mobile, bingbot), mobile: true, userAgent and location {country, languages} (language,
  region and time zone; e.g. {"country": "de"}). The IP stays in @IPC@, so sites that choose content by IP still show
  the version for @IPC@. Crawler identities are for SEO checks; big sites often refuse them from this IP.
- There are no proxies: the proxy option is ignored.
@AI@- Failed results carry failureReason. What to do:
  antibot -> the site blocks this server; use a cloud scraper instead, do not retry here.
  js_empty -> retry once with waitFor: 3000.
  dns or not_found -> the address is wrong or gone; fix the URL, do not escalate to a cloud scraper.
  timeout, engine_failed or site_error -> retry once later; if it fails again, try a cloud scraper.
- Keep crawls bounded (limit 50 or fewer unless the user asks for more) and poll with firecrawl_check_crawl_status.
"""
PAID_INSTRUCTIONS = """- Paid engines (they cost the server's operator money, capped per month): @PAIDLIST@. Use them only when the
  user asks, or when the free results are poor for an important search: e.g. engines: ["@PAIDFIRST@"].
  engines: ["all"] uses every engine, for data-collection campaigns. Paid results carry an "excerpt" (page text such
  as addresses or phone numbers), which often saves scraping the page. frontdoor.paid shows the cost. If an engine
  says "monthly cap reached", use the free engines; do not retry it.
"""
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "/data/frontdoor.db")
CACHE_TTL = 12 * 3600
CACHE_MAX_BYTES = 2 * 1024**3
MD_CAP = 150_000
HTML_CAP = 1_000_000
LIST_CAP = 2_000
PER_HOST = 2
THIN = 200
BLOCKS_TO_FAILFAST, BLOCK_WINDOW, FAILFAST_FOR = 3, 24 * 3600, 6 * 3600

COMMON = {"origin", "integration", "zeroDataRetention"}
SCRAPE_OPTS = {"formats", "headers", "includeTags", "excludeTags", "onlyMainContent", "timeout", "waitFor", "mobile",
               "parsers", "actions", "location", "skipTlsVerification", "removeBase64Images", "fastMode", "useMock",
               "blockAds", "proxy", "maxAge", "minAge", "storeInCache", "lockdown", "identity"}
ALLOWED = {
    "/v2/scrape": SCRAPE_OPTS | COMMON | {"url", "model", "think"},
    "/v2/batch/scrape": SCRAPE_OPTS | COMMON | {"urls", "webhook", "appendToId", "ignoreInvalidURLs", "maxConcurrency"},
    "/v2/crawl": COMMON | {"url", "includePaths", "excludePaths", "maxDiscoveryDepth", "limit", "crawlEntireDomain",
                           "allowExternalLinks", "allowSubdomains", "ignoreRobotsTxt", "robotsUserAgent", "sitemap",
                           "deduplicateSimilarURLs", "ignoreQueryParameters", "regexOnFullURL", "delay", "scrapeOptions",
                           "webhook", "maxConcurrency", "prompt"},
    "/v2/search": COMMON | {"query", "limit", "tbs", "filter", "sources", "categories", "includeDomains", "excludeDomains",
                            "lang", "enterprise", "country", "location", "timeout", "ignoreInvalidURLs", "asyncScraping",
                            "scrapeOptions", "provider", "maxAge", "engines", "depth"},
    "/v2/map": COMMON | {"url", "includeSubdomains", "ignoreQueryParameters", "search", "sitemap", "limit", "timeout",
                         "useMock", "filterByPath", "useIndex", "ignoreCache", "location", "headers"},
}
# Firecrawl's AI formats: answered by the LLM bridge (llm.py) on a single scrape, removed everywhere else.
AI_FORMATS = {"summary", "json", "question", "query", "highlights"}
CHALLENGE = re.compile(r"just a moment|verify (that )?you are (a )?human|are you a robot|access denied|captcha|"
                       r"enable javascript and cookies|attention required|checking your browser|pardon our interruption|"
                       r"request unsuccessful\. incapsula", re.I)
TRANSIENT_STATUS = {502, 503, 504}
NAV_HINT = re.compile(r"/(about|products?|services?|shop|category|categories|collections?|news|blog|support|contact|"
                      r"solutions?|catalog(ue)?|range|brands?)(/|$)", re.I)
SKIP_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|webp|svg|zip|mp4|mp3|docx?|xlsx?|pptx?|css|js|xml|json|ico)(\?|$)", re.I)

# ------------------------------------------------------------------ storage
_db_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_db.execute("PRAGMA journal_mode=WAL")
_db.executescript("""
CREATE TABLE IF NOT EXISTS requests (ts REAL, day TEXT, agent TEXT, endpoint TEXT, domain TEXT, outcome TEXT,
  reason TEXT, secs REAL, cached INTEGER, attempts INTEGER, credits REAL);
CREATE INDEX IF NOT EXISTS requests_day ON requests(day);
CREATE TABLE IF NOT EXISTS sites (domain TEXT PRIMARY KEY, needs_wait INTEGER DEFAULT 0, block_count INTEGER DEFAULT 0,
  first_block REAL DEFAULT 0, blocked_until REAL DEFAULT 0, last_ok REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, url TEXT, created REAL, size INTEGER, body BLOB);
CREATE INDEX IF NOT EXISTS cache_created ON cache(created);
CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, kind TEXT, counted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS mcp_tokens (token TEXT PRIMARY KEY, label TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS paid_usage (ts REAL, month TEXT, engine TEXT, usd REAL, query_hash TEXT);
CREATE INDEX IF NOT EXISTS paid_usage_month ON paid_usage(month, engine);
CREATE TABLE IF NOT EXISTS llm_calls (ts REAL, day TEXT, agent TEXT, feature TEXT, model TEXT, served TEXT, ok INTEGER,
  secs REAL, in_tokens INTEGER, out_tokens INTEGER, fell_back INTEGER, reason TEXT);
CREATE INDEX IF NOT EXISTS llm_calls_day ON llm_calls(day);
""")
if "agent" not in [r[1] for r in _db.execute("PRAGMA table_info(paid_usage)")]:
    _db.execute("ALTER TABLE paid_usage ADD COLUMN agent TEXT")  # rows from before step 18 have none
BRIDGE = llm.Bridge()


def db(sql, args=(), one=False):
    with _db_lock:
        cur = _db.execute(sql, args)
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


_host_sems = defaultdict(lambda: threading.BoundedSemaphore(PER_HOST))
_host_lock = threading.Lock()


def host_sem(host):
    with _host_lock:
        return _host_sems[host]


def domain_of(url):
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def log(**kw):
    print(json.dumps(kw, separators=(",", ":")), flush=True)


# ------------------------------------------------------------------ API calls
def call_api(method, path, body=None, timeout=60, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except (TimeoutError, socket.timeout):
        return 0, {"success": False, "error": "front door: request to the API timed out"}, True
    except urllib.error.URLError as e:
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            return 0, {"success": False, "error": "front door: request to the API timed out"}, True
        return 0, {"success": False, "error": f"front door: API unreachable ({e.reason})"}, False
    try:
        return status, json.loads(raw or b"{}"), False
    except ValueError:
        return status, {"success": False, "error": raw[:300].decode("utf-8", "replace")}, False


# ------------------------------------------------------------------ input clean-up
def fmt_name(f):
    return f.get("type") if isinstance(f, dict) else f


# ------------------------------------------------------------------ per-request identity (step 9)
# Scrape options are turned into two ordinary headers, the only channel Firecrawl passes to the browser (and what its
# plain-fetch fallback sends): User-Agent (which identity) and Accept-Language (language and region). The browser
# builds a matching identity from them; without either, scraping is unchanged.
# Region of this server: the country its IP address is in and the browser's language. Searches don't use them: they are
# international (English, US market) unless a request passes country/lang, or FC_SEARCH_COUNTRY is set.
FC_COUNTRY = (os.environ.get("FC_COUNTRY") or "gb").strip().lower()[:2]
FC_SEARCH_COUNTRY = (os.environ.get("FC_SEARCH_COUNTRY") or "").strip().lower()[:2].replace("uk", "gb")
FC_LANG = (os.environ.get("FC_LANG") or "en-GB").strip()
COUNTRY_NAMES = {"gb": "the UK", "uk": "the UK", "us": "the US", "ie": "Ireland", "au": "Australia", "ca": "Canada",
                 "nz": "New Zealand", "de": "Germany", "at": "Austria", "ch": "Switzerland", "fr": "France",
                 "be": "Belgium", "nl": "the Netherlands", "es": "Spain", "pt": "Portugal", "it": "Italy",
                 "se": "Sweden", "no": "Norway", "dk": "Denmark", "fi": "Finland", "pl": "Poland", "in": "India",
                 "sg": "Singapore", "za": "South Africa", "jp": "Japan", "br": "Brazil", "mx": "Mexico"}
IP_COUNTRY = COUNTRY_NAMES.get(FC_COUNTRY, FC_COUNTRY.upper())
FIREFOX_MAJOR = os.environ.get("FIREFOX_MAJOR", "158")
CHROME_MAJOR = os.environ.get("CHROME_MAJOR", "151")
_F, _C = FIREFOX_MAJOR, CHROME_MAJOR
IDENTITIES = {
    "windows-firefox": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{_F}.0) Gecko/20100101 Firefox/{_F}.0",
    "mac-firefox": f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:{_F}.0) Gecko/20100101 Firefox/{_F}.0",
    "linux-firefox": f"Mozilla/5.0 (X11; Linux x86_64; rv:{_F}.0) Gecko/20100101 Firefox/{_F}.0",
    "mobile": f"Mozilla/5.0 (Android 14; Mobile; rv:{_F}.0) Gecko/{_F}.0 Firefox/{_F}.0",
    "iphone": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
              "Version/26.0 Mobile/15E148 Safari/604.1",
    "pixel": f"Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{_C}.0.0.0 "
             "Mobile Safari/537.36",
    "googlebot": f"Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; Googlebot/2.1; "
                 f"+http://www.google.com/bot.html) Chrome/{_C}.0.0.0 Safari/537.36",
    "googlebot-mobile": f"Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 (KHTML, like "
                        f"Gecko) Chrome/{_C}.0.0.0 Mobile Safari/537.36 (compatible; Googlebot/2.1; "
                        "+http://www.google.com/bot.html)",
    "bingbot": f"Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; "
               f"+http://www.bing.com/bingbot.htm) Chrome/{_C}.0.0.0 Safari/537.36",
}
BOT_IDENTITIES = {"googlebot", "googlebot-mobile", "bingbot"}
COUNTRY_LANG = {"gb": "en-GB", "uk": "en-GB", "us": "en-US", "ie": "en-IE", "au": "en-AU", "ca": "en-CA", "nz": "en-NZ",
                "in": "en-IN", "sg": "en-SG", "za": "en-ZA", "de": "de-DE", "at": "de-AT", "ch": "de-CH", "fr": "fr-FR",
                "be": "fr-BE", "lu": "fr-LU", "nl": "nl-NL", "es": "es-ES", "mx": "es-MX", "ar": "es-AR", "pt": "pt-PT",
                "br": "pt-BR", "it": "it-IT", "pl": "pl-PL", "se": "sv-SE", "no": "nb-NO", "dk": "da-DK", "fi": "fi-FI",
                "cz": "cs-CZ", "gr": "el-GR", "tr": "tr-TR", "hu": "hu-HU", "ro": "ro-RO", "ua": "uk-UA", "ru": "ru-RU",
                "jp": "ja-JP", "kr": "ko-KR", "cn": "zh-CN", "tw": "zh-TW", "hk": "zh-HK", "il": "he-IL", "th": "th-TH",
                "ae": "ar-AE", "sa": "ar-SA"}
IP_NOTE = (f"the server's IP is in {IP_COUNTRY}: sites that choose content by IP address will still show the version "
           f"for {IP_COUNTRY}")
CUSTOM_UA_NOTE = ("custom User-Agent: the browser matches its other properties to it as far as it can; "
                  "strict anti-bot sites may still notice")
BOT_NOTE = ("bot user agent from a home IP: sites that verify crawlers (reverse DNS of Google's or Microsoft's "
            "addresses) refuse or block it")


def accept_language(loc):
    tags = [str(t).strip() for t in (loc.get("languages") or []) if str(t).strip()][:4]
    if not tags:
        tags = [COUNTRY_LANG.get(str(loc.get("country") or FC_COUNTRY).lower()[:2], FC_LANG)]
    out, q = [], 1.0
    for t in tags + [t.split("-")[0] for t in tags] + ["en"]:
        if t.lower() in (x.split(";")[0].lower() for x in out):
            continue
        out.append(t if q == 1.0 else f"{t};q={q:.1f}")
        q = max(0.1, round(q - 0.1, 1)) if q > 0.5 else 0.5
    return ",".join(out)


def apply_identity(o, warnings):
    """identity / mobile / location / a custom User-Agent in scrape options -> the two headers.
    -> None, or {identity, user_agent, accept_language} for frontdoor.identity."""
    if not isinstance(o, dict):
        return None
    name, loc, mobile = o.pop("identity", None), o.pop("location", None), o.pop("mobile", None)
    hdrs = dict(o["headers"]) if isinstance(o.get("headers"), dict) else {}
    ua_key = next((k for k in hdrs if k.lower() == "user-agent"), None)
    al_key = next((k for k in hdrs if k.lower() == "accept-language"), None)
    meta = {}
    if name is not None:
        name = str(name).lower().strip()
        if name not in IDENTITIES:
            warnings.append(f"unknown identity '{name}' ignored; available: {', '.join(IDENTITIES)}")
            name = None
    if not name and mobile is True and not ua_key:
        name = "mobile"
    if name:
        if ua_key:
            hdrs.pop(ua_key)
            warnings.append("identity replaces headers.User-Agent")
        hdrs["User-Agent"] = IDENTITIES[name]
        meta["identity"] = name
    elif ua_key:
        hdrs["User-Agent"] = str(hdrs.pop(ua_key))
        meta["identity"] = "custom"
        warnings.append(CUSTOM_UA_NOTE)
    if isinstance(loc, dict) and (loc.get("country") or loc.get("languages")):
        if al_key:
            warnings.append("headers.Accept-Language given; location's languages not used")
        else:
            hdrs["Accept-Language"] = accept_language(loc)
        warnings.append(IP_NOTE)
    if al_key:
        hdrs["Accept-Language"] = str(hdrs.pop(al_key))
    if hdrs:
        o["headers"] = hdrs
    if "Accept-Language" in hdrs:
        meta["accept_language"] = hdrs["Accept-Language"]
    if meta:
        meta.setdefault("identity", "default")
        meta["user_agent"] = hdrs.get("User-Agent") or "default (Camoufox Windows Firefox)"
        return meta
    return None


def sanitize(path, body, warnings):
    allowed = ALLOWED.get(path)
    if allowed is None or not isinstance(body, dict):
        return body
    for k in [k for k in body if k not in allowed]:
        body.pop(k)
        warnings.append(f"removed unsupported field '{k}'")
    if path in ("/v2/scrape", "/v2/batch/scrape"):
        ident = apply_identity(body, warnings)
        if ident and path == "/v2/scrape":
            body["_identity"] = ident
    if path == "/v2/scrape":
        model, think = body.pop("model", None), body.pop("think", None)
        fmts = body.get("formats") if isinstance(body.get("formats"), list) else []
        ai = [f for f in fmts if fmt_name(f) in AI_FORMATS]
        if ai and BRIDGE.chat_enabled():
            # the page is fetched as markdown; the bridge answers the AI formats from it afterwards
            body["_llm"] = {"formats": ai, "model": model, "think": bool(think),
                            "keep_markdown": "markdown" in [fmt_name(f) for f in fmts]}
            # the AI reads the whole page unless told otherwise: contact details, prices and addresses are often in
            # headers, footers and sidebars that main-content extraction drops (checked 11 Dec on real pages)
            body.setdefault("onlyMainContent", False)
            body["formats"] = [f for f in fmts if fmt_name(f) not in AI_FORMATS]
            if "markdown" not in [fmt_name(f) for f in body["formats"]]:
                body["formats"].append("markdown")
        elif ai:
            for f in ai:
                warnings.append(f"format '{fmt_name(f)}' needs a language model, and none is configured on this "
                                "server; removed")
        elif model or think:
            warnings.append("model and think apply only to the AI formats (json, summary, question, highlights)")
    if isinstance(body.get("scrapeOptions"), dict):
        apply_identity(body["scrapeOptions"], warnings)
    targets = [body]
    if isinstance(body.get("scrapeOptions"), dict):
        targets.append(body["scrapeOptions"])
    for t in targets:
        if t.get("proxy") in ("stealth", "enhanced"):
            warnings.append(f"proxy '{t['proxy']}' is not available on this server; used 'basic'")
            t["proxy"] = "basic"
        if isinstance(t.get("formats"), list):
            keep = [f for f in t["formats"] if fmt_name(f) not in AI_FORMATS]
            for f in t["formats"]:
                if fmt_name(f) in AI_FORMATS:
                    warnings.append(f"format '{fmt_name(f)}' works here only on a single scrape, or use /v2/extract; "
                                    "removed")
            t["formats"] = keep or ["markdown"]
    return body


def call_with_key_retry(method, path, body, timeout, warnings):
    status, j, to = call_api(method, path, body, timeout)
    if status == 400 and isinstance(j, dict):
        msg = json.dumps(j.get("details") or j.get("error") or "")
        if "nrecognized key" in msg:
            keys = set(re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]", msg)) & set(body)
            if keys:
                for k in keys:
                    body.pop(k, None)
                    warnings.append(f"removed field '{k}' rejected by the API")
                status, j, to = call_api(method, path, body, timeout)
    return status, j, to


# ------------------------------------------------------------------ scrape logic
def main_text(j, formats):
    d = (j or {}).get("data") or {}
    names = [fmt_name(f) for f in formats] if formats else ["markdown"]
    if "markdown" in names:
        return d.get("markdown") or ""
    for k in ("html", "rawHtml"):
        if k in names and d.get(k):
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", d[k])))
    return None  # links/screenshot/json only: no thin check


def classify(status, j, timed_out, formats):
    """-> (reason or None for ok, site_status)"""
    if timed_out:
        return "timeout", 0
    j = j or {}
    if not j.get("success"):
        e = str(j.get("error") or "") + " " + str(j.get("code") or "")
        el = e.lower()
        if "antibot" in el:
            return "antibot", 0
        if "dns" in el or "enotfound" in el or "could not be resolved" in el or "name_not_resolved" in el:
            return "dns", 0
        if "ssl" in el or "certificate" in el or "tls" in el:
            return "tls", 0
        if "timed out" in el or "timeout" in el or status == 408:
            return "timeout", 0
        if "insecure" in el or "private" in el:
            return "blocked_target", 0
        if "unsupported" in el or "not supported" in el:
            return "unsupported", 0
        if "all scraping engines failed" in el or status >= 500 or status == 0:
            return "engine_failed", 0
        return "other", 0
    meta = (j.get("data") or {}).get("metadata") or {}
    st = int(meta.get("statusCode") or 200)
    if st in (404, 410):
        return "not_found", st
    if st in (401, 403, 429):
        return "antibot", st
    if st >= 500:
        return "site_error", st
    if st >= 400:
        return "other", st
    text = main_text(j, formats)
    if text is not None:
        if len(text.strip()) < THIN:
            return ("antibot" if CHALLENGE.search(text) else "js_empty"), st
        if CHALLENGE.search(text[:3000]) and len(text) < 5000:
            return "antibot", st
    return None, st


def content_len(j, formats):
    t = main_text(j, formats)
    return len(t.strip()) if t is not None else 0


def cap_output(j, max_chars):
    d = (j or {}).get("data")
    if not isinstance(d, dict):
        return
    cut = False
    if isinstance(d.get("markdown"), str) and len(d["markdown"]) > max_chars:
        d["markdown"] = d["markdown"][:max_chars]; cut = True
    for k in ("html", "rawHtml"):
        if isinstance(d.get(k), str) and len(d[k]) > HTML_CAP:
            d[k] = d[k][:HTML_CAP]; cut = True
    for k in ("links", "images"):
        if isinstance(d.get(k), list):
            seen, out = set(), []
            for x in d[k]:
                key = x if isinstance(x, str) else json.dumps(x, sort_keys=True)
                if key not in seen:
                    seen.add(key); out.append(x)
            if len(out) > LIST_CAP:
                out = out[:LIST_CAP]; cut = True
            d[k] = out
    if cut:
        d["truncated"] = True


def cache_key(body):
    parts = {k: body.get(k) for k in ("url", "formats", "onlyMainContent", "includeTags", "excludeTags", "mobile")}
    h = {k.lower(): v for k, v in (body.get("headers") or {}).items()} if isinstance(body.get("headers"), dict) else {}
    if h.get("user-agent") or h.get("accept-language"):  # another identity is another copy (default keys unchanged)
        parts["identity"] = [h.get("user-agent"), h.get("accept-language")]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def cache_get(key, max_age_s):
    row = db("SELECT created, body FROM cache WHERE key=?", (key,), one=True)
    if row and time.time() - row[0] < max_age_s:
        return json.loads(zlib.decompress(row[1]))
    return None


_cache_writes = [0]


def cache_put(key, url, j):
    blob = zlib.compress(json.dumps(j).encode(), 6)
    db("INSERT OR REPLACE INTO cache(key,url,created,size,body) VALUES(?,?,?,?,?)", (key, url, time.time(), len(blob), blob))
    _cache_writes[0] += 1
    if _cache_writes[0] % 100 == 0:
        db("DELETE FROM cache WHERE created < ?", (time.time() - 7 * 86400,))
        total = (db("SELECT COALESCE(SUM(size),0) FROM cache", one=True) or [0])[0]
        while total > CACHE_MAX_BYTES:
            db("DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY created LIMIT 200)")
            total = (db("SELECT COALESCE(SUM(size),0) FROM cache", one=True) or [0])[0]


def site(dom):
    r = db("SELECT needs_wait, block_count, first_block, blocked_until FROM sites WHERE domain=?", (dom,), one=True)
    return r or (0, 0, 0, 0)


def note_outcome(dom, reason, used_wait_fix):
    now = time.time()
    db("INSERT OR IGNORE INTO sites(domain) VALUES(?)", (dom,))
    if reason is None:
        db("UPDATE sites SET block_count=0, first_block=0, last_ok=?" + (", needs_wait=1" if used_wait_fix else "") +
           " WHERE domain=?", (now, dom))
    elif reason == "antibot":
        nw, bc, fb, bu = site(dom)
        if not fb or now - fb > BLOCK_WINDOW:
            bc, fb = 0, now
        bc += 1
        until = now + FAILFAST_FOR if bc >= BLOCKS_TO_FAILFAST else bu
        db("UPDATE sites SET block_count=?, first_block=?, blocked_until=? WHERE domain=?", (bc, fb, until, dom))


def dns_ok(host):
    try:
        socket.getaddrinfo(host, None)
        return True
    except OSError:
        return False


def do_scrape(body, headers, warnings):
    """-> (http_status, response_json, meta dict)"""
    t0 = time.time()
    ident = body.pop("_identity", None)
    url = body.get("url") or ""
    host = (urlparse(url).hostname or "").lower()
    dom = domain_of(url)
    formats = body.get("formats") or ["markdown"]
    meta = {"attempts": 0, "cached": False, "retried": [], "warnings": warnings, "domain": dom}
    if ident:
        meta["identity"] = ident
    # A refused bot identity says nothing about normal scraping: it neither trips nor counts toward fail-fast.
    bot = bool(ident and ident.get("identity") in BOT_IDENTITIES)
    if not host:
        return 400, {"success": False, "error": "a valid url is required", "failureReason": "other", "frontdoor": meta}, meta
    if not dns_ok(host):
        return 500, {"success": False, "error": f"DNS lookup failed for {host}", "failureReason": "dns", "frontdoor": meta}, meta
    nw, bc, fb, bu = site(dom)
    if bu > time.time() and headers.get("x-frontdoor-no-failfast") != "1" and not bot:
        meta["failfast"] = True
        return 500, {"success": False, "failureReason": "antibot", "retryAfter": int(bu - time.time()),
                     "error": f"{dom} blocked this server {bc} times recently; not retried until the block window ends",
                     "frontdoor": meta}, meta
    max_age = body.get("maxAge")
    key = cache_key(body)
    if max_age != 0:
        hit = cache_get(key, min(CACHE_TTL, (max_age / 1000) if isinstance(max_age, (int, float)) and max_age > 0 else CACHE_TTL))
        if hit:
            meta["cached"] = True
            cap_output(hit, int(headers.get("x-max-chars") or MD_CAP))
            hit["frontdoor"] = meta
            return 200, hit, meta
    if nw and not body.get("waitFor"):
        body["waitFor"] = 3000
        meta["retried"].append("remembered_wait")
    orig_timeout = int(body.get("timeout") or 30000)
    budget = min(240.0, max(60.0, orig_timeout / 1000 * 1.5))
    deadline = t0 + budget
    sem = host_sem(host)
    if not sem.acquire(timeout=max(1.0, deadline - time.time() - 10)):
        return 503, {"success": False, "failureReason": "timeout", "error": "front door: too many requests to this host",
                     "frontdoor": meta}, meta
    try:
        best = None  # (reason, status, j, http, length)
        tried, cur = set(), dict(body)
        used_wait_fix = False
        while True:
            left = deadline - time.time()
            if meta["attempts"] and left < 20:
                break
            if meta["attempts"]:
                cur["timeout"] = max(1000, min(orig_timeout, int((left - 5) * 1000)))
            meta["attempts"] += 1
            http, j, timed_out = call_with_key_retry("POST", "/v2/scrape", cur, (cur.get("timeout") or orig_timeout) / 1000 + 20, warnings)
            reason, st = classify(http, j, timed_out, formats)
            length = content_len(j, formats) if j and j.get("success") else 0
            cand = (reason, st, j, http, length)
            if best is None or (best[0] is not None and (reason is None or length > best[4])):
                if reason is None and "wait" in tried and meta["retried"][-1:] == ["wait"]:
                    used_wait_fix = True
                best = cand
            if reason is None:
                break
            nxt = None
            if reason == "js_empty":
                if "wait" not in tried and int(cur.get("waitFor") or 0) < 3000:
                    nxt = "wait"
                elif "fullpage" not in tried and cur.get("onlyMainContent", True) is not False:
                    nxt = "fullpage"
            elif reason in ("engine_failed", "timeout", "antibot") or (reason == "site_error" and st in TRANSIENT_STATUS) \
                    or (http >= 500 and reason not in ("dns", "tls", "blocked_target", "not_found")):
                if "retry" not in tried:
                    nxt = "retry"
            if not nxt or meta["attempts"] >= 4:
                break
            tried.add(nxt)
            meta["retried"].append(nxt)
            if nxt == "wait":
                cur["waitFor"] = 3000
            elif nxt == "fullpage":
                cur["onlyMainContent"] = False
            elif nxt == "retry":
                time.sleep(2)
        reason, st, j, http, length = best
        j = j or {"success": False}
        if reason:
            j["failureReason"] = reason
        else:
            if j.get("success") and http < 300:
                cache_put(key, url, j)
        if not bot:
            note_outcome(dom, reason, used_wait_fix)
        elif reason or int(((j.get("data") or {}).get("metadata") or {}).get("statusCode") or 200) >= 400:
            warnings.append(BOT_NOTE)
        cap_output(j, int(headers.get("x-max-chars") or MD_CAP))
        j["frontdoor"] = meta
        meta["reason"] = reason
        return (http or 500), j, meta
    finally:
        sem.release()


# ------------------------------------------------------------------ map fallback
def links_of(j):
    out = []
    for x in ((j or {}).get("data") or {}).get("links") or []:
        u = x if isinstance(x, str) else (x or {}).get("url")
        if u:
            out.append(u)
    return out


def do_map(body, headers, warnings):
    t0 = time.time()
    http, j, to = call_with_key_retry("POST", "/v2/map", body, float(body.get("timeout") or 60000) / 1000 + 30, warnings)
    links = [(x if isinstance(x, str) else x.get("url")) for x in (j or {}).get("links") or []] if isinstance(j, dict) else []
    meta = {"warnings": warnings}
    if len(links) >= 5:
        j["frontdoor"] = meta
        return http, j, meta, len(links)
    start = body.get("url") or ""
    host = domain_of(start)
    limit = int(body.get("limit") or 5000)
    found = list(dict.fromkeys(l for l in links if l))

    def scrape_links(u):
        _h, sj, _t = call_api("POST", "/v2/scrape", {"url": u, "formats": ["links"], "onlyMainContent": False,
                                                       "timeout": 30000, "maxAge": 0}, 60)
        return [urljoin(u, l) for l in links_of(sj)] if sj and sj.get("success") else []

    def same_site(u):
        p = urlparse(u)
        return p.scheme in ("http", "https") and domain_of(u) == host and not SKIP_EXT.search(p.path)

    with host_sem(urlparse(start).hostname or host):
        first = [u.split("#")[0] for u in scrape_links(start) if same_site(u)]
    found += first
    nav = sorted(dict.fromkeys(first), key=lambda u: (0 if NAV_HINT.search(urlparse(u).path) else 1,
                                                      urlparse(u).path.count("/"), len(u)))
    for u in [u for u in nav if u.rstrip("/") != start.rstrip("/")][:3]:
        if time.time() - t0 > 150:
            break
        with host_sem(urlparse(u).hostname or host):
            found += [v.split("#")[0] for v in scrape_links(u) if same_site(v)]
    found = list(dict.fromkeys(found))[:limit]
    meta["fallback"] = "link_crawl"
    meta["stock_links"] = len(links)
    return 200, {"success": True, "links": [{"url": u} for u in found], "frontdoor": meta}, meta, len(found)


# ------------------------------------------------------------------ LLM bridge (step 12): AI formats, extract, classify
EXTRACT_JOBS = {}  # id -> {"created", "status", "result"}; kept in memory for a day
EXTRACT_TTL = 24 * 3600
LLM_STATUS = {"llm_bad_request": 400, "llm_unavailable": 503, "llm_failed": 502}
AI_TOOLS = {"firecrawl_extract", "firecrawl_classify", "firecrawl_models", "firecrawl_ask"}
EXTRACT_SCRAPE_KEYS = {"onlyMainContent", "includeTags", "excludeTags", "waitFor", "timeout", "headers", "location",
                       "mobile", "identity", "maxAge", "skipTlsVerification", "blockAds"}


def record_llm(agent, feature, meta, ok, reason=None):
    meta = meta or {}
    db("INSERT INTO llm_calls VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
       (time.time(), datetime.now(timezone.utc).strftime("%Y-%m-%d"), agent, feature, meta.get("model") or "",
        meta.get("served") or "", int(ok), float(meta.get("seconds") or 0), int(meta.get("input_tokens") or 0),
        int(meta.get("output_tokens") or 0), int(bool(meta.get("fallback_from"))), reason or ""))


def ai_format(f, url, md, model, think):
    """One Firecrawl AI format, answered from the page's markdown -> (response field, value, llm meta)."""
    name, o = fmt_name(f), (f if isinstance(f, dict) else {})
    head = f"Page URL: {url}\n\n"
    if name == "summary":
        v, m = BRIDGE.chat(model, llm.SYS_SUMMARY, head + "Summarise this page. Page content:", md, think=think)
        return "summary", v, m
    if name == "json":
        schema = o.get("schema") if isinstance(o.get("schema"), dict) else None
        task = str(o.get("prompt") or "Extract the page's main information as JSON.")
        if schema:
            task += "\n\nThe JSON must match this JSON Schema:\n" + json.dumps(schema)
        v, m = BRIDGE.chat(model, llm.SYS_EXTRACT, head + task + "\n\nPage content:", md, schema=schema,
                           want_json=True, think=think)
        return "json", v, m
    if name in ("question", "query"):
        q = str(o.get("question") or o.get("prompt") or "").strip()
        if not q:
            raise llm.LLMError("llm_bad_request", f"format '{name}' needs a {'question' if name == 'question' else 'prompt'}")
        v, m = BRIDGE.chat(model, llm.SYS_ANSWER, head + f"Question: {q}\n\nPage content:", md, think=think)
        return "answer", v, m
    q = str(o.get("query") or "").strip()
    if not q:
        raise llm.LLMError("llm_bad_request", "format 'highlights' needs a query")
    v, m = BRIDGE.chat(model, llm.SYS_HIGHLIGHTS, head + f"Query: {q}\n\nPage content:", md, think=think)
    return "highlights", v, m


def apply_ai_formats(j, req, url, agent, warnings):
    """Fill Firecrawl's fields (json, summary, answer, highlights) on a successful scrape. A failed format leaves the
    rest of the scrape intact: it adds a warning, frontdoor.llm[].error and a top-level failureReason."""
    d = j.setdefault("data", {})
    md = d.get("markdown") or ""
    results, reasons = [], []
    for f in req["formats"]:
        try:
            field, v, m = ai_format(f, url, md, req["model"], req["think"])
            d[field] = v
            results.append({"format": fmt_name(f), **m})
            record_llm(agent, fmt_name(f), m, True)
        except llm.LLMError as e:
            reasons.append(e.reason)
            results.append({"format": fmt_name(f), "reason": e.reason, "error": e.message})
            warnings.append(f"format '{fmt_name(f)}' failed: {e.message}")
            record_llm(agent, fmt_name(f), e.meta, False, e.reason)
    j.setdefault("frontdoor", {})["llm"] = results
    if reasons:
        j["failureReason"] = reasons[0]
    elif not req["keep_markdown"]:
        d.pop("markdown", None)


def fetch_markdown(url, scrape_options, warnings, main_only=False):
    """Scrape one page through the normal path (retries, cache, identities) -> (markdown or "", failureReason).
    Extraction reads the whole page by default (see sanitize); classification only the main content."""
    sb = {k: v for k, v in (scrape_options or {}).items() if k in EXTRACT_SCRAPE_KEYS}
    sb.update(url=url, formats=["markdown"])
    sb.setdefault("onlyMainContent", main_only)
    sb = sanitize("/v2/scrape", sb, warnings)
    sb.pop("_llm", None)
    _http, j, meta = do_scrape(sb, {}, warnings)
    reason = meta.get("reason") if "reason" in meta else j.get("failureReason")
    md = ((j.get("data") or {}).get("markdown") or "") if j.get("success") else ""
    return (md if reason is None else ""), (reason or (None if md else "other"))


def run_extract(body, agent, warnings):
    """Firecrawl's /v2/extract, answered locally: scrape up to 10 pages, one LLM call over all of them.
    -> (http status, Firecrawl-shaped status response)"""
    t0 = time.time()
    urls = body.get("urls") or ([body["url"]] if body.get("url") else [])
    if isinstance(urls, str):
        urls = [urls]
    prompt, schema = str(body.get("prompt") or "").strip(), body.get("schema")
    schema = schema if isinstance(schema, dict) else None
    if not isinstance(urls, list) or not urls or not (prompt or schema):
        return 400, {"success": False, "status": "failed", "failureReason": "llm_bad_request",
                     "error": "extract needs urls (1-10) and a prompt or a schema"}
    if len(urls) > 10:
        warnings.append(f"only the first 10 of {len(urls)} URLs are used")
    clean = []
    for u in [str(u) for u in urls][:10]:
        if "*" in u:
            u = u.split("*")[0].rstrip("/")
            warnings.append(f"wildcards are not supported here; used {u} only (map or crawl the site first)")
        if u and u not in clean:
            clean.append(u)
    for k in ("enableWebSearch", "allowExternalLinks"):
        if body.get(k):
            warnings.append(f"{k} is not supported here; only the given pages are read")
    from concurrent.futures import ThreadPoolExecutor
    so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else {}
    with ThreadPoolExecutor(min(4, len(clean))) as ex:
        pages = list(ex.map(lambda u: (u, *fetch_markdown(u, so, warnings)), clean))
    sources = [{"url": u, "ok": bool(md), "failureReason": r} for u, md, r in pages]
    got = [(u, md) for u, md, _r in pages if md]
    fd = {"sources": sources, "warnings": warnings}
    if not got:
        return 200, {"success": False, "status": "failed", "error": "none of the pages could be read",
                     "failureReason": next((r for _u, _m, r in pages if r), "other"), "frontdoor": fd}
    text = "\n\n".join(llm.page_block(u, md) for u, md in got)
    task = prompt or "Extract the information described by the schema."
    if schema:
        task += "\n\nThe JSON must match this JSON Schema:\n" + json.dumps(schema)
    system = llm.SYS_EXTRACT + (("\n\n" + str(body["systemPrompt"])) if body.get("systemPrompt") else "")
    try:
        data, m = BRIDGE.chat(body.get("model"), system, task + "\n\nPages:", text, schema=schema, want_json=True,
                              think=bool(body.get("think")))
    except llm.LLMError as e:
        record_llm(agent, "extract", e.meta, False, e.reason)
        fd["llm"] = e.meta
        return LLM_STATUS.get(e.reason, 502), {"success": False, "status": "failed", "error": e.message,
                                                "failureReason": e.reason, "frontdoor": fd}
    record_llm(agent, "extract", m, True)
    fd["llm"] = m
    fd["seconds"] = round(time.time() - t0, 1)
    return 200, {"success": True, "status": "completed", "data": data, "frontdoor": fd,
                 "expiresAt": datetime.fromtimestamp(time.time() + EXTRACT_TTL, timezone.utc).isoformat()}


def norm_text(t):
    """For quote checking: markdown links and emphasis removed, punctuation spacing and case ignored."""
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t or "")
    t = re.sub(r"[*_`#>|]+", " ", t)
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = t.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", t).strip().lower()


def verify_quotes(quotes, pages):
    """Keep only quotes that appear in the pages (each part, for a quote with an ellipsis). -> (kept, dropped)"""
    texts = {u: norm_text(md) for u, md in pages}
    kept, dropped = [], 0
    for q in (quotes or [])[:3]:
        if not isinstance(q, dict) or not str(q.get("text") or "").strip():
            continue
        # normalise first: an ellipsis inside a quoted markdown link ("[A Light in the ...](url)") must not split the link
        parts = [p for p in (x.strip(" .\"'") for x in re.split(r"\.\.\.|\u2026", norm_text(str(q["text"]))))
                 if len(p) >= 4]
        order = [q.get("url")] + [u for u in texts if u != q.get("url")]
        hit = next((u for u in order if u in texts and parts and all(p in texts[u] for p in parts)), None)
        if hit:
            kept.append({"text": str(q["text"]).strip()[:400], "url": hit})
        else:
            dropped += 1
    return kept, dropped


def run_ask(body, agent, warnings):
    """/v2/ask: a short answer from 1-10 pages, with quotes the server checks against the pages."""
    t0 = time.time()
    question = str(body.get("question") or "").strip()
    urls = body.get("urls") or ([body["url"]] if body.get("url") else [])
    if isinstance(urls, str):
        urls = [urls]
    if not question or not isinstance(urls, list) or not urls:
        return 400, {"success": False, "failureReason": "llm_bad_request", "error": "ask needs a question and a url"}
    if len(urls) > 10:
        warnings.append(f"only the first 10 of {len(urls)} URLs are used")
    clean = []
    for u in [str(u) for u in urls][:10]:
        if u not in clean:
            clean.append(u)
    from concurrent.futures import ThreadPoolExecutor
    so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else {}
    with ThreadPoolExecutor(min(4, len(clean))) as ex:
        pages = list(ex.map(lambda u: (u, *fetch_markdown(u, so, warnings)), clean))
    sources = [{"url": u, "ok": bool(md), "failureReason": r} for u, md, r in pages]
    got = [(u, md) for u, md, _r in pages if md]
    fd = {"sources": sources, "warnings": warnings}
    if not got:
        return 200, {"success": False, "error": "none of the pages could be read",
                     "failureReason": next((r for _u, _m, r in pages if r), "other"), "frontdoor": fd}
    text = "\n\n".join(llm.page_block(u, md) for u, md in got)
    try:
        out, m = BRIDGE.chat(body.get("model"), llm.SYS_ASK, f"Question: {question}\n\nPages:", text,
                             schema=llm.ASK_SCHEMA, want_json=True, think=bool(body.get("think")))
    except llm.LLMError as e:
        record_llm(agent, "ask", e.meta, False, e.reason)
        return LLM_STATUS.get(e.reason, 502), {"success": False, "failureReason": e.reason, "error": e.message,
                                                "frontdoor": {**fd, "llm": e.meta}}
    out = out if isinstance(out, dict) else {}
    found = bool(out.get("found"))
    quotes, dropped = verify_quotes(out.get("quotes"), got) if found else ([], 0)
    if dropped:
        warnings.append(f"{dropped} quote(s) were not found word for word on the page and were removed")
    verified = found and bool(quotes)
    if found and not quotes:
        warnings.append("answer not backed by a quote from the page; check it")
    record_llm(agent, "ask", m, True)
    fd.update(llm=m, seconds=round(time.time() - t0, 1))
    return 200, {"success": True, "data": {"answer": str(out.get("answer") or "").strip(), "found": found,
                                            "verified": verified, "quotes": quotes}, "frontdoor": fd}


def start_extract(body, agent, warnings):
    now = time.time()
    for k in [k for k, v in list(EXTRACT_JOBS.items()) if now - v["created"] > EXTRACT_TTL]:
        EXTRACT_JOBS.pop(k, None)
    jid = str(__import__("uuid").uuid4())
    EXTRACT_JOBS[jid] = {"created": now, "status": "processing", "result": None}

    def work():
        try:
            st, res = run_extract(body, agent, warnings)
        except Exception as e:  # noqa: BLE001
            log(event="error", ep="/v2/extract", error=f"{type(e).__name__}: {e}"[:300])
            st, res = 500, {"success": False, "status": "failed", "error": "front door internal error",
                            "failureReason": "other"}
        EXTRACT_JOBS[jid].update(status=res.get("status", "failed"), result=res)
        record(agent, "/v2/extract", ",".join(sorted({domain_of(str(u)) for u in (body.get("urls") or [])}))[:200],
               "ok" if res.get("success") else "failed", None if res.get("success") else res.get("failureReason"),
               time.time() - now)

    threading.Thread(target=work, daemon=True).start()
    return {"success": True, "id": jid, "urlTrace": [], "frontdoor": {"warnings": warnings}}


def extract_status(jid):
    job = EXTRACT_JOBS.get(jid)
    if not job:
        return 404, {"success": False, "error": "extract job not found (jobs are kept for 24 hours, and not across "
                                                 "a restart of the front door)"}
    if job["result"] is None:
        return 200, {"success": True, "status": "processing", "data": [],
                     "expiresAt": datetime.fromtimestamp(job["created"] + EXTRACT_TTL, timezone.utc).isoformat()}
    return 200, job["result"]


def run_classify(body, agent, warnings):
    """/v2/classify: questions about a page or a text, answered by a classification model with probabilities."""
    t0 = time.time()
    text = str(body.get("text") or "")
    url = body.get("url")
    try:
        questions = llm.classify_questions(body.get("questions"))
    except llm.LLMError as e:
        return 400, {"success": False, "failureReason": e.reason, "error": e.message}
    fd = {"warnings": warnings}
    if not text and url:
        so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else {}
        text, reason = fetch_markdown(str(url), so, warnings, main_only=True)
        if not text:
            return 200, {"success": False, "failureReason": reason, "error": f"the page could not be read ({reason})",
                         "frontdoor": fd}
    if not text:
        return 400, {"success": False, "failureReason": "llm_bad_request", "error": "classify needs url or text"}
    try:
        answers, m = BRIDGE.systemone(body.get("model"), text, questions)
    except llm.LLMError as e:
        record_llm(agent, "classify", e.meta, False, e.reason)
        return LLM_STATUS.get(e.reason, 502), {"success": False, "failureReason": e.reason, "error": e.message,
                                                "frontdoor": {**fd, "llm": e.meta}}
    record_llm(agent, "classify", m, True)
    fd.update(llm=m, seconds=round(time.time() - t0, 1))
    return 200, {"success": True, "data": {"answers": llm.classify_answers(answers)}, "frontdoor": fd}


def models_reply():
    return {"success": True, "data": BRIDGE.info(), "auto": BRIDGE.auto,
            "configured": BRIDGE.enabled, "error": BRIDGE.error}


# ------------------------------------------------------------------ search (Google and Bing via the stealth browser)
# Result pages are rendered by Camoufox through the Firecrawl API (the front door cannot reach the browsers directly).
SEARCH_ENGINES = ("google", "bing")
# Paid engines: used only when a request names them (or "all"); each is capped per calendar month (UTC).
PAID_ENGINES = ("parallel", "exa", "tavily")
ALL_ENGINES = SEARCH_ENGINES + PAID_ENGINES
# The free engines this server uses (FC_SEARCH_ENGINES); Google can be left out entirely.
FREE_ENGINES = tuple(e for e in SEARCH_ENGINES
                     if e in [x.strip().lower() for x in os.environ.get("FC_SEARCH_ENGINES", "google,bing").split(",")])
# Merge weights from the 10 Dec benchmark (50 queries, top 5 read and scored 0-3): Google 2.84, Exa 2.84, Parallel 2.64,
# Tavily 1.84 (Bing was not scored on its own and keeps its 7b weight).
ENGINE_WEIGHT = {"google": 1.0, "bing": 0.85, "parallel": 0.93, "exa": 1.0, "tavily": 0.65}
# Google rate-limited at one page per 4 s sustained (10 Dec); 15 s is the starting point, tuned from the pause log.
ENGINE_GAP = {"google": float(os.environ.get("GOOGLE_GAP_S", "15")), "bing": float(os.environ.get("BING_GAP_S", "2")),
              "parallel": 0.0, "exa": 0.0, "tavily": 0.0}
PAUSE_BASE, PAUSE_MAX = 300, 3600  # 5 minutes doubling to an hour; the next real search after it is the test
GOOGLE_CONSENT = "SOCS=CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg"
KEYS_FILE = os.environ.get("SEARCH_KEYS_FILE", "/secrets/search_keys.env")
KEY_NAMES = {"parallel": "PARALLEL_SEARCH_API_KEY", "exa": "EXA_API_KEY", "tavily": "TAVILY_API_KEY"}
PAID_CAP_USD = float(os.environ.get("PAID_CAP_USD", "50"))
PAID_WARN_PCT = float(os.environ.get("PAID_WARN_PCT") or 80)  # /stats paid.<engine>.warn from this share of the cap
TAVILY_USD_PER_CREDIT = 0.008  # pay-as-you-go price; the free monthly credits are not subtracted (the count overstates)


class EngineGate:
    """One queue per engine: a minimum gap between page requests, and a pause after a CAPTCHA or block."""

    def __init__(self, name):
        self.name, self.lock = name, threading.Lock()
        self.next_at = 0.0
        self.paused_until = 0.0
        self.strikes = 0
        self.errors = 0

    def paused(self):
        return self.paused_until > time.time()

    def wait_turn(self, deadline):
        with self.lock:
            now = time.time()
            start = max(now, self.next_at)
            if start > deadline:
                return False
            self.next_at = start + ENGINE_GAP[self.name]
        if start > now:
            time.sleep(start - now)
        return True

    def blocked(self):
        with self.lock:
            self.strikes += 1
            self.paused_until = time.time() + min(PAUSE_MAX, PAUSE_BASE * 2 ** (self.strikes - 1))

    def ok(self):
        with self.lock:
            self.strikes = 0
            self.errors = 0

    def pause_until(self, until):
        with self.lock:
            self.paused_until = max(self.paused_until, until)

    def error(self):
        """Two failures in a row count as a block: a refusal does not always reach us as one (Firecrawl turns a 429
        into a generic failure)."""
        with self.lock:
            self.errors += 1
            hit = self.errors >= 2
        if hit:
            self.blocked()
            with self.lock:
                self.errors = 0


GATES = {e: EngineGate(e) for e in ALL_ENGINES}
# The server's Google account session, as the browser last reported it on a results page (<meta name="fc-google-…">):
# signed_in (real links), lapsed (session present but Google serves /goto links) or none (no session file).
GOOGLE_SESSION = {"state": "unknown", "checked": 0.0, "last_signed_in": 0.0, "resolved": ""}


def visible(s):
    s = re.sub(r"(?is)<(script|style|noscript|template|svg|path)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<(script|style|svg)[^>]*>.*$", " ", s)  # a block cut off by the window
    s = re.sub(r"<[^>]*$", " ", s)                              # a tag cut off by the window
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def google_snippet(t):
    """Google repeats 'site name + breadcrumb' twice before the description; keep what follows."""
    for k in range(8, min(260, len(t) // 2)):
        if t[:k].strip() and t[:k].strip() == t[k:2 * k].strip() and (len(t) == 2 * k or t[2 * k - 1] == " " or t[2 * k] == " "):
            t = t[2 * k:]
            break
    t = re.sub(r"^(\S+\s+)?https?://\S+(\s*›\s*[^›]{1,40}?)*\s(?=[A-Z0-9])", "", t.strip())
    t = re.sub(r"\s*(Read more|More results from|Missing:|Show more)\b.*$", "", t)
    return t.strip()[:300]


def render(url, headers, timeout_s):
    body = {"url": url, "formats": ["rawHtml"], "onlyMainContent": False, "maxAge": 0, "storeInCache": False,
            "timeout": int(max(5, timeout_s) * 1000)}
    if headers:
        body["headers"] = headers
    http_, j, timed_out = call_api("POST", "/v2/scrape", body, timeout_s + 15)
    if timed_out:
        return None, 0, "timeout"
    if not j.get("success"):
        return None, 0, "error"
    d = j.get("data") or {}
    return d.get("rawHtml") or "", int((d.get("metadata") or {}).get("statusCode") or 200), None


def note_google_session(page):
    m = re.search(r'<meta name="fc-google-session" content="([a-z_]+)">', page[:20000])
    r = re.search(r'<meta name="fc-google-resolved" content="([0-9/]+)">', page[:20000])
    if not m:
        return
    now = time.time()
    GOOGLE_SESSION.update(state=m.group(1), checked=now, resolved=r.group(1) if r else "")
    if m.group(1) == "signed_in":
        GOOGLE_SESSION["last_signed_in"] = now


def parse_google(page):
    """-> (results, status, unresolved). Results: list of (url, title, snippet). A result whose real address the
    browser could not get (still a /goto link) is dropped and counted in `unresolved`."""
    note_google_session(page)
    unresolved = 0
    vis = visible(page)
    low = vis.lower()
    if "unusual traffic" in low or "our systems have detected" in low or "/sorry/index" in page[:5000]:
        return [], "captcha", 0
    out, seen = [], set()
    h3s = list(re.finditer(r"<h3[^>]*>(.*?)</h3>", page, re.S))
    for i, m in enumerate(h3s):
        title = visible(m.group(1))
        if not title or title.lower().startswith("ai mode") or title.lower() in ("people also ask", "videos", "images"):
            continue
        before = page[max(0, m.start() - 1500):m.start()]
        # Sitelinks put the link inside the heading; ordinary results wrap the heading in it (the last link before).
        hrefs = re.findall(r'href="([^"]+)"', m.group(1)) or re.findall(r'href="([^"]+)"', before)
        if not hrefs:
            continue
        href = html.unescape(hrefs[0] if re.search(r'href="', m.group(1)) else hrefs[-1])
        url = None
        if href.startswith("/goto?"):
            unresolved += "Sponsored" not in before
            continue
        if href.startswith("/url?"):
            url = (urllib.parse.parse_qs(urlparse(href).query).get("q") or [None])[0]
        elif href.startswith(("http://", "https://")) and "google." not in (urlparse(href).hostname or ""):
            url = href
        if not url or norm_url(url) in seen:
            continue
        seen.add(norm_url(url))
        end = h3s[i + 1].start() if i + 1 < len(h3s) else m.end() + 4000
        out.append((url, title, google_snippet(visible(page[m.end():min(end, m.end() + 4000)]))))
    if not out:
        if "before you continue" in low:
            return [], "consent", unresolved
        if unresolved:
            return [], "no_real_links", unresolved  # session lapsed and the browser's fallback ran out of time
        return [], ("parse_error" if len(vis) > 500 else "error"), unresolved
    return out, "ok", unresolved


def decode_bing(u):
    if "bing.com/ck/a" not in u:
        return u
    try:
        v = urllib.parse.parse_qs(urlparse(u).query).get("u", [""])[0]
        if v.startswith("a1"):
            import base64
            v = v[2:]
            return base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        pass
    return u


def parse_bing(page):
    if "b_captcha" in page or re.search(r"verify you are human|solve the challenge", visible(page[:200000]), re.I):
        return [], "captcha"
    out, seen = [], set()
    for blk in re.findall(r'<li class="b_algo"[^>]*>(.*?)</li>', page, re.S):
        a = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not a:
            continue
        url = decode_bing(html.unescape(a.group(1)))
        if not url.startswith(("http://", "https://")) or norm_url(url) in seen:
            continue
        seen.add(norm_url(url))
        p = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        out.append((url, visible(a.group(2)), visible(p.group(1))[:300] if p else ""))
    if not out:
        return [], ("parse_error" if "b_results" in page else "error")
    return out, "ok"


def engine_url(engine, q, lang, country, page, tbs):
    if engine == "google":
        params = {"q": q, "hl": lang, "gl": country.lower(), "num": 10, "start": (page - 1) * 10}
        if tbs:
            params["tbs"] = tbs
        return "https://www.google.com/search?" + urllib.parse.urlencode(params)
    mk = f"{lang}-{country.upper()}"
    params = {"q": q, "setlang": mk, "cc": country.upper(), "mkt": mk}
    if page > 1:
        params.update(first=(page - 1) * 10 + 1, FORM="PERE")  # without FORM, Bing ignores `first` on a fresh visit
    if tbs:
        params["filters"] = {"qdr:h": 'ex1:"ez1"', "qdr:d": 'ex1:"ez1"', "qdr:w": 'ex1:"ez2"', "qdr:m": 'ex1:"ez3"',
                             "qdr:y": 'ex1:"ez5"'}.get(tbs, "")
    return "https://www.bing.com/search?" + urllib.parse.urlencode(params)


IMAGE_ENGINES = ("bing", "google")  # image search; Bing by default, Google only when named
# Image links that serve the picture only to search engines' crawlers (Google lists Facebook and Instagram posts this way)
CRAWLER_ONLY_IMAGE_HOSTS = {"lookaside.fbsbx.com", "lookaside.instagram.com"}


def image_url(engine, q, lang, country):
    """One results page per search: both engines ignore paging and date filters for a fresh visitor (checked 12 Dec 2026)."""
    if engine == "google":
        return "https://www.google.com/search?" + urllib.parse.urlencode({"q": q, "udm": 2, "hl": lang, "gl": country.lower()})
    # Bing's UK image market returns unrelated (sometimes adult) images for many queries from this server, while web
    # search there is fine and the US image market is right (checked on 12 queries, 12 Dec 2026): English uses en-US.
    cc = "US" if lang.split("-")[0] == "en" else country.upper()
    mk = f"{lang.split('-')[0]}-{cc}"
    return "https://www.bing.com/images/search?" + urllib.parse.urlencode({"q": q, "setlang": mk, "cc": cc, "mkt": mk})


def parse_bing_images(page):
    """-> (list of (imageUrl, pageUrl, title, width, height, thumbnailUrl), status)"""
    if "b_captcha" in page or re.search(r"verify you are human|solve the challenge", visible(page[:200000]), re.I):
        return [], "captcha"
    out, seen = [], set()
    for a in re.finditer(r'<a\b[^>]*class="iusc"[^>]*>', page):
        tag = a.group(0)
        m = re.search(r'\sm="([^"]+)"', tag)
        try:
            d = json.loads(html.unescape(m.group(1))) if m else {}
        except ValueError:
            continue
        img, src = str(d.get("murl") or ""), str(d.get("purl") or "")
        if not img.startswith(("http://", "https://")) or not src.startswith(("http://", "https://")) or img in seen:
            continue
        seen.add(img)
        w = re.search(r"expw=(\d+)", tag)
        h = re.search(r"exph=(\d+)", tag)
        out.append((img, src, html.unescape(str(d.get("t") or "")).strip(), int(w.group(1)) if w else None,
                    int(h.group(1)) if h else None, str(d.get("turl") or "") or None))
    if not out:
        return [], ("parse_error" if "iusc" in page or "imgpt" in page else "no_results")
    return out, "ok"


_G_IMG = re.compile(r'\[[01],"([^"]+)",\["(https://encrypted-tbn[^"]+)",\d+,\d+\],\["(https?://[^"]+)",(\d+),(\d+)\]')
_G_SRC = re.compile(r'"2003":\[null,"[^"]*","(https?://(?:[^"\\]|\\.)+)","((?:[^"\\]|\\.)*)"')


def _jstr(x):
    try:
        return json.loads(f'"{x}"')
    except ValueError:
        return x


def parse_google_images(page):
    """-> (list of (imageUrl, pageUrl, title, width, height, thumbnailUrl), status). Each record in the page's data holds
    the thumbnail, the full-size image [url, height, width] and, under "2003", the source page and its title; the grid's
    data-docid order is the order shown."""
    note_google_session(page)
    low = visible(page[:300000]).lower()
    if "unusual traffic" in low or "our systems have detected" in low or "/sorry/index" in page[:5000]:
        return [], "captcha"
    recs = {}
    for m in _G_IMG.finditer(page):
        if m.group(1) in recs:
            continue
        src = _G_SRC.search(page, m.end(), m.end() + 4000)
        if not src:
            continue
        recs[m.group(1)] = (_jstr(m.group(3)), _jstr(src.group(1)), _jstr(src.group(2)).strip(), int(m.group(5)),
                            int(m.group(4)), _jstr(m.group(2)))
    order = [d for d in dict.fromkeys(re.findall(r'data-docid="([^"]+)"', page)) if d in recs] or list(recs)
    out, seen = [], set()
    for d in order:
        r = recs[d]
        if r[0].startswith(("http://", "https://")) and r[1].startswith(("http://", "https://")) and r[0] not in seen:
            seen.add(r[0])
            out.append(r)
    if not out:
        return [], ("parse_error" if "data-docid" in page else "no_results")
    return out, "ok"


def run_engine(engine, q, lang, country, depth, tbs, deadline, kind="web"):
    """-> (ranked list of (url, title, snippet), status, results dropped without a real URL). kind "images": one
    page of (imageUrl, pageUrl, title, width, height, thumbnailUrl)."""
    if kind == "images":
        depth, tbs = 1, None
    gate = GATES[engine]
    if gate.paused():
        return [], "paused until " + datetime.fromtimestamp(gate.paused_until, timezone.utc).strftime("%H:%M UTC"), 0
    results, status, dropped = [], "ok", 0
    for page in range(1, depth + 1):
        if not gate.wait_turn(deadline - 8):
            status = status if results else "timeout"
            break
        left = deadline - time.time()
        if left < 6:
            status = status if results else "timeout"
            break
        raw, st, err = render(image_url(engine, q, lang, country) if kind == "images"
                              else engine_url(engine, q, lang, country, page, tbs),
                              {"Cookie": GOOGLE_CONSENT} if engine == "google" else None, min(40.0, left - 3))
        if err:
            gate.error()
            status = status if results else err
            break
        pm = re.search(r'<meta name="fc-google-paused" content="(\d+)">', raw[:5000]) if engine == "google" else None
        if pm:
            gate.pause_until(int(pm.group(1)))
            status = status if results else "paused until " + datetime.fromtimestamp(int(pm.group(1)), timezone.utc).strftime("%H:%M UTC")
            break
        if st in (403, 429):
            gate.blocked()
            status = "blocked"
            break
        unres = 0
        if kind == "images":
            items, pst = (parse_google_images if engine == "google" else parse_bing_images)(raw)
        elif engine == "google":
            items, pst, unres = parse_google(raw)
            dropped += unres
        else:
            items, pst = parse_bing(raw)
        if pst == "captcha":
            gate.blocked()
            status = "captcha"
            break
        if pst != "ok":
            status = status if results else pst
            break
        gate.ok()
        results += items
        # Follow the engine's own "next page" link: a page can hold few ordinary results (Bing's AI summary and ads
        # can push all but two off page 1) and still have more pages.
        has_next = ('title="Next page"' in raw) if engine == "bing" else ('id="pnnext"' in raw or len(items) + unres >= 8)
        if not has_next or kind == "images":
            break
    return results, status, dropped


def norm_url(u):
    p = urlparse(u.split("#")[0])
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    return f"{host}{p.path.rstrip('/')}" + (f"?{p.query}" if p.query else "")


# ------------------------------------------------------------------ paid search engines (Parallel, Exa, Tavily)
def load_search_keys():
    """KEY=value lines from the mounted secrets file. Values never leave this process except to their provider."""
    keys = {}
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            env = {}
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return keys
    for engine, name in KEY_NAMES.items():
        if env.get(name):
            keys[engine] = env[name]
    return keys


PAID_KEYS = load_search_keys()
_paid_lock = threading.Lock()
TAVILY_COUNTRY = {"gb": "united kingdom", "uk": "united kingdom", "us": "united states", "ie": "ireland",
                  "de": "germany", "fr": "france", "es": "spain", "it": "italy", "nl": "netherlands", "be": "belgium",
                  "pt": "portugal", "at": "austria", "ch": "switzerland", "se": "sweden", "no": "norway", "dk": "denmark",
                  "fi": "finland", "pl": "poland", "cz": "czech republic", "gr": "greece", "tr": "turkey",
                  "ca": "canada", "au": "australia", "nz": "new zealand", "in": "india", "jp": "japan",
                  "kr": "south korea", "cn": "china", "sg": "singapore", "ph": "philippines", "th": "thailand",
                  "my": "malaysia", "id": "indonesia", "vn": "vietnam", "ae": "united arab emirates",
                  "sa": "saudi arabia", "za": "south africa", "br": "brazil", "mx": "mexico", "ar": "argentina"}
TBS_DAYS = {"qdr:h": 1, "qdr:d": 1, "qdr:w": 7, "qdr:m": 31, "qdr:y": 366}
TBS_TAVILY = {"qdr:h": "day", "qdr:d": "day", "qdr:w": "week", "qdr:m": "month", "qdr:y": "year"}


def paid_cap(engine):
    return float(os.environ.get(f"PAID_CAP_USD_{engine.upper()}") or PAID_CAP_USD)


def usd_text(x):
    return f"${x:,.2f}" if x >= 0.01 or x == 0 else f"${x:g}"


def month_now():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def paid_month(engine):
    """-> (dollars counted this month, searches this month)"""
    row = db("SELECT COALESCE(SUM(usd), 0), COUNT(*) FROM paid_usage WHERE month=? AND engine=?",
             (month_now(), engine), one=True)
    return float(row[0]), int(row[1])


def paid_expected(engine, n):
    """List price of one search returning n results (what is reserved against the cap before the call)."""
    extra = max(0, n - 10) * 0.001
    return {"parallel": 0.001 + extra, "exa": 0.007 + extra + n * 0.001, "tavily": TAVILY_USD_PER_CREDIT}[engine]


def paid_state(engine):
    gate = GATES[engine]
    if engine not in PAID_KEYS:
        return "not configured"
    if gate.paused():
        return "paused until " + datetime.fromtimestamp(gate.paused_until, timezone.utc).strftime("%H:%M UTC")
    if paid_month(engine)[0] + paid_expected(engine, 10) > paid_cap(engine):
        return f"monthly cap reached ({usd_text(paid_cap(engine))})"
    return "ok"


def paid_by_agent(engine):
    """This month's spend on one engine per agent, largest first."""
    rows = db("SELECT COALESCE(agent, '(not recorded)'), COUNT(*), SUM(usd) FROM paid_usage WHERE month=? AND engine=? "
              "GROUP BY 1 ORDER BY 3 DESC", (month_now(), engine))
    return {a: {"searches": int(n), "usd": round(float(u or 0), 3)} for a, n, u in rows}


def paid_info():
    out = {}
    for e in PAID_ENGINES:
        usd, n = paid_month(e)
        cap, state = paid_cap(e), paid_state(e)
        pct = round(100 * usd / cap, 1) if cap > 0 else 100.0
        out[e] = {"month": month_now(), "searches": n, "usd": round(usd, 3), "cap_usd": cap, "state": state,
                  "used_pct": pct, "warn": pct >= PAID_WARN_PCT or state.startswith("monthly cap reached"),
                  "by_agent": paid_by_agent(e)}
    return out


def post_json(url, body, headers, timeout_s):
    """-> (http status or 0, parsed JSON or {}, error kind or None). Never includes the key in what it returns."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "firecrawl-local-frontdoor", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            return r.status, json.loads(r.read() or b"{}"), None
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read() or b"{}")
        except ValueError:
            j = {}
        return e.code, j if isinstance(j, dict) else {}, None
    except (TimeoutError, socket.timeout):
        return 0, {}, "timeout"
    except (urllib.error.URLError, OSError, ValueError):
        return 0, {}, "error"


def scrub(text):
    text = str(text or "")
    for k in PAID_KEYS.values():
        text = text.replace(k, "***")
    return text[:200]


def clip(t, n):
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", str(t or ""))  # markdown links and images -> their text
    t = re.sub(r"\\(?=[^\w\s])", "", t)  # markdown escapes such as 08\.12
    t = re.sub(r"(?m)^\s*(#{1,6}|[-*+])\s+|\*\*|__|-{3,}", " ", t)  # headings, bullets, bold, table rules
    t = re.sub(r"(\s*\|)+\s*", " | ", t)  # table cells
    t = re.sub(r"\s+", " ", visible(t)).strip(" |")
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "…"


def paid_request(engine, q, country, n, tbs, inc, exc):
    """-> (url, json body, headers) for one provider."""
    key = PAID_KEYS[engine]
    after = (datetime.now(timezone.utc) - timedelta(days=TBS_DAYS[tbs])).date().isoformat() if tbs else None
    if engine == "parallel":
        adv = {"max_results": n, **({"location": country.upper()} if country else {})}
        sp = {k: v for k, v in (("include_domains", inc), ("exclude_domains", exc), ("after_date", after)) if v}
        if sp:
            adv["source_policy"] = sp
        return ("https://api.parallel.ai/v1/search",
                {"objective": q, "search_queries": [q], "mode": "fast", "advanced_settings": adv}, {"x-api-key": key})
    if engine == "exa":
        b = {"query": q, "type": "auto", "numResults": n, "contents": {"highlights": True},
             **({"userLocation": country.upper()} if country else {})}
        if inc:
            b["includeDomains"] = inc
        if exc:
            b["excludeDomains"] = exc
        if after:
            b["startPublishedDate"] = after + "T00:00:00.000Z"
        return "https://api.exa.ai/search", b, {"x-api-key": key}
    b = {"query": q, "search_depth": "basic", "max_results": min(20, n), "topic": "general", "include_usage": True}
    if country in TAVILY_COUNTRY:
        b["country"] = TAVILY_COUNTRY[country]
    if inc:
        b["include_domains"] = inc
    if exc:
        b["exclude_domains"] = exc
    if tbs:
        b["time_range"] = TBS_TAVILY[tbs]
    return "https://api.tavily.com/search", b, {"Authorization": f"Bearer {key}"}


OWN_SITE = {"parallel": "parallel.ai", "exa": "exa.ai", "tavily": "tavily.com"}


def paid_parse(engine, j, n, q=""):
    """-> (list of (url, title, snippet, excerpt), dollars charged). Drops the provider's own pages (Tavily returned
    its company-profile pages in 27 of 50 benchmark queries) unless the query names that site."""
    out = []
    own = OWN_SITE[engine]
    for r in (j.get("results") or [])[:n]:
        u = str(r.get("url") or "")
        if not u.startswith(("http://", "https://")):
            continue
        h = domain_of(u)
        if (h == own or h.endswith("." + own)) and own not in q.lower():
            continue
        if engine == "parallel":
            texts = [x for x in (r.get("excerpts") or []) if isinstance(x, str)]
        elif engine == "exa":
            texts = [x for x in (r.get("highlights") or []) if isinstance(x, str)] or [r.get("text") or ""]
        else:
            texts = [r.get("content") or ""]
        full = "\n\n".join(t.strip() for t in texts if t and t.strip())
        out.append((u, clip(r.get("title"), 300), clip(full, 300), full[:2000]))
    if engine == "exa":
        usd = float((j.get("costDollars") or {}).get("total") or paid_expected("exa", len(out)))
    elif engine == "tavily":
        usd = float((j.get("usage") or {}).get("credits") or 1) * TAVILY_USD_PER_CREDIT
    else:
        usd = paid_expected("parallel", len(out))
    return out, usd


def run_paid(engine, q, country, depth, tbs, inc, exc, deadline, costs, agent="unknown"):
    """One call to a paid engine, inside its monthly cap. -> (results, status, 0); fills costs[engine]."""
    gate = GATES[engine]
    cap = paid_cap(engine)
    if engine not in PAID_KEYS:
        return [], "not configured", 0
    if gate.paused():
        return [], "paused until " + datetime.fromtimestamp(gate.paused_until, timezone.utc).strftime("%H:%M UTC"), 0
    n = 10 * depth if engine != "tavily" else min(20, 10 * depth)
    expected = paid_expected(engine, n)
    with _paid_lock:  # reserve the list price first, so concurrent searches cannot pass the cap together
        spent, _ = paid_month(engine)
        if spent + expected > cap:
            costs[engine] = {"usd": 0.0, "month_usd": round(spent, 3), "cap_usd": cap}
            return [], f"monthly cap reached ({usd_text(cap)})", 0
        qh = hashlib.sha256(q.encode()).hexdigest()[:16]
        with _db_lock:
            rowid = _db.execute("INSERT INTO paid_usage (ts, month, engine, usd, query_hash, agent) VALUES(?,?,?,?,?,?)",
                                (time.time(), month_now(), engine, expected, qh, agent)).lastrowid
    left = deadline - time.time() - 2
    if left < 5:
        db("DELETE FROM paid_usage WHERE rowid=?", (rowid,))
        return [], "timeout", 0
    url, body, hdrs = paid_request(engine, q, country, n, tbs, inc, exc)
    status, j, err = post_json(url, body, hdrs, min(25.0, left))
    results, usd, st = [], 0.0, "ok"
    if err:
        usd = expected if err == "timeout" else 0.0  # a timed-out call may still be billed
        gate.error()
        st = err
    elif status in (401, 403):
        gate.pause_until(time.time() + 3600)
        st = f"key rejected (HTTP {status}); paused 1 hour"
    elif status == 402:
        gate.pause_until(time.time() + 3600)
        st = "billing problem (HTTP 402); paused 1 hour"
    elif status == 429:
        gate.blocked()
        st = "rate limited (HTTP 429)"
    elif status >= 400:
        gate.error()
        st = f"error (HTTP {status})"
    else:
        results, usd = paid_parse(engine, j, n, q)
        gate.ok()
        if not results:
            st = "no_results"
    if st != "ok" and status:
        log(event="paid_engine", engine=engine, status=status, outcome=st,
            detail=scrub(j.get("error") or j.get("message") or j.get("detail")))
    db("UPDATE paid_usage SET usd=? WHERE rowid=?", (usd, rowid))
    costs[engine] = {"usd": round(usd, 4), "month_usd": round(paid_month(engine)[0], 3), "cap_usd": cap}
    return results, st, 0


LANG_COUNTRY = {"ja": "jp", "sv": "se", "da": "dk", "nb": "no", "nn": "no", "cs": "cz", "el": "gr", "ko": "kr",
                "zh": "cn", "uk": "ua", "he": "il", "ar": "sa", "vi": "vn", "hi": "in", "ms": "my", "et": "ee",
                "sl": "si", "sr": "rs", "ga": "ie", "fa": "ir", "ur": "pk", "bn": "bd"}


def search_region(lang_req, country_req):
    """-> (lang, country); country "" means international (English). A country given (or the region in a lang such as
    "en-GB") wins; a non-English lang alone means its usual country; otherwise FC_SEARCH_COUNTRY, if set and its
    language matches; otherwise international."""
    lang_in = str(lang_req or "").strip().lower().replace("_", "-")
    reg = ""
    if "-" in lang_in:
        lang_in, reg = lang_in.split("-", 1)
        reg = reg[:2] if re.fullmatch(r"[a-z]{2}", reg[:2]) else ""
    lang_in = lang_in if re.fullmatch(r"[a-z]{2,3}", lang_in) else ""
    ctry = str(country_req or "").strip().lower()[:2]
    ctry = (ctry if re.fullmatch(r"[a-z]{2}", ctry) else "") or reg
    if not ctry and FC_SEARCH_COUNTRY and lang_in in ("", COUNTRY_LANG.get(FC_SEARCH_COUNTRY, "en").split("-")[0]):
        ctry = FC_SEARCH_COUNTRY
    ctry = "gb" if ctry == "uk" else ctry
    if ctry:
        return lang_in or COUNTRY_LANG.get(ctry, "en").split("-")[0].lower(), ctry
    if lang_in and lang_in != "en":
        return lang_in, LANG_COUNTRY.get(lang_in, lang_in)[:2]
    return "en", ""


def do_search(body, headers, warnings, agent="unknown"):
    t0 = time.time()
    provider = str(body.pop("provider", "local") or "local").lower()
    engines = body.pop("engines", None)
    depth = max(1, min(3, int(body.pop("depth", 1) or 1)))
    meta = {"warnings": warnings, "cached": False}
    srcs = [x if isinstance(x, str) else (x or {}).get("type") for x in (body.get("sources") or ["web"])]
    want_images = "images" in srcs
    want_web = "web" in srcs or not want_images
    if "news" in srcs:
        warnings.append("news search is not supported locally; " + ("web results returned" if want_web else "ignored"))
    named = [str(e).lower().strip() for e in ([engines] if isinstance(engines, str) else (engines or []))
             if isinstance(e, str)]
    img_engines = []
    if want_images:
        on = [e for e in IMAGE_ENGINES if e in FREE_ENGINES]
        img_engines = (on if "all" in named else [e for e in on if e in named] if named
                       else (["bing"] if "bing" in on else on[:1]))
        if any(e in PAID_ENGINES for e in named):
            warnings.append("paid engines don't search images" + ("; used for web results only" if want_web else "; ignored"))
        if not img_engines:
            warnings.append("no image engine is available: image search uses bing or google, and neither is on or named")
    if provider in PAID_ENGINES:
        engines = [provider]
    if isinstance(engines, str):
        engines = [engines]
    if not engines:
        engines = list(FREE_ENGINES)
    engines = [str(e).lower().strip() for e in engines if isinstance(e, str)]
    if "all" in engines:
        engines = list(FREE_ENGINES) + [e for e in PAID_ENGINES if e in PAID_KEYS]
    for e in engines:
        if e not in ALL_ENGINES:
            warnings.append(f"unknown engine '{e}' ignored")
        elif e in SEARCH_ENGINES and e not in FREE_ENGINES:
            warnings.append(f"engine '{e}' is turned off on this server")
    engines = [e for e in ALL_ENGINES if e in engines and (e in FREE_ENGINES or e in PAID_ENGINES)] if want_web else []
    meta.update(provider="local", engines_requested=engines + [f"{e}-images" for e in img_engines], depth=depth)
    if not engines and not img_engines:
        return 400, {"success": False, "failureReason": "other", "error": "no usable engines", "frontdoor": meta}, meta, 0
    q = str(body.get("query") or "").strip()
    if not q:
        return 400, {"success": False, "failureReason": "other", "error": "query is required", "frontdoor": meta}, meta, 0
    limit = max(1, min(100, int(body.get("limit") or 10)))
    lang, country = search_region(body.get("lang"), body.get("country"))
    meta["language"] = f"{lang}-{country.upper()}" if country else "en (international)"
    eng_country = country or "us"  # international: the engines' US market; paid engines get no country at all
    if body.get("location"):
        warnings.append("location is not supported; use lang and country")
    tbs = str(body.get("tbs") or "").lower() or None
    if tbs and not re.match(r"^qdr:[hdwmy]$", tbs):
        warnings.append(f"tbs '{tbs}' is not supported; ignored")
        tbs = None
    if img_engines and (depth > 1 or tbs):
        warnings.append("depth and tbs apply to web results only; image search reads one results page per engine")
    inc = [d.lower().lstrip(".") for d in (body.get("includeDomains") or []) if isinstance(d, str)]
    exc = [d.lower().lstrip(".") for d in (body.get("excludeDomains") or []) if isinstance(d, str)]
    sq = q + (f" site:{inc[0]}" if len(inc) == 1 else "")
    so = body.get("scrapeOptions") if isinstance(body.get("scrapeOptions"), dict) else None
    want_scrape = bool(so and so.get("formats"))
    key = "search2:" + hashlib.sha256(json.dumps([engines, depth, sq, lang, country, tbs, limit, inc, exc,
                                                  so if want_scrape else None]
                                                 + (["images-v2", img_engines, want_web] if want_images else []),  # v2: Bing US image market
                                                 sort_keys=True, default=str).encode()).hexdigest()
    if body.get("maxAge") != 0:
        hit = cache_get(key, SEARCH_TTL)
        if hit:
            meta["cached"] = True
            if any(e in PAID_ENGINES for e in engines):
                meta["paid"] = {e: {"usd": 0.0, "month_usd": round(paid_month(e)[0], 3), "cap_usd": paid_cap(e)}
                                for e in engines if e in PAID_ENGINES}
            hit["frontdoor"] = {**hit.get("frontdoor", {}), **meta}
            return 200, hit, meta, 0
    deadline = t0 + max(20.0, min(180.0, int(body.get("timeout") or 60000) / 1000))
    from concurrent.futures import ThreadPoolExecutor
    costs = {}
    with ThreadPoolExecutor(len(engines) + len(img_engines)) as ex:
        futs = {e: (ex.submit(run_paid, e, q, country, depth, tbs, inc, exc, deadline, costs, agent) if e in PAID_ENGINES
                    else ex.submit(run_engine, e, sq, lang, eng_country, depth, tbs, deadline)) for e in engines}
        ifuts = {e: ex.submit(run_engine, e, sq, lang, eng_country, 1, None, deadline, "images") for e in img_engines}
        per = {e: f.result() for e, f in futs.items()}
        iper = {e: f.result() for e, f in ifuts.items()}
    meta["engines"] = {e: st for e, (_r, st, _d) in per.items()}
    if iper:
        meta["images"] = {"engines": {e: st for e, (_r, st, _d) in iper.items()},
                          "counts": {e: len(r) for e, (r, _s, _d) in iper.items()}}
    if costs:
        meta["paid"] = costs
    if "google" in per or "google" in iper:
        meta["google"] = {"session": GOOGLE_SESSION["state"], "unresolved": per["google"][2] if "google" in per else 0}
        if GOOGLE_SESSION["state"] == "lapsed":
            warnings.append("Google session has lapsed: Google results are slower and some may be missing")
        elif GOOGLE_SESSION["state"] == "none":
            warnings.append("Google is used anonymously (no signed-in session): results are slower and some may be "
                            "missing")

    def host_ok(u):
        h = domain_of(u)
        if inc and not any(h == d or h.endswith("." + d) for d in inc):
            return False
        return not any(h == d or h.endswith("." + d) for d in exc)

    merged = {}
    for e, (items, _st, _d) in per.items():
        for rank, item in enumerate(items, 1):
            u, title, snip = item[:3]
            excerpt = item[3] if len(item) > 3 else ""
            if not host_ok(u):
                continue
            k = norm_url(u)
            m = merged.setdefault(k, {"url": u, "title": title, "description": snip, "score": 0.0, "engines": [], "best": 99,
                                      "exrank": 99})
            m["score"] += ENGINE_WEIGHT[e] / (60 + rank)
            m["engines"].append({"engine": e, "rank": rank})
            if rank < m["best"]:
                m.update(title=title or m["title"], description=snip or m["description"], best=rank)
            if excerpt and rank < m["exrank"]:  # the best-ranked paid engine's page text
                m.update(excerpt=excerpt, exrank=rank)
    results = sorted(merged.values(), key=lambda m: -m["score"])[:limit]
    for i, m in enumerate(results, 1):
        m["position"] = i
        m.pop("score"); m.pop("best"); m.pop("exrank")
    meta["counts"] = {e: len(r) for e, (r, _s, _d) in per.items()}
    imerged = {}
    for e, (items, _st, _d) in iper.items():
        for rank, (img, src, title, w, h, thumb) in enumerate(items, 1):
            if not host_ok(src) or domain_of(img) in CRAWLER_ONLY_IMAGE_HOSTS:
                continue
            img = urllib.parse.quote(img, safe=":/?#[]@!$&'()*+,;=%~")  # e.g. a raw space in a file name
            k = norm_url(img).split("?")[0]  # the same file, whatever resize parameters an engine adds
            m = imerged.setdefault(k, {"title": title, "imageUrl": img, "imageWidth": w, "imageHeight": h, "url": src,
                                       "score": 0.0, "engines": [], "best": 99})
            m["score"] += ENGINE_WEIGHT[e] / (60 + rank)
            m["engines"].append({"engine": e, "rank": rank})
            if rank < m["best"]:
                m.update(title=title or m["title"], url=src, best=rank, imageWidth=w or m["imageWidth"],
                         imageHeight=h or m["imageHeight"])
            if thumb and not m.get("thumbnailUrl"):
                m["thumbnailUrl"] = thumb
    images = sorted(imerged.values(), key=lambda m: -m["score"])[:limit]
    for i, m in enumerate(images, 1):
        m["position"] = i
        m.pop("score"); m.pop("best")
    if not results and not images:
        return 503, {"success": False, "failureReason": "search_providers_empty", "frontdoor": meta,
                     "error": "no engine returned results; per-engine status is in frontdoor.engines"
                              + (" and frontdoor.images.engines" if iper else "")}, meta, 0
    if want_web and engines and not results:
        warnings.append("no web results; per-engine status is in frontdoor.engines")
    if want_images and not images:
        warnings.append("no image results" + ("; per-engine status is in frontdoor.images.engines" if iper else ""))
    scraped_ok = 0
    if want_scrape:
        sdead = time.time() + max(10.0, int(body.get("timeout") or 60000) / 1000)

        def scrape_one(r):
            left = sdead - time.time()
            if left < 5:
                r["failureReason"] = "timeout"
                return False
            b = {**so, "url": r["url"], "timeout": int(min(30, left - 2) * 1000)}
            _h, sj, _m = do_scrape(b, headers, [])
            d = (sj or {}).get("data") or {}
            for k2 in ("markdown", "html", "rawHtml", "links", "screenshot", "metadata"):
                if k2 in d:
                    r[k2] = d[k2]
            if sj.get("failureReason"):
                r["failureReason"] = sj["failureReason"]
                return False
            return True

        with ThreadPoolExecutor(5) as ex:
            scraped_ok = sum(1 for ok in ex.map(scrape_one, results) if ok)
        meta["scraped"] = scraped_ok
    data = {}
    if want_web:
        data["web"] = results
    if want_images:
        data["images"] = images
    out = {"success": True, "data": data, "frontdoor": meta}
    if (all(st == "ok" for st in meta["engines"].values())
            and all(st == "ok" for st in (meta.get("images") or {}).get("engines", {}).values())
            and not (meta.get("google") or {}).get("unresolved")):
        cache_put(key, q, out)
    return 200, out, meta, scraped_ok


# ------------------------------------------------------------------ stats
_inflight = [0]
_inflight_lock = threading.Lock()


class InFlight:
    """Counts requests being worked on right now (for /stats now.in_flight)."""
    def __enter__(self):
        with _inflight_lock:
            _inflight[0] += 1

    def __exit__(self, *a):
        with _inflight_lock:
            _inflight[0] -= 1


def pct(vals, q):
    """Nearest-rank percentile of a sorted list; 0 for an empty one."""
    if not vals:
        return 0.0
    return round(vals[max(0, min(len(vals) - 1, int(-(-q * len(vals) // 100)) - 1))], 2)


def update_info():
    """The weekly updater's last result (bin/fcl-update writes config/update-status.json), or None."""
    try:
        with open(os.path.join(os.path.dirname(llm.MODELS_FILE), "update-status.json"), encoding="utf-8") as f:
            u = json.load(f)
    except (OSError, ValueError):
        return None
    return {k: u.get(k) for k in ("result", "started", "finished", "seconds", "changes", "notes", "verify_failed",
                                  "rollback_smoke", "next_run")}


def now_block():
    """Totals across every agent and endpoint: today (UTC, like by_day_agent) and the last hour."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out = {}
    for name, rows in (("today", db("SELECT outcome, cached, secs FROM requests WHERE day=?", (today,))),
                       ("last_hour", db("SELECT outcome, cached, secs FROM requests WHERE ts>=?",
                                        (time.time() - 3600,)))):
        secs = sorted(float(r[2] or 0) for r in rows)
        b = {"requests": len(rows), "ok": sum(1 for r in rows if r[0] == "ok")}
        if name == "today":
            b["cache_hits"] = sum(int(r[1] or 0) for r in rows)
        b["median_secs"] = round(statistics.median(secs), 2) if secs else 0.0
        b["p95_secs"] = pct(secs, 95)
        out[name] = b
    with _inflight_lock:
        busy = _inflight[0]
    out["in_flight"] = busy + sum(1 for j in list(EXTRACT_JOBS.values()) if j.get("result") is None)
    return out


def record(agent, endpoint, dom, outcome, reason, secs, cached=False, attempts=0, credits=0.0):
    now = time.time()
    db("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
       (now, datetime.now(timezone.utc).strftime("%Y-%m-%d"), agent, endpoint, dom, outcome, reason or "",
        round(secs, 2), int(cached), attempts, credits))


def stats(days=30):
    since = (datetime.now(timezone.utc).timestamp() - days * 86400)
    rows = db("SELECT day, agent, endpoint, outcome, reason, secs, cached, credits FROM requests WHERE ts>=? ORDER BY ts", (since,))
    agg = {}
    for day, agent, ep, outcome, reason, secs, cached, credits in rows:
        a = agg.setdefault((day, agent), {"day": day, "agent": agent, "requests": 0, "ok": 0, "cache_hits": 0,
                                          "credits_saved": 0.0, "reasons": defaultdict(int), "secs": [], "endpoints": defaultdict(int)})
        a["requests"] += 1; a["ok"] += outcome == "ok"; a["cache_hits"] += cached; a["credits_saved"] += credits
        a["endpoints"][ep] += 1
        if reason:
            a["reasons"][reason] += 1
        a["secs"].append(secs)
    out = []
    for a in agg.values():
        s = a.pop("secs")
        a["ok_pct"] = round(100 * a["ok"] / a["requests"], 1) if a["requests"] else 0
        a["median_secs"] = round(statistics.median(s), 1) if s else 0
        a["reasons"] = dict(a["reasons"]); a["endpoints"] = dict(a["endpoints"])
        a["credits_saved"] = round(a["credits_saved"], 1)
        out.append(a)
    out.sort(key=lambda a: (a["day"], a["agent"]), reverse=True)
    tot = {"requests": sum(a["requests"] for a in out), "ok": sum(a["ok"] for a in out),
           "cache_hits": sum(a["cache_hits"] for a in out), "credits_saved": round(sum(a["credits_saved"] for a in out), 1)}
    return {"days": days, "totals": tot, "now": now_block(), "by_day_agent": out, "google_session": google_session_info(), "paid": paid_info(),
            "llm": {"models": BRIDGE.info(), "auto": BRIDGE.auto, "usage": llm_usage(days)},
            "updates": update_info()}


def llm_usage(days=30):
    since = datetime.now(timezone.utc).timestamp() - days * 86400
    out = {}
    for model, ok, secs, fell in db("SELECT model, ok, secs, fell_back FROM llm_calls WHERE ts>=?", (since,)):
        u = out.setdefault(model or "(none answered)", {"calls": 0, "ok": 0, "secs": [], "fallbacks": 0})
        u["calls"] += 1; u["ok"] += ok; u["fallbacks"] += fell
        if ok:
            u["secs"].append(secs)
    for u in out.values():
        s = u.pop("secs")
        u["median_secs"] = round(statistics.median(s), 2) if s else None
    return out


def google_session_info():
    g = GOOGLE_SESSION
    ts = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else None  # noqa: E731
    return {"state": g["state"], "checked": ts(g["checked"]), "last_signed_in": ts(g["last_signed_in"]),
            "fallback_resolved": g["resolved"] or None,
            "action": "to sign in, run on the server: sudo /opt/firecrawl/bin/fcl google-signin"
            if g["state"] in ("lapsed", "none") else None}


def status_html():
    s = stats()
    t = s["totals"]
    gs = s["google_session"]
    gtxt = (f" (checked {gs['checked']}" + (f", last signed in {gs['last_signed_in']}" if gs["last_signed_in"] else "") + ")"
            if gs["checked"] else " (no Google search since the front door started)")
    if gs["action"]:
        gtxt += (". Anonymous mode: Google results are slower and some may be missing" if gs["state"] == "none"
                 else ". Google results are slow and incomplete until someone signs in again") + f"; {gs['action']}"
    gline = (f"<p>Google search session: <b>{html.escape(gs['state'])}</b>{html.escape(gtxt)}</p>"
             if "google" in FREE_ENGINES else "<p>Google search: <b>off</b> (not in FC_SEARCH_ENGINES)</p>")
    rows = "".join(
        f"<tr><td>{html.escape(a['day'])}</td><td>{html.escape(a['agent'])}</td><td>{a['requests']}</td><td>{a['ok_pct']}%</td>"
        f"<td>{a['cache_hits']}</td><td>{a['median_secs']}</td><td>{a['credits_saved']}</td>"
        f"<td>{html.escape(', '.join(f'{k} {v}' for k, v in sorted(a['reasons'].items(), key=lambda x: -x[1])))}</td></tr>"
        for a in s["by_day_agent"])
    u = s.get("updates")
    upd_html = ("<p>Updates: none run yet (sudo fcl update --check to preview).</p>" if not u else
                f"<p>Updates: last run {html.escape(str(u.get('finished') or u.get('started')))}, "
                f"<b>{html.escape(str(u.get('result')))}</b>"
                + (": " + html.escape(", ".join(f"{c['what']} {c['old']} → {c['new']}" for c in u.get("changes") or []))
                   if u.get("changes") else "")
                + (f". Next: {html.escape(str(u.get('next_run')))}" if u.get("next_run") else "") + ".</p>")
    llm_s = s["llm"]
    mrows = "".join(
        f"<tr><td>{html.escape(x['name'])}{' (auto)' if x['auto'] else ''}</td><td>{html.escape(x['kind'])}</td>"
        f"<td>{'up' if x['up'] else 'DOWN'}</td><td>{html.escape(str(x['served'] or ''))}</td>"
        f"<td>{x['context'] or ''}</td><td>{html.escape(str(x['checked'] or ''))}</td>"
        f"<td>{html.escape('' if x['up'] else str(x['error'] or ''))}</td></tr>" for x in llm_s["models"])
    urows = "".join(f"<tr><td>{html.escape(k)}</td><td>{u['calls']}</td><td>{u['ok']}</td><td>{u['median_secs']}</td>"
                    f"<td>{u['fallbacks']}</td></tr>" for k, u in sorted(llm_s["usage"].items()))
    models_html = (f"<h2>Language models</h2><table><tr><th>Model</th><th>Kind</th><th>State</th><th>Serving</th>"
                   f"<th>Context</th><th>Checked</th><th>Error</th></tr>{mrows}</table>"
                   f"<p>Calls in the last {s['days']} days:</p><table><tr><th>Model</th><th>Calls</th><th>OK</th>"
                   f"<th>Median s</th><th>Fallbacks</th></tr>{urows}</table>") if llm_s["models"] else \
        "<p>Language models: none configured (config/models.json).</p>"
    paid = "".join(f"<li>{html.escape(e)}: {p['searches']} searches, ${p['usd']:.2f} of ${p['cap_usd']:.2f} "
                   f"this month ({html.escape(p['month'])}), {html.escape(p['state'])}"
                   + (f" <b>(warning: {p['used_pct']:g}% of cap)</b>" if p["warn"] else "") + "</li>"
                   for e, p in s["paid"].items())
    arows = "".join(f"<tr><td>{html.escape(a)}</td><td>{html.escape(e)}</td><td>{v['searches']}</td><td>${v['usd']:.3f}</td></tr>"
                    for e, p in s["paid"].items() for a, v in p["by_agent"].items())
    paid_agents = (f"<p>Paid search spend by agent this month:</p><table><tr><th>Agent</th><th>Engine</th>"
                   f"<th>Searches</th><th>Dollars</th></tr>{arows}</table>") if arows else ""
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Firecrawl self-host status</title>
<style>body{{font:14px system-ui,sans-serif;margin:24px;color:#222}}table{{border-collapse:collapse}}
td,th{{border:1px solid #ccc;padding:4px 8px;text-align:left}}th{{background:#f3f3f3}}</style></head><body>
<h1>Firecrawl self-host status</h1>
{gline}
{upd_html}
<p>Paid search engines (list prices; free allowances not subtracted):</p><ul>{paid}</ul>
{paid_agents}
{models_html}
<p>Last {s['days']} days: {t['requests']} requests, {t['ok']} ok, {t['cache_hits']} cache hits,
about {t['credits_saved']} cloud credits saved.</p>
<h2>Requests</h2><table><tr><th>Day (UTC)</th><th>Agent</th><th>Requests</th><th>OK</th><th>Cache hits</th><th>Median s</th>
<th>Credits saved</th><th>Failure reasons</th></tr>{rows}</table></body></html>"""


# ------------------------------------------------------------------ MCP proxy helpers
_mcp_clients = {}  # X-Agent -> MCP clientInfo.name (stateless MCP loses it after the handshake)
# The MCP server rejects scrape arguments it does not know, so identity/userAgent/model/think are taken off the call here and put
# back when that agent's scrape of the same URL reaches /v2/scrape (with the agent's own fc-mcp token).
_mcp_pending = {}  # (label, url) -> (expires, {"identity": ..., "userAgent": ...})
MCP_SCRAPE_EXTRA = ("identity", "userAgent", "model", "think")


def mcp_take_identity(label, url):
    now = time.time()
    for k in [k for k, v in _mcp_pending.items() if v[0] < now]:
        _mcp_pending.pop(k, None)
    hit = _mcp_pending.pop((label, url), None)
    if hit is None:
        mine = [k for k in _mcp_pending if k[0] == label]
        hit = _mcp_pending.pop(mine[0]) if len(mine) == 1 else None  # the MCP server may normalise the URL
    return hit[1] if hit else None


def mcp_token_for(label):
    row = db("SELECT token FROM mcp_tokens WHERE label=?", (label,), one=True)
    if row:
        return row[0]
    tok = "fc-mcp-" + secrets.token_hex(16)
    db("INSERT OR IGNORE INTO mcp_tokens(token, label) VALUES(?,?)", (tok, label))
    return db("SELECT token FROM mcp_tokens WHERE label=?", (label,), one=True)[0]


def mcp_label_for(token):
    row = db("SELECT label FROM mcp_tokens WHERE token=?", (token,), one=True)
    return row[0] if row else None


def slug(x, n=40):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(x or "unknown"))[:n].strip("-").lower() or "unknown"


def rpc_messages(raw):
    try:
        m = json.loads(raw or b"null")
    except ValueError:
        return []
    return m if isinstance(m, list) else [m] if isinstance(m, dict) else []


AI_INSTRUCTIONS = """- For one specific fact from a page (phone, price, hours, yes/no), use firecrawl_ask instead of reading the
  whole page: a short answer with quotes the server checked against the page; check data.verified.
- AI features use this server's own language models, free: firecrawl_scrape with the summary format;
  firecrawl_extract (JSON from 1-10 pages, given a prompt and/or a JSON schema); @CLASSIFY@firecrawl_models (which models
  are up now). Choose a model with model: @GUIDE@. model "auto" (the default) uses the first available model and falls
  back to the next if one is down; frontdoor.llm.model says which answered. think: true lets the model reason first:
  slower, for hard questions only.
"""
NO_AI_INSTRUCTIONS = """- AI formats (json, summary, question, highlights) and extract are not available: no language model is configured.
"""


def ai_instructions():
    if not BRIDGE.chat_enabled():
        return NO_AI_INSTRUCTIONS
    cls = ("firecrawl_classify (choice, yes_no and score questions about a page or text, answered with "
           "probabilities); ") if BRIDGE.classify_enabled() else ""
    return AI_INSTRUCTIONS.replace("@CLASSIFY@", cls).replace("@GUIDE@", BRIDGE.guide() or "auto")


def local_instructions():
    free = list(FREE_ENGINES)
    paid = [e for e in PAID_ENGINES if e in PAID_KEYS]
    paid_txt = (PAID_INSTRUCTIONS.replace("@PAIDLIST@", ", ".join(f'"{e}"' for e in paid))
                .replace("@PAIDFIRST@", paid[0]) if paid else "")
    return (LOCAL_INSTRUCTIONS.replace("@FREE@", " and ".join(e.capitalize() for e in free) or "no free engines")
            .replace("@FIRST@", free[0] if free else "bing")
            .replace("@IPC@", IP_COUNTRY).replace("@PAID@", paid_txt).replace("@AI@", ai_instructions()))


THINK_PROP = {"type": "boolean", "description": "Let the model reason before answering: slower; for hard questions."}


def model_prop(kind):
    names = [x["name"] for x in BRIDGE.info() if x["kind"] == kind]
    desc = ("Which of this server's models to use; default auto. " + BRIDGE.guide()) if kind == "chat" else \
        "Which classification model to use; default auto."
    return {"type": "string", "enum": ["auto"] + names, "description": desc}


def ai_tools():
    """MCP tools the front door answers itself (the official MCP server has no local extract or classify)."""
    if not BRIDGE.enabled:
        return []
    tools = [{"name": "firecrawl_models", "description": "Lists this server's language models, which are up right "
              "now, what each is good for and which is the default.", "inputSchema": {"type": "object",
              "properties": {}}}]
    if BRIDGE.chat_enabled():
        tools.append({"name": "firecrawl_ask", "description": (
            "For one fact or a yes/no about a page (a phone number, a price, opening hours, do they offer X): a short "
            "answer with the page's own words as evidence, instead of the whole page. Free, about a second after the "
            "page loads; 1-10 pages. data.found says whether the pages answer it; data.verified is true only when "
            "the server found the quoted words on the page, so trust an answer that is not verified less. Pages are "
            "scraped through the normal path (cache, retries; frontdoor.sources shows each page). Models: "
            + BRIDGE.guide()),
            "inputSchema": {"type": "object", "required": ["question"], "properties": {
                "url": {"type": "string", "description": "The page to read."},
                "urls": {"type": "array", "items": {"type": "string"}, "maxItems": 10,
                         "description": "Several pages to read together (instead of url)."},
                "question": {"type": "string", "description": "What you want to know."},
                "model": model_prop("chat"), "think": THINK_PROP}}})
        tools.append({"name": "firecrawl_extract", "description": (
            "Extracts structured data (JSON) from 1-10 web pages with this server's own language model, free. Give a "
            "prompt (what to extract) and/or a JSON schema (the shape). The pages are scraped through the normal path "
            "(cache, retries); frontdoor.sources shows each page's outcome and frontdoor.llm which model answered. For "
            "one page's summary use firecrawl_scrape with formats ['summary']. Models: " + BRIDGE.guide()),
            "inputSchema": {"type": "object", "required": ["urls"], "properties": {
                "urls": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10,
                         "description": "Pages to read (no wildcards)."},
                "prompt": {"type": "string", "description": "What to extract."},
                "schema": {"type": "object", "description": "JSON Schema for the result."},
                "systemPrompt": {"type": "string", "description": "Extra instructions for the model."},
                "model": model_prop("chat"), "think": THINK_PROP}}})
    if BRIDGE.classify_enabled():
        tools.append({"name": "firecrawl_classify", "description": (
            "Answers classification questions about a web page or a text with this server's classification model, "
            "free and fast (under a second), with probabilities. Ask several questions in one call. Types: choice "
            "(pick one option; options as a list, or an object of option: description), yes_no (returns the "
            "probability of yes) and score (options are levels, lowest first). Give url or text."),
            "inputSchema": {"type": "object", "required": ["questions"], "properties": {
                "url": {"type": "string", "description": "A page to read."},
                "text": {"type": "string", "description": "Text to classify, instead of a page."},
                "questions": {"type": "object", "description": "{id: {type: 'choice'|'yes_no'|'score', instructions, "
                              "options}}, e.g. {\"topic\": {\"type\": \"choice\", \"options\": [\"news\", "
                              "\"shop\", \"blog\"]}, \"local\": {\"type\": \"yes_no\", \"instructions\": "
                              "\"Is this a local business?\"}}"},
                "model": model_prop("systemone")}}})
    return tools


def rewrite_rpc(obj, kind):
    res = obj.get("result") if isinstance(obj, dict) else None
    if not isinstance(res, dict):
        return obj
    if kind == "initialize":
        res["instructions"] = (res.get("instructions") or "") + local_instructions()
    elif kind == "tools/list" and isinstance(res.get("tools"), list):
        res["tools"] = [t for t in res["tools"] if t.get("name") in LOCAL_TOOLS] + ai_tools()
        for t in res["tools"]:
            if t.get("name") == "firecrawl_scrape":
                props = (t.setdefault("inputSchema", {}).setdefault("properties", {}))
                props["identity"] = {"type": "string", "enum": list(IDENTITIES),
                                     "description": "Browser identity: windows-firefox (default look), mac-firefox, "
                                                    "linux-firefox, mobile (phone Firefox), iphone, pixel, or the "
                                                    "crawlers googlebot, googlebot-mobile, bingbot."}
                props["userAgent"] = {"type": "string", "description": "A free-form User-Agent (prefer identity)."}
                if BRIDGE.chat_enabled():
                    props["model"] = model_prop("chat")
                    props["think"] = THINK_PROP
                t["description"] = ("Self-hosted extras: identity (windows-firefox, mac-firefox, linux-firefox, mobile, "
                                    "iphone, pixel, googlebot, googlebot-mobile, bingbot), userAgent (free-form), mobile "
                                    "and location {country, languages} (sets the browser's language, region and time "
                                    f"zone). The server's IP is in {IP_COUNTRY}, so sites that pick content by IP still "
                                    f"show the version for {IP_COUNTRY}; crawler identities are often refused because "
                                    "the IP is not Google's or Microsoft's."
                                    + (" AI: formats ['summary'] summarises the page with this server's own model "
                                       "(choose with model; think for hard pages); for JSON use firecrawl_extract."
                                       if BRIDGE.chat_enabled() else "") + "\n\n" + (t.get("description") or ""))
            if t.get("name") == "firecrawl_search":
                props = (t.setdefault("inputSchema", {}).setdefault("properties", {}))
                props["depth"] = {"type": "integer", "minimum": 1, "maximum": 3,
                                  "description": "Result pages per engine (1-3). Use 2-3 when collecting data."}
                free, paid = list(FREE_ENGINES), [e for e in PAID_ENGINES if e in PAID_KEYS]
                props["engines"] = {"type": "array",
                                    "items": {"type": "string", "enum": free + paid + ["all"]},
                                    "description": f"Engines to use; default {' and '.join(free) or 'none'} (free). "
                                                   + (f"{', '.join(paid)} are paid: use only when the user asks or free "
                                                      "results are poor. " if paid else "")
                                                   + "'all' = every engine, for data-collection campaigns."}
                t["description"] = (f"Searches {' and '.join(e.capitalize() for e in free) or 'the configured engines'} "
                                    "through a real browser on this self-hosted server, free, merged results (each lists "
                                    "which engines found it). International (English) by default: pass country (e.g. 'gb') and lang when results "
                                    "should be local (businesses, prices, laws). Extra "
                                    "arguments accepted here: depth (1-3 result pages per engine; use 2-3 when collecting "
                                    f"data) and engines ({free} by default"
                                    + (f"; paid: {', '.join(repr(e) for e in paid)}; paid results carry an 'excerpt' of "
                                       "page text" if paid else "")
                                    + "; 'all' for campaigns). Image search: sources: ['images'] returns data.images "
                                    "(imageUrl full size, imageWidth, imageHeight, url of the page showing it, title); "
                                    "Bing by default, engines: ['google'] or ['bing', 'google'] for Google; up to 35 "
                                    "(Bing) or 100 (Google) images, set limit. News search and location are not supported."
                                    + (" Google can be slower (up to about 30 s) while its session is being renewed."
                                       if "google" in free else "") + "\n\n" + (t.get("description") or ""))
    return obj


def rewrite_body(raw, ctype, kind):
    if "text/event-stream" in (ctype or ""):
        out = []
        for line in raw.decode("utf-8", "replace").split("\n"):
            if line.startswith("data:"):
                try:
                    line = "data: " + json.dumps(rewrite_rpc(json.loads(line[5:].strip()), kind))
                except ValueError:
                    pass
            out.append(line)
        return "\n".join(out).encode()
    try:
        m = json.loads(raw)
    except ValueError:
        return raw
    m = [rewrite_rpc(x, kind) for x in m] if isinstance(m, list) else rewrite_rpc(m, kind)
    return json.dumps(m).encode()


# ------------------------------------------------------------------ HTTP server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "frontdoor"

    def log_message(self, *a):
        pass

    def agent(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer fc-mcp-"):
            return mcp_label_for(auth[7:].strip()) or "unknown/mcp"
        return f"{self.headers.get('X-Client') or 'unknown'}/{(self.headers.get('X-Agent') or 'unknown')[:60]}"

    def bad_mcp_token(self):
        auth = self.headers.get("Authorization") or ""
        return auth.startswith("Bearer fc-mcp-") and mcp_label_for(auth[7:].strip()) is None

    def mcp_search(self, m, xagent, client):
        """Answer firecrawl_search ourselves, so depth and engines work and results carry engine provenance."""
        with InFlight():
            return self._mcp_search(m, xagent, client)

    def _mcp_search(self, m, xagent, client):
        t0 = time.time()
        args = dict((m.get("params") or {}).get("arguments") or {})
        via = _mcp_clients.get(xagent)
        label = f"{client}/{xagent}" + (f"-via-{via}" if via else "")
        warnings = []
        body = sanitize("/v2/search", args, warnings)
        http_, j, meta, scraped = do_search(body, {}, warnings, label)
        ok = bool(j.get("success"))
        record(label, "/v2/search (mcp)", ",".join(meta.get("engines_requested") or []), "ok" if ok else "failed",
               None if ok else j.get("failureReason"), time.time() - t0, meta.get("cached"), 1,
               (2.0 + scraped) if ok and not meta.get("cached") else 0.0)
        d = j.get("data") or {}
        payload = {**({"web": d.get("web") or []} if "web" in d or "images" not in d else {}),
                   **({"images": d["images"]} if "images" in d else {}), "frontdoor": j.get("frontdoor")}
        if not ok:
            payload = {"error": j.get("error"), "failureReason": j.get("failureReason"), "frontdoor": j.get("frontdoor")}
        res = {"content": [{"type": "text", "text": json.dumps(payload, indent=1)}], "isError": not ok}
        return self.send_json(200, {"jsonrpc": "2.0", "id": m.get("id"), "result": res})

    def mcp_ai(self, m, name, xagent, client):
        """Answer the AI tools ourselves: firecrawl_extract, firecrawl_classify, firecrawl_models."""
        with InFlight():
            return self._mcp_ai(m, name, xagent, client)

    def _mcp_ai(self, m, name, xagent, client):
        t0 = time.time()
        args = dict((m.get("params") or {}).get("arguments") or {})
        via = _mcp_clients.get(xagent)
        label = f"{client}/{xagent}" + (f"-via-{via}" if via else "")
        warnings = []
        if name == "firecrawl_models":
            payload = models_reply()
        elif name == "firecrawl_ask":
            if not BRIDGE.chat_enabled():
                payload = {"success": False, "error": "no language model is configured on this server"}
            else:
                _st, payload = run_ask(args, label, warnings)
        elif name == "firecrawl_extract":
            if not BRIDGE.chat_enabled():
                payload = {"success": False, "error": "no language model is configured on this server"}
            else:
                _st, payload = run_extract(args, label, warnings)
        else:
            if not BRIDGE.classify_enabled():
                payload = {"success": False, "error": "no classification model is configured on this server"}
            else:
                _st, payload = run_classify(args, label, warnings)
        ok = bool(payload.get("success"))
        if name != "firecrawl_models":
            record(label, f"/v2/{name.split('_', 1)[1]} (mcp)", "", "ok" if ok else "failed",
                   None if ok else payload.get("failureReason"), time.time() - t0)
        res = {"content": [{"type": "text", "text": json.dumps(payload, indent=1, ensure_ascii=False)}],
               "isError": not ok}
        return self.send_json(200, {"jsonrpc": "2.0", "id": m.get("id"), "result": res})

    def handle_mcp(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        msgs = rpc_messages(raw) if method == "POST" else []
        pending = []
        xagent = slug(self.headers.get("X-Agent"))
        client = slug(self.headers.get("X-Client"))
        kind = None
        for m in msgs:
            meth = m.get("method")
            if meth == "initialize":
                _mcp_clients[xagent] = slug(re.sub(r"\s*\(via mcp-remote[^)]*\)", "", str(((m.get("params") or {}).get("clientInfo") or {}).get("name") or "")))
                kind = "initialize"
            elif meth == "tools/list":
                kind = "tools/list"
            elif meth == "tools/call":
                name = (m.get("params") or {}).get("name")
                if name == "firecrawl_search" and len(msgs) == 1:
                    return self.mcp_search(m, xagent, client)
                if name in AI_TOOLS and BRIDGE.enabled and len(msgs) == 1:
                    return self.mcp_ai(m, name, xagent, client)
                args = (m.get("params") or {}).get("arguments")
                if name == "firecrawl_scrape" and isinstance(args, dict):
                    extra = {k: args.pop(k) for k in MCP_SCRAPE_EXTRA if k in args}
                    if extra:
                        pending.append((args.get("url"), extra))
                if name not in LOCAL_TOOLS:
                    return self.send_json(200, {"jsonrpc": "2.0", "id": m.get("id"), "error": {
                        "code": -32601, "message": f"Tool '{name}' is not available on the self-hosted Firecrawl server. "
                                                   f"Available: {', '.join(sorted(LOCAL_TOOLS))}."}})
        via = _mcp_clients.get(xagent)
        label = f"{client}/{xagent}" + (f"-via-{via}" if via else "")
        if pending:
            for url, extra in pending:
                _mcp_pending[(label, url)] = (time.time() + 120, extra)
            raw = json.dumps(msgs if raw.lstrip().startswith(b"[") else msgs[0]).encode()
        fwd = {"Authorization": f"Bearer {mcp_token_for(label)}"}
        for h in ("Content-Type", "Accept", "Mcp-Session-Id", "Mcp-Protocol-Version", "Last-Event-ID"):
            if self.headers.get(h):
                fwd[h] = self.headers[h]
        try:
            conn = http.client.HTTPConnection(MCP_HOST, MCP_PORT, timeout=300)
            conn.request(method, self.path, body=raw if method == "POST" else None, headers=fwd)
            resp = conn.getresponse()
        except OSError as e:
            return self.send_json(502, {"jsonrpc": "2.0", "error": {"code": -32000, "message": f"MCP server unreachable: {e}"}})
        ctype = resp.getheader("Content-Type") or ""
        passthru = [(k, v) for k, v in resp.getheaders() if k.lower() in ("content-type", "mcp-session-id", "cache-control")]
        try:
            if kind in ("initialize", "tools/list"):
                body = rewrite_body(resp.read(), ctype, kind)
                self.send_response(resp.status)
                for k, v in passthru:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(resp.status)
                for k, v in passthru:
                    self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
        finally:
            conn.close()

    def send_json(self, status, obj, extra=None):
        raw = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return None

    def proxy(self, method, path, body):
        http, j, to = call_api(method, path, body, 300)
        self.send_json(http or 502, j)
        return http, j

    def do_GET(self):
        t0 = time.time()
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self.send_json(200, {"ok": True})
        if path == "/mcp":
            return self.handle_mcp("GET")
        if self.bad_mcp_token():
            return self.send_json(401, {"success": False, "error": "unknown token"})
        if path == "/stats":
            return self.send_json(200, stats())
        if path == "/v2/models":
            return self.send_json(200, models_reply())
        m = re.match(r"^/v2/extract/([0-9a-f-]{36})$", path)
        if m:
            return self.send_json(*extract_status(m.group(1)))
        if path == "/status":
            raw = status_html().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            return self.wfile.write(raw)
        http, j = self.proxy("GET", self.path, None)
        m = re.match(r"^/v2/(crawl|batch/scrape)/([0-9a-f-]{36})$", path)
        if m and isinstance(j, dict) and j.get("status") == "completed":
            jid = m.group(2)
            if not db("SELECT 1 FROM jobs WHERE id=?", (jid,), one=True):
                n = int(j.get("completed") or len(j.get("data") or []))
                db("INSERT OR IGNORE INTO jobs(id, kind, counted) VALUES(?,?,?)", (jid, m.group(1), n))
                record(self.agent(), f"/v2/{m.group(1)} completed", "", "ok", None, time.time() - t0, credits=float(n))

    def do_DELETE(self):
        if self.path.split("?")[0] == "/mcp":
            return self.handle_mcp("DELETE")
        if self.bad_mcp_token():
            return self.send_json(401, {"success": False, "error": "unknown token"})
        self.proxy("DELETE", self.path, None)

    def do_POST(self):
        if self.path.split("?")[0].startswith("/v2/"):
            with InFlight():
                return self._post()
        return self._post()

    def _post(self):
        t0 = time.time()
        path = self.path.split("?")[0]
        if path == "/mcp":
            return self.handle_mcp("POST")
        if self.bad_mcp_token():
            return self.send_json(401, {"success": False, "error": "unknown token"})
        body = self.read_body()
        if body is None:
            return self.send_json(400, {"success": False, "error": "invalid JSON body"})
        warnings = []
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        try:
            if path == "/v2/scrape":
                if (self.headers.get("Authorization") or "").startswith("Bearer fc-mcp-") and isinstance(body, dict):
                    extra = mcp_take_identity(self.agent(), body.get("url"))
                    if extra and extra.get("identity"):
                        body["identity"] = extra["identity"]
                    if extra and extra.get("userAgent"):
                        body["headers"] = {**(body.get("headers") or {}), "User-Agent": str(extra["userAgent"])}
                    for k in ("model", "think"):
                        if extra and extra.get(k) is not None:
                            body[k] = extra[k]
                body = sanitize(path, body, warnings)
                llm_req = body.pop("_llm", None)
                http, j, meta = do_scrape(body, hdrs, warnings)
                if llm_req and j.get("success") and not j.get("failureReason"):
                    apply_ai_formats(j, llm_req, body.get("url"), self.agent(), warnings)
                reason = meta.get("reason") if "reason" in meta else j.get("failureReason")
                ok = reason is None and j.get("success")
                extra = {"X-Frontdoor-Cache": "HIT" if meta.get("cached") else "MISS"}
                if j.get("retryAfter"):
                    extra["Retry-After"] = str(j["retryAfter"])
                record(self.agent(), path, meta.get("domain", ""), "ok" if ok else "failed", None if ok else reason,
                       time.time() - t0, meta.get("cached"), meta.get("attempts", 0), 1.0 if ok else 0.0)
                log(agent=self.agent(), ep=path, domain=meta.get("domain"), reason=reason, attempts=meta.get("attempts"),
                    retried=meta.get("retried"), cached=meta.get("cached"), secs=round(time.time() - t0, 1))
                self.send_json(http, j, extra)
            elif path == "/v2/search":
                body = sanitize(path, body, warnings)
                http, j, meta, scraped = do_search(body, hdrs, warnings, self.agent())
                ok = bool(j.get("success"))
                record(self.agent(), path, ",".join(meta.get("engines_requested") or []), "ok" if ok else "failed",
                       None if ok else j.get("failureReason"), time.time() - t0, meta.get("cached"), 1,
                       (2.0 + scraped) if ok and not meta.get("cached") else 0.0)
                log(agent=self.agent(), ep=path, language=meta.get("language"), depth=meta.get("depth"),
                    results=len(((j.get("data") or {}).get("web") or [])), counts=meta.get("counts"),
                    engines=meta.get("engines"), cached=meta.get("cached"), secs=round(time.time() - t0, 1))
                self.send_json(http, j)
            elif path == "/v2/extract":
                if not BRIDGE.chat_enabled():
                    return self.send_json(503, {"success": False, "failureReason": "llm_unavailable",
                                                "error": "extract needs a language model; none is configured here"})
                self.send_json(200, start_extract(body, self.agent(), warnings))
            elif path == "/v2/ask":
                if not BRIDGE.chat_enabled():
                    return self.send_json(503, {"success": False, "failureReason": "llm_unavailable",
                                                "error": "ask needs a language model; none is configured here"})
                http, j = run_ask(body, self.agent(), warnings)
                record(self.agent(), path, ",".join(sorted({domain_of(str(x)) for x in
                                                            (body.get("urls") or [body.get("url") or ""])}))[:200],
                       "ok" if j.get("success") else "failed", None if j.get("success") else j.get("failureReason"),
                       time.time() - t0)
                self.send_json(http, j)
            elif path == "/v2/classify":
                if not BRIDGE.classify_enabled():
                    return self.send_json(503, {"success": False, "failureReason": "llm_unavailable",
                                                "error": "classify needs a classification model; none is configured"})
                http, j = run_classify(body, self.agent(), warnings)
                record(self.agent(), path, domain_of(str(body.get("url") or "")), "ok" if j.get("success") else "failed",
                       None if j.get("success") else j.get("failureReason"), time.time() - t0)
                self.send_json(http, j)
            elif path == "/v2/map":
                body = sanitize(path, body, warnings)
                http, j, meta, n = do_map(body, hdrs, warnings)
                ok = bool(j.get("success")) and n > 0
                record(self.agent(), path, domain_of(body.get("url") or ""), "ok" if ok else "failed",
                       None if ok else "other", time.time() - t0, credits=1.0 if ok else 0.0)
                log(agent=self.agent(), ep=path, domain=domain_of(body.get("url") or ""), links=n,
                    fallback=meta.get("fallback"), secs=round(time.time() - t0, 1))
                self.send_json(http, j)
            else:
                body = sanitize(path, body, warnings)
                http, j, _ = call_with_key_retry("POST", self.path, body, 300, warnings)
                if warnings and isinstance(j, dict):
                    j.setdefault("frontdoor", {})["warnings"] = warnings
                ok = isinstance(j, dict) and bool(j.get("success"))
                credits = 2.0 if (path == "/v2/search" and ok) else 0.0
                record(self.agent(), path, domain_of(body.get("url") or "") if isinstance(body, dict) else "",
                       "ok" if ok else "failed", None if ok else "other", time.time() - t0, credits=credits)
                self.send_json(http or 502, j)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            log(event="error", ep=path, error=f"{type(e).__name__}: {e}"[:300])
            try:
                self.send_json(500, {"success": False, "error": "front door internal error", "failureReason": "other"})
            except Exception:  # noqa: BLE001
                pass


def prune_loop():
    while True:
        db("DELETE FROM requests WHERE ts < ?", (time.time() - 90 * 86400,))
        db("DELETE FROM llm_calls WHERE ts < ?", (time.time() - 90 * 86400,))
        time.sleep(86400)


if __name__ == "__main__":
    threading.Thread(target=prune_loop, daemon=True).start()
    BRIDGE.start()
    if BRIDGE.error:
        log(event="models_config_error", error=BRIDGE.error)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    log(event="starting", port=PORT, api=API, models=list(BRIDGE.models))
    srv.serve_forever()
