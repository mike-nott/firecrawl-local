"""Camoufox stealth browser implementing Firecrawl's playwright-service contract.

POST /scrape {url, wait_after_load, timeout, headers, check_selector, skip_tls_verification}
  -> 200 {content, pageStatusCode, contentType?, pageError?}
     private/local target -> 200 {content:"", pageStatusCode:403, pageError}
     site/network error   -> 500 {error}   (as the stock service, so Firecrawl classifies it the same way)
     Camoufox itself broken -> answer from the stock playwright-service (fallback)
GET /health -> 200 when a page can be opened
"""
import asyncio, ipaddress, json, os, re, socket, time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import tldextract
from aiohttp import web
from camoufox.async_api import AsyncCamoufox
from camoufox.fingerprints import _build_init_script, generate_context_fingerprint
from camoufox.utils import context_identity, new_context_options
from playwright.async_api import Error as PWError, TimeoutError as PWTimeout

PORT = int(os.environ.get("PORT", "3000"))
MAX_PAGES = int(os.environ.get("MAX_CONCURRENT_PAGES", "5"))
RECYCLE_AFTER = int(os.environ.get("RECYCLE_AFTER_CONTEXTS", "100"))
DRAIN_MAX_S = 300  # a retired browser is closed after this long even if a page is still open
FALLBACK_URL = os.environ.get("FALLBACK_URL", "http://playwright-service:3000/scrape")
STATE_DIR = Path(os.environ.get("STATE_DIR", "/state"))
DNS_TTL = 30.0
BLOCK_TYPES = {"image", "media", "font"}
AD_DOMAINS = ("doubleclick.net", "adservice.google.com", "googlesyndication.com", "googletagservices.com",
              "googletagmanager.com", "google-analytics.com", "adsystem.com", "adservice.com", "adnxs.com",
              "ads-twitter.com", "facebook.net", "fbcdn.net", "amazon-adsystem.com")
CHALLENGE_RE = re.compile(r"just a moment|checking your browser|attention required|verify (that )?you are (a )?human|"
                          r"please wait while we verify|ddos protection by|one more step", re.I)
NET_ERR_RE = re.compile(r"NS_ERROR_|net::ERR_|Timeout .*exceeded|SSL_ERROR|SEC_ERROR|ERR_NAME_NOT_RESOLVED|"
                        r"NS_BINDING_ABORTED|Navigation .*interrupted|Download is starting", re.I)

extract = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)  # bundled suffix list, never fetched
_dns_cache: dict[str, tuple[float, bool, str]] = {}


def log(**kw):
    print(json.dumps(kw, separators=(",", ":")), flush=True)


class Blocked(Exception):
    pass


class BrowserBroken(Exception):
    pass


async def host_is_public(host: str) -> tuple[bool, str]:
    host = host.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False, "localhost targets are not allowed"
    now = time.monotonic()
    hit = _dns_cache.get(host)
    if hit and hit[0] > now:
        return hit[1], hit[2]
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        addrs = [str(ip)]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            addrs = sorted({i[4][0] for i in infos})
        except OSError:
            # Unresolvable: let the browser fail normally (reported as a network error, not a security block).
            _dns_cache[host] = (now + DNS_TTL, True, "")
            return True, ""
    bad = [a for a in addrs if not ipaddress.ip_address(a.split("%")[0]).is_global]
    res = (False, f'hostname "{host}" resolves to a non-public address') if bad else (True, "")
    _dns_cache[host] = (now + DNS_TTL, *res)
    return res


async def assert_safe(url: str):
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise Blocked(f'unsupported protocol "{p.scheme}:"')
    ok, why = await host_is_public(p.hostname or "")
    if not ok:
        raise Blocked(why)


class Slot:
    """One running Camoufox: the pages it has served and those open now."""

    def __init__(self, cm, browser):
        self.cm, self.browser = cm, browser
        self.uses = self.active = 0
        self.idle = asyncio.Event()
        self.idle.set()


class BrowserPool:
    """Camoufox keeps about 30 MB for every page it has served, so it is replaced every RECYCLE_AFTER pages. New pages
    go to the new browser at once; the old one closes when its last page finishes. (Waiting for a moment with no page
    open instead never recycles it under steady load, and it grows until the kernel kills it.)"""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.current = None
        self.slots = {}  # browser -> Slot, including browsers still finishing their pages
        self.tasks = set()

    @property
    def uses(self):
        return self.current.uses if self.current else 0

    async def _launch(self):
        cm = AsyncCamoufox(headless="virtual", os="windows", geoip=True, locale=FC_LANG, humanize=True, block_webrtc=True)
        browser = await cm.__aenter__()
        self.current = self.slots[browser] = Slot(cm, browser)
        log(event="browser_launched", running=len(self.slots))

    def _retire(self, reason):
        slot, self.current = self.current, None
        if slot:
            task = asyncio.create_task(self._drain(slot, reason))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _drain(self, slot, reason):
        try:
            await asyncio.wait_for(slot.idle.wait(), DRAIN_MAX_S)
        except asyncio.TimeoutError:
            reason += ", pages still open"
        try:
            await asyncio.wait_for(slot.cm.__aexit__(None, None, None), 20)
        except Exception as e:  # noqa: BLE001
            log(event="browser_close_error", error=str(e)[:200])
        self.slots.pop(slot.browser, None)
        log(event="browser_closed", reason=reason, pages=slot.uses, running=len(self.slots))

    async def acquire(self):
        async with self.lock:
            if self.current and not self.current.browser.is_connected():
                self._retire("disconnected")
            elif self.current and self.current.uses >= RECYCLE_AFTER:
                self._retire("recycled")
            if self.current is None:
                try:
                    await self._launch()
                except Exception as e:  # noqa: BLE001
                    raise BrowserBroken(f"launch failed: {e}") from e
            slot = self.current
            slot.uses += 1
            slot.active += 1
            slot.idle.clear()
            return slot.browser

    def release(self, browser):
        slot = self.slots.get(browser)
        if slot:
            slot.active -= 1
            if slot.active == 0:
                slot.idle.set()

    async def mark_broken(self, browser):
        async with self.lock:
            if self.current and self.current.browser is browser:
                self._retire("broken")


pool = BrowserPool()
sem = asyncio.Semaphore(MAX_PAGES)


# ------------------------------------------------------------------ per-request identities (step 9)
# The front door asks for an identity with two ordinary headers (the only channel Firecrawl passes on, and the same
# headers its plain-fetch fallback sends): User-Agent and Accept-Language. Without either, scraping is unchanged.
CHROMIUM_IDLE_S = 600
MOBILE_W, MOBILE_H, MOBILE_DPR = 412, 915, 2.625
# The server's own language and time zone (config: FC_LANG, FC_TZ): the default identity and the Google search identity.
FC_LANG = (os.environ.get("FC_LANG") or "en-GB").strip()
FC_LANG_BASE = FC_LANG.split("-")[0].lower()
FC_REGION = (FC_LANG.split("-")[1:] or ["GB"])[0].upper()
FC_TZ = (os.environ.get("FC_TZ") or "Europe/London").strip()
CHROMIUM_UA_RE = re.compile(r"Chrome/|CriOS/|Safari/|Googlebot|bingbot|AdsBot|Mediapartners", re.I)
LANG_REGION = {"en": "GB", "de": "DE", "fr": "FR", "es": "ES", "it": "IT", "nl": "NL", "pt": "PT", "pl": "PL", "sv": "SE",
               "da": "DK", "nb": "NO", "no": "NO", "fi": "FI", "cs": "CZ", "el": "GR", "tr": "TR", "hu": "HU", "ro": "RO",
               "uk": "UA", "ru": "RU", "ja": "JP", "ko": "KR", "zh": "CN", "ar": "SA", "hi": "IN", "he": "IL", "th": "TH"}
REGION_TZ = {"GB": "Europe/London", "IE": "Europe/Dublin", "US": "America/New_York", "CA": "America/Toronto",
             "AU": "Australia/Sydney", "NZ": "Pacific/Auckland", "DE": "Europe/Berlin", "AT": "Europe/Vienna",
             "CH": "Europe/Zurich", "FR": "Europe/Paris", "BE": "Europe/Brussels", "NL": "Europe/Amsterdam",
             "LU": "Europe/Luxembourg", "ES": "Europe/Madrid", "PT": "Europe/Lisbon", "IT": "Europe/Rome",
             "PL": "Europe/Warsaw", "SE": "Europe/Stockholm", "NO": "Europe/Oslo", "DK": "Europe/Copenhagen",
             "FI": "Europe/Helsinki", "CZ": "Europe/Prague", "GR": "Europe/Athens", "TR": "Europe/Istanbul",
             "HU": "Europe/Budapest", "RO": "Europe/Bucharest", "UA": "Europe/Kyiv", "RU": "Europe/Moscow",
             "IL": "Asia/Jerusalem", "JP": "Asia/Tokyo", "KR": "Asia/Seoul", "CN": "Asia/Shanghai", "TW": "Asia/Taipei",
             "HK": "Asia/Hong_Kong", "IN": "Asia/Kolkata", "SG": "Asia/Singapore", "TH": "Asia/Bangkok",
             "AE": "Asia/Dubai", "SA": "Asia/Riyadh", "ZA": "Africa/Johannesburg", "BR": "America/Sao_Paulo",
             "MX": "America/Mexico_City", "AR": "America/Argentina/Buenos_Aires"}


def header(headers: dict, name: str):
    return next((v for k, v in headers.items() if k.lower() == name and isinstance(v, str) and v.strip()), None)


def parse_identity(headers: dict):
    """-> None (the default identity) or {engine, os, mobile, device, ua, locale, tz}"""
    ua, al = header(headers, "user-agent"), header(headers, "accept-language")
    if not ua and not al:
        return None
    tag = (al or FC_LANG).split(",")[0].split(";")[0].strip().replace("_", "-")
    parts = tag.split("-")
    lang = parts[0].lower() or "en"
    region = (next((p.upper() for p in parts[1:] if len(p) == 2), None)
              or (FC_REGION if lang == FC_LANG_BASE else LANG_REGION.get(lang, FC_REGION)))
    ident = {"engine": "camoufox", "os": "windows", "mobile": False, "device": None, "ua": ua, "al": al,
             "locale": f"{lang}-{region}", "tz": FC_TZ if region == FC_REGION else REGION_TZ.get(region, FC_TZ)}
    if not al and not (ua and re.search(r"Googlebot|bingbot", ua)):
        ident["al"] = f"{ident['locale']},{lang};q=0.9"  # what the default identity sends
    if not ua:
        return ident
    if "Firefox/" in ua and not re.search(r"Chrome/|Googlebot|bingbot", ua):
        ident["mobile"] = bool(re.search(r"Android|Mobile|iPhone|iPad", ua))
        ident["os"] = ("macos" if re.search(r"Macintosh|Mac OS X", ua) and not ident["mobile"]
                       else "linux" if re.search(r"Linux|X11|Android", ua) else "windows")
    elif CHROMIUM_UA_RE.search(ua):
        ident.update(engine="chromium", os=None, mobile=bool(re.search(r"Mobile|iPhone|Android", ua)),
                     device="iPhone 15" if "iPhone" in ua else "Pixel 7" if "Pixel 7" in ua else None)
    return ident  # anything else: Camoufox Windows, with that exact UA


def identity_label(ident) -> str:
    kind = ident["device"] or ident["os"] or ("mobile" if ident["mobile"] else "desktop")
    return f'{ident["engine"]}/{kind}{"/mobile" if ident["mobile"] and not ident["device"] else ""}/{ident["locale"]}'


async def camoufox_identity_context(browser, ident, **kw):
    """A Camoufox context with its own consistent fingerprint (the same API as the Google identity): the OS, locale
    and time zone asked for, the exact UA, and for mobile a phone screen with touch."""
    major = browser.version.split(".", 1)[0]
    os_name, webgl = context_identity(browser, ident["os"], None)
    over = {}
    if ident["ua"]:
        over["navigator.userAgent"] = ident["ua"]
    if ident["mobile"]:
        over.update({"screen.width": MOBILE_W, "screen.height": MOBILE_H, "screen.availWidth": MOBILE_W,
                     "screen.availHeight": MOBILE_H, "window.outerWidth": MOBILE_W, "window.outerHeight": MOBILE_H,
                     "window.innerWidth": MOBILE_W, "window.innerHeight": MOBILE_H, "navigator.maxTouchPoints": 5,
                     "navigator.platform": "Linux armv81", "navigator.oscpu": "Linux armv81"})
        kw.update(viewport={"width": MOBILE_W, "height": MOBILE_H}, screen={"width": MOBILE_W, "height": MOBILE_H},
                  has_touch=True, device_scale_factor=MOBILE_DPR)
    fp = await asyncio.get_running_loop().run_in_executor(None, lambda: generate_context_fingerprint(
        os=os_name, ff_version=major, locale=ident["locale"], timezone=ident["tz"], webgl_config=webgl,
        config_overrides=over or None))
    if ident["mobile"]:
        fp["init_script"] = mobile_init_script(fp)
    ctx = await browser.new_context(**new_context_options(fp, kw, None, None))
    await ctx.add_init_script(fp["init_script"])
    if ident["mobile"]:
        await ctx.add_init_script("Object.defineProperty(Navigator.prototype, 'maxTouchPoints', "
                                  "{get() { return 5; }, configurable: true, enumerable: true});")
    return ctx


def mobile_init_script(fp) -> str:
    """Camoufox renders its per-context script from the drawn identity's own platform and screen, which config
    overrides do not reach; render it again with the phone's (the same values its generate_context_fingerprint uses,
    camoufox 0.5.9)."""
    config, preset = fp["config"], fp["preset"]
    nav, webgl = preset.get("navigator", {}), preset.get("webgl", {})
    return _build_init_script({
        "navigatorPlatform": "Linux armv81", "navigatorOscpu": "Linux armv81",
        "navigatorUserAgent": config.get("navigator.userAgent"), "navigatorAppVersion": config.get("navigator.appVersion"),
        "hardwareConcurrency": nav.get("hardwareConcurrency") or config.get("navigator.hardwareConcurrency"),
        "webglVendor": webgl.get("unmaskedVendor"), "webglRenderer": webgl.get("unmaskedRenderer"),
        "screenWidth": MOBILE_W, "screenHeight": MOBILE_H, "screenColorDepth": 24, "timezone": config.get("timezone"),
        "fontList": config.get("fonts"), "speechVoices": config.get("voices"), "webrtcIP": ""})


class ChromiumPool:
    """Playwright Chromium for Chrome-style identities (iPhone, Pixel, Googlebot, Bingbot, free-form Chrome or Safari
    user agents). Started on first use and closed after CHROMIUM_IDLE_S idle, so it costs nothing unless asked for."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.pw = self.browser = None
        self.active = 0
        self.last = 0.0

    async def acquire(self):
        async with self.lock:
            if self.browser is None or not self.browser.is_connected():
                await self._close()
                try:
                    from playwright.async_api import async_playwright
                    self.pw = await async_playwright().start()
                    self.browser = await self.pw.chromium.launch(
                        headless=True, channel="chromium", args=["--disable-blink-features=AutomationControlled"])
                except Exception as e:  # noqa: BLE001
                    err = BrowserBroken(f"chromium launch failed: {e}")
                    err.chromium = True
                    raise err from e
                log(event="chromium_launched")
            self.active += 1
            self.last = time.monotonic()
            return self.browser

    def release(self, _browser):
        self.active -= 1
        self.last = time.monotonic()

    async def _close(self):
        b, p, self.browser, self.pw = self.browser, self.pw, None, None
        for closer in (b.close if b else None, p.stop if p else None):
            if closer:
                try:
                    await asyncio.wait_for(closer(), 20)
                except Exception:  # noqa: BLE001
                    pass

    async def mark_broken(self, _browser):
        async with self.lock:
            if self.active <= 1:
                await self._close()

    async def reap(self):
        while True:
            await asyncio.sleep(60)
            async with self.lock:
                if self.browser is not None and self.active == 0 and time.monotonic() - self.last > CHROMIUM_IDLE_S:
                    await self._close()
                    log(event="chromium_closed", reason="idle")


chromium = ChromiumPool()


async def chromium_context(browser, ident, **kw):
    if ident["device"]:
        opts = {k: v for k, v in chromium.pw.devices[ident["device"]].items() if k != "default_browser_type"}
    elif ident["mobile"]:
        opts = {"viewport": {"width": MOBILE_W, "height": MOBILE_H}, "screen": {"width": MOBILE_W, "height": MOBILE_H},
                "device_scale_factor": MOBILE_DPR, "is_mobile": True, "has_touch": True}
    else:
        opts = {"viewport": {"width": 1366, "height": 768}}
    opts.update(user_agent=ident["ua"], locale=ident["locale"], timezone_id=ident["tz"], **kw)
    ctx = await browser.new_context(**opts)
    if ident["ua"] and not re.search(r"Chrome/", ident["ua"]):  # Safari and the old bot strings: no userAgentData
        await ctx.add_init_script("delete Navigator.prototype.userAgentData;")
    return ctx


async def chromium_emulate(ctx, page, ident):
    """Chromium reports its real platform (Linux x86_64) in navigator.platform and the client hints whatever the UA
    says; make them match the UA asked for."""
    ua = ident["ua"] or ""
    if "iPhone" in ua:
        plat, ch = "iPhone", None
    elif "iPad" in ua:
        plat, ch = "MacIntel", None
    elif "Android" in ua:
        m = re.search(r"Android ([\d.]+)(?:; ([^;)]+))?", ua)
        plat, ch = "Linux armv81", ("Android", (m.group(1) if m else "14") + ".0.0", (m.group(2) or "").strip() if m else "")
    elif "Windows" in ua:
        plat, ch = "Win32", ("Windows", "10.0.0", "")
    elif "Macintosh" in ua:
        plat, ch = "MacIntel", ("macOS", "14.5.0", "")
    else:
        plat, ch = "Linux x86_64", ("Linux", "", "")
    # CDP wants bare language tags and adds the q-values itself
    langs = ",".join(t.split(";")[0].strip() for t in (ident["al"] or ident["locale"]).split(",") if t.strip())
    params = {"userAgent": ua, "platform": plat, "acceptLanguage": langs}
    full = re.search(r"Chrome/([\d.]+)", ua)
    if ch and full:
        major = full.group(1).split(".")[0]
        brands = [{"brand": "Chromium", "version": major}, {"brand": "Google Chrome", "version": major},
                  {"brand": "Not)A;Brand", "version": "24"}]
        params["userAgentMetadata"] = {
            "brands": brands, "fullVersionList": [{**b, "version": full.group(1) if b["version"] == major else "24.0.0.0"}
                                                  for b in brands],
            "fullVersion": full.group(1), "platform": ch[0], "platformVersion": ch[1], "model": ch[2],
            "architecture": "" if ch[0] == "Android" else "x86", "bitness": "" if ch[0] == "Android" else "64",
            "mobile": ident["mobile"], "wow64": False}
    cdp = await ctx.new_cdp_session(page)
    await cdp.send("Emulation.setUserAgentOverride", params)
    if ident["mobile"]:
        await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})


def state_path(url: str) -> Path:
    e = extract(url)
    rd = getattr(e, "top_domain_under_public_suffix", None) or getattr(e, "registered_domain", "") or (urlparse(url).hostname or "unknown")
    return STATE_DIR / (re.sub(r"[^a-z0-9.-]", "_", rd.lower()) + ".json")


async def page_text_len(page) -> int:
    try:
        return await page.evaluate("() => (document.body ? document.body.innerText.length : 0)")
    except PWError:
        return -1


async def looks_like_challenge(page) -> bool:
    try:
        t = await page.evaluate("() => (document.title || '') + ' ' + (document.body ? document.body.innerText.slice(0, 2000) : '')")
    except PWError:
        return True  # navigating (challenge redirect in progress)
    return bool(CHALLENGE_RE.search(t))


GOOGLE_SERP_RE = re.compile(r"^https://www\.google\.[a-z.]+/search\?", re.I)
GOOGLE_HOST_RE = re.compile(r"(^|\.)(google\.[a-z.]+|gstatic\.com|googleusercontent\.com|googleapis\.com)$", re.I)
GOTO_GAP_S = float(os.environ.get("GOOGLE_GOTO_GAP_S", "0.5"))
# Firecrawl gives its browser engine 30 s before falling back to a plain fetch, so a results page (with any link
# resolving) must be back well inside that.
SERP_BUDGET_S = float(os.environ.get("GOOGLE_SERP_BUDGET_S", "27"))
GOTO_RE = re.compile(r'href="(/goto\?url=[^"]+)"')
# The server's Google account: its cookies are used for result pages only (never for other Google URLs an agent
# scrapes), with one fixed browser identity, so the signed-in session looks like one consistent browser.
GOOGLE_SESSION = STATE_DIR / "google-session.json"
GOOGLE_IDENTITY = STATE_DIR / "google-identity.json"
GOOGLE_PAUSE = STATE_DIR / "google-pause.json"
PAUSE_BASE_S, PAUSE_MAX_S = 300, 3600  # then the next real search is the test
GOOGLE_REFUSED_RE = re.compile(r"unusual traffic|our systems have detected", re.I)
GOOGLE_SOCS = os.environ.get("GOOGLE_SOCS", "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg")


def google_pause() -> dict:
    try:
        return json.loads(GOOGLE_PAUSE.read_text())
    except (OSError, ValueError):
        return {"until": 0, "strikes": 0, "last": 0}


def google_refused() -> dict:
    """Google answered 429 or its 'unusual traffic' page: no result-page requests for 5 minutes, doubling on each
    refusal in a row up to an hour. After the pause the next real search is the test; a normal answer resets it."""
    p = google_pause()
    now = time.time()
    strikes = p.get("strikes", 0) + 1
    p = {"until": int(now + min(PAUSE_MAX_S, PAUSE_BASE_S * 2 ** (strikes - 1))), "strikes": strikes, "last": int(now)}
    write_private(GOOGLE_PAUSE, p)
    log(event="google_paused", strikes=strikes, until=p["until"])
    return p


def google_marker_page(**meta) -> dict:
    """A small page Firecrawl passes through unchanged (a 429 makes it retry other engines and fail), carrying the
    state for the front door in meta tags."""
    body = "<p>Google result pages are paused by the local browser.</p>" if "google_paused" in meta else "<p>-</p>"
    return {"content": add_meta(f"<html><head><title>Google paused</title></head><body>{body}</body></html>", **meta),
            "pageStatusCode": 200}


def write_private(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        os.chmod(tmp, 0o600)
        json.dump(data, f)
    os.replace(tmp, path)


async def google_identity(browser) -> dict:
    major = browser.version.split(".", 1)[0]
    try:
        saved = json.loads(GOOGLE_IDENTITY.read_text())
        if saved.get("ff_major") == major:
            return saved["fp"]
        log(event="google_identity_renewed", reason="browser version changed", old=saved.get("ff_major"), new=major)
    except (OSError, ValueError, KeyError):
        pass
    os_name, webgl = context_identity(browser, "windows", None)
    fp = await asyncio.get_running_loop().run_in_executor(None, lambda: generate_context_fingerprint(
        os=os_name, ff_version=major, locale=FC_LANG, timezone=FC_TZ, webgl_config=webgl))
    write_private(GOOGLE_IDENTITY, {"ff_major": major, "created": int(time.time()), "fp": fp})
    log(event="google_identity_created", ff_major=major)
    return fp


async def google_context(browser, **kw):
    fp = await google_identity(browser)
    ctx = await browser.new_context(**new_context_options(fp, kw, None, None))
    await ctx.add_init_script(fp["init_script"])
    return ctx


async def ensure_socs(ctx):
    names = {c["name"] for c in await ctx.cookies("https://www.google.com")}
    if "SOCS" not in names:
        await ctx.add_cookies([{"name": "SOCS", "value": GOOGLE_SOCS, "domain": ".google.com", "path": "/",
                                "secure": True, "sameSite": "Lax", "expires": time.time() + 390 * 86400}])


async def save_google_session(ctx):
    state = await ctx.storage_state()
    state["cookies"] = [c for c in state.get("cookies", []) if GOOGLE_HOST_RE.search(c.get("domain", "").lstrip("."))]
    state["origins"] = [o for o in state.get("origins", []) if GOOGLE_HOST_RE.search(urlparse(o.get("origin", "")).hostname or "")]
    write_private(GOOGLE_SESSION, state)


def organic_gotos(content: str) -> list[str]:
    """The /goto link of each organic result: the link just before each result heading, never a block marked
    Sponsored (following an ad's link could register as an ad click; ads use /aclk links anyway)."""
    picked = []
    for m in re.finditer(r"<h3[^>]*>", content):
        before = content[max(0, m.start() - 1500):m.start()]
        links = GOTO_RE.findall(before)
        if links and "Sponsored" not in before:
            picked.append(links[-1])
    return list(dict.fromkeys(picked))[:30]


async def resolve_by_click(ctx, content: str, hrefs: list[str], deadline: float) -> tuple[str, int]:
    """Fallback when Google serves /goto links (no trusted session): open each link in a real tab, one at a time
    (Google refuses them in parallel), take the real URL from the navigation request that leaves Google and stop
    the load there. About 2-5 s per link."""
    tab = await ctx.new_page()
    hit: dict = {}

    def on_request(req):
        try:
            if "url" in hit or req.frame != tab.main_frame or not req.is_navigation_request():
                return
            if req.url.startswith(("http://", "https://")) and not GOOGLE_HOST_RE.search(urlparse(req.url).hostname or ""):
                hit["url"] = req.url
                hit["event"].set()
        except PWError:
            pass

    tab.on("request", on_request)
    ok = misses = 0
    try:
        for h in hrefs:
            left = deadline - time.monotonic()
            if left < 4 or misses >= 2:
                break
            hit.clear()
            hit["event"] = asyncio.Event()
            nav = asyncio.create_task(tab.goto("https://www.google.com" + h.replace("&amp;", "&"), wait_until="commit",
                                               timeout=int(min(12, left - 1) * 1000)))
            try:
                await asyncio.wait_for(hit["event"].wait(), timeout=min(12, left - 1))
            except asyncio.TimeoutError:
                pass
            try:
                await tab.goto("about:blank", timeout=3000)
            except PWError:
                pass
            try:
                await nav
            except (PWError, asyncio.CancelledError):
                pass
            if "url" in hit:
                real = hit["url"].replace("&", "&amp;").replace(chr(34), "%22")
                content = content.replace(f'href="{h}"', f'href="{real}"')
                ok += 1
                misses = 0
            else:
                misses += 1
            await asyncio.sleep(GOTO_GAP_S)
    finally:
        try:
            await tab.close()
        except PWError:
            pass
    return content, ok


def add_meta(content: str, **values) -> str:
    tags = "".join(f'<meta name="fc-{k.replace("_", "-")}" content="{v}">' for k, v in values.items())
    m = re.search(r"<head[^>]*>", content[:5000], re.I)
    return content[:m.end()] + tags + content[m.end():] if m else tags + content


async def scrape(body: dict) -> tuple[int, dict]:
    url = body.get("url")
    timeout_ms = int(body.get("timeout") or 15000)
    wait_after = int(body.get("wait_after_load") or 0)
    selector = body.get("check_selector")
    raw_headers = body.get("headers") if isinstance(body.get("headers"), dict) else {}
    # The identity's context sets the User-Agent itself; Accept-Language stays as asked (the same value the plain-fetch
    # fallback would send).
    headers = {k: v for k, v in raw_headers.items() if k.lower() != "user-agent"}
    t0 = time.monotonic()
    deadline = t0 + max(2.0, timeout_ms / 1000 - 1.5)
    left_ms = lambda: max(0, int((deadline - time.monotonic()) * 1000))  # noqa: E731

    if not url or not isinstance(url, str):
        return 400, {"error": "URL is required"}
    try:
        await assert_safe(url)
    except Blocked as e:
        return 200, {"content": "", "pageStatusCode": 403, "pageError": f'Blocked insecure target URL "{url}": {e}'}

    info = {"domain": urlparse(url).hostname, "challenge": False}
    if GOOGLE_SERP_RE.match(url):
        until = google_pause().get("until", 0)
        if until > time.time():
            log(**info, status="google_paused", until=until)
            return 200, google_marker_page(google_paused=until)
    serp = bool(GOOGLE_SERP_RE.match(url))
    ident = None if serp else parse_identity(raw_headers)  # Google result pages keep their own fixed identity
    owner = chromium if ident and ident["engine"] == "chromium" else pool
    if ident:
        info["identity"] = identity_label(ident)
        if ident["al"] and not header(headers, "accept-language"):
            headers["Accept-Language"] = ident["al"]
    async with sem:
        browser = await owner.acquire()
        ctx = page = None
        blocked_nav = {}
        try:
            has_session = serp and GOOGLE_SESSION.exists()
            sp = GOOGLE_SESSION if has_session else state_path(url)
            try:
                opts = dict(ignore_https_errors=bool(body.get("skip_tls_verification")),
                            storage_state=str(sp) if sp.exists() and not ident else None)
                if ident:  # a fresh context: identities never share the per-site cookie files
                    ctx = await (chromium_context(browser, ident, **opts) if owner is chromium
                                 else camoufox_identity_context(browser, ident, **opts))
                else:
                    ctx = await (google_context(browser, **opts) if serp else browser.new_context(**opts))
                if has_session:
                    # A Cookie header would replace the session's own cookies.
                    headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
                    await ensure_socs(ctx)
                page = await ctx.new_page()
                if ident and owner is chromium:
                    await chromium_emulate(ctx, page, ident)
            except PWError as e:
                raise BrowserBroken(f"context/page failed: {e}") from e

            async def route(r):
                req = r.request
                try:
                    if req.resource_type in BLOCK_TYPES:
                        return await r.abort()
                    host = (urlparse(req.url).hostname or "").lower()
                    if any(host == d or host.endswith("." + d) for d in AD_DOMAINS):
                        return await r.abort()
                    if req.url.startswith(("http://", "https://")):
                        ok, why = await host_is_public(host)
                        if not ok:
                            if req.is_navigation_request():
                                blocked_nav["why"] = why
                            return await r.abort("blockedbyclient")
                    await r.continue_()
                except PWError:
                    pass

            await page.route("**/*", route)
            if headers:
                await page.set_extra_http_headers(headers)
            last = {}

            def on_response(resp):
                try:
                    if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                        last["resp"] = resp
                except PWError:
                    pass

            page.on("response", on_response)

            try:
                first = await page.goto(url, wait_until="domcontentloaded", timeout=left_ms() or 1)
            except PWError as e:
                if blocked_nav:
                    return 200, {"content": "", "pageStatusCode": 403, "pageError": f'Blocked insecure target URL "{url}": {blocked_nav["why"]}'}
                if "closed" in str(e).lower() and not NET_ERR_RE.search(str(e)):
                    raise BrowserBroken(str(e)) from e
                log(**info, status="net_error", error=str(e)[:160], secs=round(time.monotonic() - t0, 1))
                return 500, {"error": "An error occurred while fetching the page."}
            if first is not None and "resp" not in last:
                last["resp"] = first

            # Smart waits, all inside the deadline.
            try:
                await page.wait_for_load_state("networkidle", timeout=min(5000, left_ms()) or 1)
            except PWError:
                pass
            if await looks_like_challenge(page):
                info["challenge"] = True
                end = min(deadline, time.monotonic() + 15)
                while time.monotonic() < end and await looks_like_challenge(page):
                    await asyncio.sleep(1)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=min(5000, left_ms()) or 1)
                except PWError:
                    pass
            end = min(deadline, time.monotonic() + 6)
            prev = -2
            while time.monotonic() < end:
                n = await page_text_len(page)
                if n == prev and n > 0:
                    break
                prev = n
                await asyncio.sleep(0.5)
            if wait_after > 0 and left_ms() > 0:
                await page.wait_for_timeout(min(wait_after, left_ms()))
            if selector:
                try:
                    await page.wait_for_selector(selector, timeout=left_ms() or 1)
                except PWError:
                    log(**info, status="selector_missing", secs=round(time.monotonic() - t0, 1))
                    return 500, {"error": "Required selector not found"}

            resp = last.get("resp")
            status = resp.status if resp else 200
            ctype = None
            content = None
            if resp:
                try:
                    ctype = (await resp.all_headers()).get("content-type")
                except PWError:
                    ctype = None
                if ctype and ("application/json" in ctype.lower() or "text/plain" in ctype.lower()):
                    try:
                        content = (await resp.body()).decode("utf-8", errors="replace")
                    except PWError:
                        content = None
            if content is None:
                try:
                    content = await page.content()
                except PWError as e:
                    if "closed" in str(e).lower():
                        raise BrowserBroken(str(e)) from e
                    await asyncio.sleep(1)
                    content = await page.content()
            if serp and (status == 429 or "/sorry/" in page.url or GOOGLE_REFUSED_RE.search(content[:300000] if status != 200 else "")
                         or (status == 200 and "/sorry/index" in content[:5000])):
                p = google_refused()
                log(**info, status=status, google_refused=True, secs=round(time.monotonic() - t0, 1))
                return 200, google_marker_page(google_paused=p["until"])
            if serp:
                if google_pause().get("strikes"):
                    write_private(GOOGLE_PAUSE, {"until": 0, "strikes": 0, "last": google_pause().get("last", 0)})
                    log(event="google_resumed")
                gotos = organic_gotos(content)
                names = {c["name"] for c in await ctx.cookies("https://www.google.com")}
                session = "none" if not has_session else ("signed_in" if not gotos and "SID" in names else "lapsed")
                meta = {"google_session": session}
                if gotos:
                    content, n_ok = await resolve_by_click(ctx, content, gotos, min(deadline, t0 + SERP_BUDGET_S))
                    meta["google_resolved"] = f"{n_ok}/{len(gotos)}"
                info.update(meta)
                content = add_meta(content, **meta)
            try:
                if ident:
                    pass
                elif has_session:
                    await save_google_session(ctx)
                else:
                    tmp = sp.with_suffix(".tmp")
                    await ctx.storage_state(path=str(tmp))
                    os.replace(tmp, sp)
            except (PWError, OSError):
                pass
            out = {"content": content, "pageStatusCode": status}
            if ctype:
                out["contentType"] = ctype
            if status != 200:
                try:
                    out["pageError"] = f"{status} {HTTPStatus(status).phrase}"
                except ValueError:
                    out["pageError"] = f"{status} Unknown"
            log(**info, status=status, chars=len(content), secs=round(time.monotonic() - t0, 1))
            return 200, out
        except BrowserBroken as e:
            e.chromium, e.browser = owner is chromium, browser
            raise
        finally:
            for closer in (page, ctx):
                if closer is not None:
                    try:
                        await closer.close()
                    except Exception:  # noqa: BLE001
                        pass
            owner.release(browser)


async def fallback(body: dict) -> tuple[int, dict]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=int(body.get("timeout") or 15000) / 1000 + 15)) as s:
        async with s.post(FALLBACK_URL, json=body) as r:
            try:
                return r.status, await r.json(content_type=None)
            except Exception:  # noqa: BLE001
                return 500, {"error": "fallback returned invalid JSON"}


async def handle_scrape(request: web.Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        status, out = await scrape(body)
    except BrowserBroken as e:
        is_chromium = getattr(e, "chromium", False)
        log(event="chromium_broken_fallback" if is_chromium else "camoufox_broken_fallback",
            domain=urlparse(str(body.get("url"))).hostname, error=str(e)[:200])
        await (chromium if is_chromium else pool).mark_broken(getattr(e, "browser", None))
        try:
            status, out = await fallback(body)
        except Exception as fe:  # noqa: BLE001
            log(event="fallback_failed", error=str(fe)[:200])
            status, out = 500, {"error": "An error occurred while fetching the page."}
    except Exception as e:  # noqa: BLE001
        log(event="unexpected_error", domain=urlparse(str(body.get("url"))).hostname, error=f"{type(e).__name__}: {e}"[:200])
        status, out = 500, {"error": "An error occurred while fetching the page."}
    return web.json_response(out, status=status)


async def handle_health(_request: web.Request):
    try:
        async with sem:
            browser = await pool.acquire()
            try:
                ctx = await browser.new_context()
                page = await ctx.new_page()
                await page.close()
                await ctx.close()
            finally:
                pool.release(browser)
        return web.json_response({"status": "healthy", "maxConcurrentPages": MAX_PAGES, "contextsSinceLaunch": pool.uses})
    except Exception as e:  # noqa: BLE001
        return web.json_response({"status": "unhealthy", "error": str(e)[:200]}, status=503)


def main():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    app = web.Application(client_max_size=1024 * 1024)

    async def start_reaper(_app):
        _app["reaper"] = asyncio.create_task(chromium.reap())

    app.on_startup.append(start_reaper)
    app.add_routes([web.post("/scrape", handle_scrape), web.get("/health", handle_health)])
    log(event="starting", port=PORT, max_pages=MAX_PAGES)
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
