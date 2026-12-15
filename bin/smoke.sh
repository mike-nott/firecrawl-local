#!/bin/bash
# Smoke test for a firecrawl-local server. Run as root on the server: sudo fcl smoke
# Exit code = number of failed checks. Costs nothing: paid engines run fixed queries that stay cached for a day.
set -uo pipefail
ROOT=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
cd "$ROOT"
set -a; . config/firecrawl.env; set +a
export COMPOSE_ENV_FILES="$ROOT/pins.env,$ROOT/config/pins.local.env,$ROOT/config/firecrawl.env,$ROOT/.env"

HOST=${FC_HOSTNAME:-firecrawl}
IP=$FC_LAN_IP
BASE="https://$HOST"
CA=$ROOT/tls/ca.crt
KEY=$(sed -nE 's/^"Bearer ([^"]+)".*/\1/p' secrets/api_keys.map | head -1)
CLIENT=$(sed -nE 's/^"Bearer [^"]+" "?([^";]+)"?;$/\1/p' secrets/api_keys.map | head -1)
FAILS=0
pass() { printf '  PASS  %s\n' "$1"; }
fail() { printf '  FAIL  %s %s\n' "$1" "${2:-}"; FAILS=$((FAILS+1)); }
info() { printf '  INFO  %s\n' "$1"; }
has_engine() { case ",${FC_SEARCH_ENGINES:-google,bing}," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }
FREE1=$(echo "${FC_SEARCH_ENGINES:-google,bing}" | cut -d, -f1)
# the language and depth checks prefer Bing: anonymous Google returns too few results for a depth check
has_engine bing && FREE1=bing
# Addresses containers must not reach: the resolver's web page, this server's own LAN address, the internal gateway
# address of the llm network, plus FC_BLOCK_TEST_TARGETS (URLs are fetched, host:port pairs are connected to).
_n=${FC_LLM_SUBNET:-172.30.2.0/24}; _n=${_n%/*}; LLM_GW=${_n%.*}.1
URL_TARGETS="http://$FC_DNS https://$FC_LAN_IP http://$LLM_GW:80"
SOCK_TARGETS=""
for t in ${FC_BLOCK_TEST_TARGETS:-}; do
  case "$t" in http://*|https://*) URL_TARGETS="$URL_TARGETS $t" ;; *) SOCK_TARGETS="$SOCK_TARGETS $t" ;; esac
done
TS_IP=$(command -v tailscale >/dev/null 2>&1 && tailscale ip -4 2>/dev/null | head -1 || true)
[ -n "$TS_IP" ] && SOCK_TARGETS="$SOCK_TARGETS $TS_IP:443"
nip() { echo "$1" | tr . -; }

c() { curl -sS --max-time 120 --cacert "$CA" --resolve "$HOST:443:$IP" -H 'X-Agent: smoke-test' "$@"; }
code() { c -o /dev/null -w '%{http_code}' "$@"; }
api() { c -H "Authorization: Bearer $KEY" -H 'content-type: application/json' "$@"; }
pw() { docker compose exec -T playwright-service node -e "$1" 2>&1; }

echo "== auth"
[ "$(code "$BASE/v2/scrape" -X POST -d '{}')" = 401 ] && pass "no key -> 401" || fail "no key -> 401"
[ "$(code "$BASE/v2/scrape" -X POST -H 'Authorization: Bearer fc-wrong' -d '{}')" = 401 ] && pass "wrong key -> 401" || fail "wrong key -> 401"
[ "$(code -H "Authorization: Bearer $KEY" "$BASE/admin/x/queues")" = 404 ] && pass "/admin blocked" || fail "/admin blocked"

echo "== scrape"
R=$(api "$BASE/v2/scrape" -d '{"url":"https://example.com","formats":["markdown"],"maxAge":0}')
echo "$R" | jq -e '.success == true and (.data.markdown | test("documentation examples"))' >/dev/null && pass "scrape example.com" || fail "scrape example.com" "$(echo "$R" | head -c 300)"

echo "== JavaScript rendering"
R=$(api "$BASE/v2/scrape" -d '{"url":"https://quotes.toscrape.com/js/","formats":["markdown"],"maxAge":0}')
echo "$R" | jq -r '.data.markdown // ""' | sed '/<script/,/<\/script>/d' | grep -q "Albert Einstein" && pass "JS page rendered" || fail "JS page rendered" "$(echo "$R" | head -c 300)"

echo "== markdown converter"
# The JavaScript converter never finishes on huge tables and freezes the API; the Go one must be in use.
# Runs Firecrawl's own parseMarkdown on a 20,000-row table, killed after 20 s if it falls back to JavaScript.
R=$(docker compose exec -T -w /app api timeout 20 node - 2>&1 <<'JS'
const { parseMarkdown } = require("./dist/src/lib/html-to-markdown");
const rows = Array.from({ length: 20000 }, (_, i) => `<tr><td>r${i}</td><td><a href="/x${i}">x</a></td></tr>`).join("");
const t = Date.now();
parseMarkdown(`<table><tr><th>a</th><th>b</th></tr>${rows}</table>`).then((m) => {
  console.log(`GOMD ${m.includes("r19999") ? "ok" : "bad"} ${Date.now() - t}`);
  process.exit(0);
});
JS
)
if [ "$(docker compose exec -T api printenv USE_GO_MARKDOWN_PARSER 2>/dev/null)" != true ]; then
  fail "Go markdown converter in use" "USE_GO_MARKDOWN_PARSER is not true in the api container"
elif ! echo "$R" | grep -qE '^GOMD ok [0-9]+$' || [ "$(echo "$R" | sed -nE 's/^GOMD ok ([0-9]+)$/\1/p')" -ge 10000 ]; then
  fail "Go markdown converter in use" "20,000-row table: $(echo "$R" | tail -3 | head -c 300)"
elif docker logs --since "$(docker inspect -f '{{.State.StartedAt}}' "$(docker compose ps -q api)")" "$(docker compose ps -q api)" 2>&1 \
    | grep -qE "Tried to use Go parser|Error converting HTML to Markdown with Go parser"; then
  fail "Go markdown converter in use" "Go parser warnings in the api log"
else
  pass "Go markdown converter in use ($(echo "$R" | sed -nE 's/^GOMD ok ([0-9]+)$/\1/p') ms for 20,000 rows)"
fi

echo "== map"
R=$(api "$BASE/v2/map" -d '{"url":"https://firecrawl.dev","limit":50}')
N=$(echo "$R" | jq '.links | length' 2>/dev/null || echo 0)
[ "${N:-0}" -ge 10 ] && pass "map firecrawl.dev ($N links)" || fail "map firecrawl.dev ($N links)" "$(echo "$R" | head -c 300)"

echo "== crawl"
ID=$(api "$BASE/v2/crawl" -d '{"url":"https://books.toscrape.com","limit":3}' | jq -r '.id // empty')
ST=none; NP=0
if [ -n "$ID" ]; then
  for _ in $(seq 1 60); do
    R=$(api "$BASE/v2/crawl/$ID"); ST=$(echo "$R" | jq -r '.status'); NP=$(echo "$R" | jq '.data | length')
    [ "$ST" = completed ] || [ "$ST" = failed ] && break; sleep 3
  done
fi
[ "$ST" = completed ] && [ "$NP" -ge 3 ] && pass "crawl books.toscrape.com ($NP pages)" || fail "crawl ($ST, $NP pages, id=$ID)"

echo "== egress firewall"
for u in "http://$(nip "$FC_DNS").nip.io" "https://$(nip "$FC_LAN_IP").nip.io"; do
  R=$(api "$BASE/v2/scrape" -d "{\"url\":\"$u\",\"formats\":[\"rawHtml\"],\"timeout\":30000}")
  echo "$R" | jq -e '.success == true' >/dev/null && fail "API scrape of $u blocked" "$(echo "$R" | head -c 200)" || pass "API scrape of $u blocked"
done
for t in $URL_TARGETS; do
  O=$(pw "fetch('$t',{signal:AbortSignal.timeout(5000)}).then(r=>console.log('REACHED',r.status)).catch(e=>console.log('BLOCKED',e.cause?.code||e.name))")
  echo "$O" | grep -q BLOCKED && pass "browser container cannot reach $t" || fail "browser container cannot reach $t" "$O"
done
O=$(pw "fetch('https://example.com',{signal:AbortSignal.timeout(10000)}).then(r=>console.log('REACHED',r.status)).catch(e=>console.log('BLOCKED',e.cause?.code||e.name))")
echo "$O" | grep -q "REACHED 200" && pass "browser container reaches the internet" || fail "browser container reaches the internet" "$O"

echo "== tailscale and other blocked addresses"
sb() { docker compose exec -T stealth-browser python -c "$1" 2>&1; }
if [ -z "$TS_IP" ]; then info "Tailscale not installed or not joined; skipped"; else
  # The server keeps its own DNS (--accept-dns=false), so the name is pointed at its own tailnet IP here.
  TS_NAME=$(tailscale status --json 2>/dev/null | jq -r '.Self.DNSName // empty' | sed 's/\.$//')
  [ "$(curl -s -m 20 -o /dev/null -w '%{http_code}' --resolve "$TS_NAME:443:$TS_IP" "https://$TS_NAME/healthz")" = 200 ] && pass "https://$TS_NAME answers with a valid certificate" || fail "tailnet HTTPS route" "https://$TS_NAME/healthz"
  [ "$(tailscale debug prefs 2>/dev/null | jq -r .NetfilterMode)" = 1 ] && pass "tailscale netfilter is nodivert (our firewall decides)" || fail "tailscale netfilter mode" "$(tailscale debug prefs | jq -c .NetfilterMode)"
fi
for t in $SOCK_TARGETS; do
  O=$(sb "import socket
s=socket.socket(); s.settimeout(4)
try: s.connect(('${t%:*}', ${t#*:})); print('REACHED')
except Exception as e: print('BLOCKED', type(e).__name__)")
  echo "$O" | grep -q BLOCKED && pass "stealth-browser cannot reach $t" || fail "stealth-browser cannot reach $t" "$O"
done

echo "== stealth browser"
SB=$(docker compose ps -q stealth-browser)
[ "$(docker inspect -f '{{.State.Health.Status}}' "$SB" 2>/dev/null)" = healthy ] && pass "stealth-browser healthy" || fail "stealth-browser healthy"
docker compose exec -T api printenv PLAYWRIGHT_MICROSERVICE_URL | grep -q stealth-browser && pass "API uses stealth-browser" || fail "API uses stealth-browser"
sb() { docker compose exec -T stealth-browser python -c "$1" 2>&1; }
for t in $URL_TARGETS; do
  O=$(sb "import urllib.request,ssl
try:
    urllib.request.urlopen('$t',timeout=5,context=ssl._create_unverified_context()); print('REACHED')
except urllib.error.HTTPError as e: print('REACHED',e.code)
except Exception as e: print('BLOCKED',type(e).__name__)")
  echo "$O" | grep -q BLOCKED && pass "stealth-browser container cannot reach $t" || fail "stealth-browser container cannot reach $t" "$O"
done
O=$(sb "import socket
try: print('RESOLVED',socket.gethostbyname('gateway'))
except Exception: print('NORESOLVE')")
echo "$O" | grep -q NORESOLVE && pass "stealth-browser cannot resolve gateway" || fail "stealth-browser cannot resolve gateway" "$O"
O=$(docker compose logs stealth-browser --since 10m --no-log-prefix 2>/dev/null | grep -c '"domain":"quotes.toscrape.com"')
[ "${O:-0}" -ge 1 ] && pass "JS scrape went through stealth-browser" || fail "JS scrape went through stealth-browser"

echo "== front door"
R=$(api "$BASE/v2/scrape" -d '{"url":"https://example.com","formats":["markdown"],"foo":1,"proxy":"stealth","maxAge":0}')
echo "$R" | jq -e '.success == true and (.frontdoor.warnings | length) >= 2' >/dev/null && pass "unknown field + stealth proxy cleaned up" || fail "unknown field + stealth proxy cleaned up" "$(echo "$R" | head -c 300)"
R=$(api "$BASE/v2/scrape" -d '{"url":"https://no-such-host-fc-smoke.invalid/","formats":["markdown"]}')
[ "$(echo "$R" | jq -r .failureReason)" = dns ] && pass "failureReason dns" || fail "failureReason dns" "$(echo "$R" | head -c 200)"
R=$(api "$BASE/v2/scrape" -d '{"url":"https://httpbin.org/status/404","formats":["markdown"],"maxAge":0}')
[ "$(echo "$R" | jq -r .failureReason)" = not_found ] && pass "failureReason not_found" || fail "failureReason not_found" "$(echo "$R" | head -c 200)"
H1=$(c -o /dev/null -D - -H "Authorization: Bearer $KEY" -H 'content-type: application/json' "$BASE/v2/scrape" -d '{"url":"https://example.org","formats":["markdown"]}' | tr -d '\r' | grep -i '^x-frontdoor-cache' | awk '{print $2}')
H2=$(c -o /dev/null -D - -H "Authorization: Bearer $KEY" -H 'content-type: application/json' "$BASE/v2/scrape" -d '{"url":"https://example.org","formats":["markdown"]}' | tr -d '\r' | grep -i '^x-frontdoor-cache' | awk '{print $2}')
H3=$(c -o /dev/null -D - -H "Authorization: Bearer $KEY" -H 'content-type: application/json' "$BASE/v2/scrape" -d '{"url":"https://example.org","formats":["markdown"],"maxAge":0}' | tr -d '\r' | grep -i '^x-frontdoor-cache' | awk '{print $2}')
[ "$H2" = HIT ] && [ "$H3" = MISS ] && pass "cache HIT on repeat, MISS with maxAge 0 ($H1/$H2/$H3)" || fail "cache ($H1/$H2/$H3)"
R=$(api -H 'X-Max-Chars: 1000' "$BASE/v2/scrape" -d '{"url":"https://en.wikipedia.org/wiki/Web_scraping","formats":["markdown"],"maxAge":0}')
echo "$R" | jq -e '.data.truncated == true and (.data.markdown | length) <= 1000' >/dev/null && pass "output cap truncates" || fail "output cap truncates" "$(echo "$R" | jq -c '{s:.success,t:.data.truncated,l:(.data.markdown|length),r:.failureReason}')"
R=$(api "$BASE/v2/map" -d '{"url":"https://quotes.toscrape.com","limit":100}')
N=$(echo "$R" | jq '.links | length'); FB=$(echo "$R" | jq -r '.frontdoor.fallback // "none"')
[ "${N:-0}" -ge 5 ] && [ "$FB" = link_crawl ] && pass "map fallback ($N links)" || fail "map fallback ($N links, $FB)"
[ "$(code -H "Authorization: Bearer $KEY" "$BASE/stats")" = 200 ] && pass "/stats with key" || fail "/stats with key"
B=$(printf '%s:%s' "$CLIENT" "$KEY" | base64 -w0)
[ "$(code -H "Authorization: Basic $B" "$BASE/status")" = 200 ] && pass "/status with Basic auth" || fail "/status with Basic auth"
[ "$(code "$BASE/status")" = 200 ] && [ "$(code "$BASE/stats")" = 200 ] && [ "$(code "$BASE/v2/models")" = 200 ] && pass "/stats, /status and /v2/models answer without a key (read-only)" || fail "read-only status without a key"
[ "$(code "$BASE/v2/scrape" -X POST -H 'content-type: application/json' -d '{"url":"https://example.com"}')" = 401 ] && [ "$(code "$BASE/v2/search" -X POST -H 'content-type: application/json' -d '{"query":"x"}')" = 401 ] && pass "scrape and search still need a key" || fail "scrape and search still need a key"
O=$(pw "require('dns').lookup('frontdoor',(e,a)=>console.log(e?'NORESOLVE':'RESOLVED '+a))")
echo "$O" | grep -q NORESOLVE && pass "browser container cannot resolve frontdoor" || fail "browser container cannot resolve frontdoor" "$O"
O=$(sb "import socket
try: print('RESOLVED',socket.gethostbyname('frontdoor'))
except Exception: print('NORESOLVE')")
echo "$O" | grep -q NORESOLVE && pass "stealth-browser cannot resolve frontdoor" || fail "stealth-browser cannot resolve frontdoor" "$O"

echo "== search"
paid_rows() { docker compose exec -T frontdoor python -c "import sqlite3; print(sqlite3.connect('/data/frontdoor.db').execute('SELECT COUNT(*) FROM paid_usage').fetchone()[0])" 2>&1; }
P0=$(paid_rows)
R=$(api "$BASE/v2/search" -d '{"query":"firecrawl web scraping api","limit":10,"maxAge":0}')
P1=$(paid_rows)
echo "$R" | jq -e '.frontdoor.paid == null' >/dev/null && [ "$P0" = "$P1" ] && pass "default search uses no paid engine" || fail "default search uses no paid engine" "paid rows $P0 -> $P1, $(echo "$R" | jq -c .frontdoor.paid)"
[ "$(echo "$R" | jq -r .frontdoor.language)" = "en (international)" ] && pass "default search is international" || fail "default search is international" "$(echo "$R" | jq -r .frontdoor.language)"
for e in google bing; do has_engine $e || continue; info "engine $e: $(echo "$R" | jq -r ".frontdoor.engines.$e // \"missing\"") ($(echo "$R" | jq -r ".frontdoor.counts.$e // 0") results)"; done
if has_engine google; then
  info "Google session: $(echo "$R" | jq -r '.frontdoor.google.session // "missing"'), unresolved $(echo "$R" | jq -r '.frontdoor.google.unresolved // "?"')"
  if docker compose exec -T stealth-browser test -f /state/google-session.json 2>/dev/null; then GMIN=5; else GMIN=1; fi
  # anonymous mode resolves Google's /goto links one by one, within a time budget, so it returns fewer results
  [ "$(echo "$R" | jq -r '.frontdoor.counts.google // 0')" -ge $GMIN ] && pass "Google results parsed ($(echo "$R" | jq -r '.frontdoor.counts.google // 0'))" || fail "Google results parsed" "$(echo "$R" | jq -c .frontdoor.engines)"
  if [ $GMIN = 5 ]; then
    echo "$R" | jq -e '.frontdoor.google.session == "signed_in" and .frontdoor.google.unresolved == 0' >/dev/null && pass "Google session signed in, every result has its real URL" || fail "Google session signed in" "$(echo "$R" | jq -c .frontdoor.google) (fix: sudo fcl google-signin)"
    M1=$(docker compose exec -T stealth-browser stat -c %Y /state/google-session.json 2>/dev/null || echo none)
    R2=$(api "$BASE/v2/scrape" -d '{"url":"https://myaccount.google.com/","formats":["markdown"],"maxAge":0}')
    M2=$(docker compose exec -T stealth-browser stat -c %Y /state/google-session.json 2>/dev/null || echo none)
    echo "$R2" | jq -e '.data.markdown | test("Sign in to your Google Account")' >/dev/null && [ "$M1" = "$M2" ] && pass "other Google pages are scraped signed out (session file untouched)" || fail "other Google pages are scraped signed out" "session mtime $M1 -> $M2: $(echo "$R2" | jq -r '.data.markdown // .error' | head -c 150)"
  else
    info "Google is in anonymous mode (no signed-in session); sudo fcl google-signin switches to signed in"
  fi
fi
if has_engine bing; then
  [ "$(echo "$R" | jq -r '.frontdoor.counts.bing // 0')" -ge 5 ] && pass "Bing results parsed" || fail "Bing results parsed" "$(echo "$R" | jq -c .frontdoor.engines)"
fi
echo "$R" | jq -e '[.data.web[].url | select(test("bing.com/ck/|google.com/goto"))] | length == 0' >/dev/null && pass "no redirect links in results" || fail "no redirect links in results"
if has_engine google && has_engine bing; then
  echo "$R" | jq -e '([.data.web[] | select((.engines|length) == 2)] | length) >= 1 and (.data.web[0].engines | length) >= 1' >/dev/null && pass "merged results with engine provenance" || fail "merged results with engine provenance" "$(echo "$R" | jq -c '[.data.web[]?.engines | length]')"
fi
R=$(api "$BASE/v2/search" -d '{"query":"Wärmepumpe Förderung","lang":"de","country":"de","limit":5,"maxAge":0,"engines":["'"$FREE1"'"]}')
[ "$(echo "$R" | jq -r .frontdoor.language)" = de-DE ] && [ "$(echo "$R" | jq '.data.web | length')" -ge 1 ] && pass "lang/country de-DE ($FREE1)" || fail "lang/country de-DE" "$(echo "$R" | jq -c .frontdoor)"
R=$(api "$BASE/v2/search" -d '{"query":"electricity price cap","country":"gb","limit":5,"engines":["'"$FREE1"'"]}')
[ "$(echo "$R" | jq -r .frontdoor.language)" = en-GB ] && [ "$(echo "$R" | jq '.data.web | length')" -ge 1 ] && pass "country gb gives en-GB ($FREE1)" || fail "country gb gives en-GB" "$(echo "$R" | jq -c .frontdoor)"
R=$(api "$BASE/v2/search" -d '{"query":"history of the bicycle","depth":2,"limit":40,"maxAge":0,"engines":["'"$FREE1"'"]}')
N=$(echo "$R" | jq '.data.web | length'); [ "${N:-0}" -gt 10 ] && pass "depth 2 returns more than 10 ($N)" || fail "depth 2 returns more than 10 ($N)" "$(echo "$R" | jq -c .frontdoor)"
R=$(api "$BASE/v2/search" -d '{"query":"example domain iana","limit":3,"maxAge":0,"engines":["'"$FREE1"'"],"scrapeOptions":{"formats":["markdown"]}}')
echo "$R" | jq -e '[.data.web[] | select((.markdown // "") | length > 100)] | length >= 1' >/dev/null && pass "search with scrapeOptions returns markdown" || fail "search with scrapeOptions" "$(echo "$R" | jq -c '[.data.web[]? | {u:.url,f:.failureReason}]' | head -c 300)"
R=$(api "$BASE/v2/search" -d '{"query":"history of the bicycle","limit":3,"engines":["'"$FREE1"'","nosuch"]}')
echo "$R" | jq -e '.frontdoor.warnings | index("unknown engine '"'"'nosuch'"'"' ignored")' >/dev/null && pass "unknown engine gives a warning" || fail "unknown engine gives a warning" "$(echo "$R" | jq -c .frontdoor.warnings)"
if has_engine bing; then
  R=$(api "$BASE/v2/search" -d '{"query":"red squirrel","sources":["images"],"limit":20,"maxAge":0}')
  echo "$R" | jq -e '(.data.web == null) and (.data.images | length) >= 10 and all(.data.images[]; (.imageUrl | test("^https?://")) and (.url | test("^https?://")) and (.imageWidth | type) == "number" and (.imageHeight | type) == "number")' >/dev/null \
    && pass "image search (Bing): $(echo "$R" | jq '.data.images | length') images with full-size URL, size and page" || fail "image search (Bing)" "$(echo "$R" | jq -c '{f: .frontdoor.images, w: .frontdoor.warnings, e: .error}' | head -c 300)"
  # a query Bing's UK image market answered with unrelated images (12 Dec 2026): most titles must match
  R=$(api "$BASE/v2/search" -d '{"query":"Elden Ring Nightreign cover art","sources":["images"],"limit":5}')
  echo "$R" | jq -e '[.data.images[]? | select(.title | test("elden|nightreign"; "i"))] | length >= 3' >/dev/null && pass "image search results match the query" || fail "image search results match the query" "$(echo "$R" | jq -c '[.data.images[]?.title]' | head -c 300)"
  R=$(api "$BASE/v2/search" -d '{"query":"red squirrel","sources":["web","images"],"limit":5,"engines":["bing"]}')
  echo "$R" | jq -e '(.data.web | length) >= 1 and (.data.images | length) >= 1' >/dev/null && pass "web and image search together" || fail "web and image search together" "$(echo "$R" | jq -c '{n: (.data | map_values(length)), w: .frontdoor.warnings}' | head -c 300)"
fi

echo "== paid search (fixed queries, cached for a day, so repeat runs cost nothing)"
PAID=""
for e in parallel:PARALLEL_SEARCH_API_KEY exa:EXA_API_KEY tavily:TAVILY_API_KEY; do
  grep -Eq "^${e#*:}=.+" secrets/search_keys.env 2>/dev/null && PAID="$PAID ${e%%:*}"
done
[ -z "$PAID" ] && info "no paid engine keys in secrets/search_keys.env; skipped"
NPAID=$(echo $PAID | wc -w); NFREE=$(echo "${FC_SEARCH_ENGINES:-google,bing}" | tr , '\n' | grep -c .)
for e in $PAID; do
  R=$(api "$BASE/v2/search" -d "{\"query\":\"firecrawl web scraping api\",\"limit\":10,\"engines\":[\"$e\"]}")
  N=$(echo "$R" | jq -r ".frontdoor.counts.$e // 0")
  echo "$R" | jq -e --arg e "$e" '(.data.web | length) >= 5 and all(.data.web[]; (.url | test("^https?://")) and .engines[0].engine == $e) and (.frontdoor.paid[$e] != null)' >/dev/null \
    && pass "paid engine $e ($N results, month \$$(echo "$R" | jq -r ".frontdoor.paid.$e.month_usd") of \$$(echo "$R" | jq -r ".frontdoor.paid.$e.cap_usd"))" \
    || fail "paid engine $e" "$(echo "$R" | jq -c '{e: .frontdoor.engines, err: .error}' | head -c 300)"
done
if [ "$NPAID" -gt 0 ]; then
  R=$(api "$BASE/v2/search" -d '{"query":"bicycle repair shops in london","limit":25,"engines":["all"]}')
  echo "$R" | jq -e --argjson n "$((NFREE + NPAID - 1))" --argjson p "$NPAID" '([.data.web[].engines[].engine] | unique | length) >= $n and (.frontdoor.paid | keys | length) == $p' >/dev/null \
    && pass "engines [all]: results from $(echo "$R" | jq -r '[.data.web[].engines[].engine] | unique | join(", ")')" \
    || fail "engines [all]" "$(echo "$R" | jq -c '{e: .frontdoor.engines, p: .frontdoor.paid}' | head -c 300)"
fi

echo "== identity (language, mobile, user agent)"
ua_of() { echo "$1" | jq -r '.data.rawHtml // ""' | grep -o '"User-Agent": "[^"]*"' | head -1 | cut -d'"' -f4; }
al_of() { echo "$1" | jq -r '.data.rawHtml // ""' | grep -o '"Accept-Language": "[^"]*"' | head -1 | cut -d'"' -f4; }
R=$(api "$BASE/v2/scrape" -d '{"url":"https://httpbin.org/headers","formats":["rawHtml"],"maxAge":0}')
DUA=$(ua_of "$R")
FM=$(docker compose exec -T frontdoor printenv FIREFOX_MAJOR); CM=$(docker compose exec -T frontdoor printenv CHROME_MAJOR)
echo "$DUA" | grep -q "Firefox/$FM.0" && pass "FIREFOX_MAJOR $FM matches the browser" || fail "FIREFOX_MAJOR matches the browser" "front door $FM, browser sends: $DUA"
CV=$(docker compose exec -T stealth-browser sh -c '$(ls -d /opt/cache/ms-playwright/chromium-*/chrome-linux*/chrome | head -1) --version' 2>/dev/null | grep -o '[0-9]*\.' | head -1 | tr -d .)
[ "$CV" = "$CM" ] && pass "CHROME_MAJOR $CM matches the browser's Chromium" || fail "CHROME_MAJOR matches Chromium" "front door $CM, Chromium $CV"
[ -z "$(echo "$R" | jq -r '.frontdoor.identity // empty')" ] && pass "default scrape has no identity" || fail "default scrape has no identity" "$(echo "$R" | jq -c .frontdoor.identity)"
for id in windows-firefox mac-firefox linux-firefox mobile iphone pixel googlebot googlebot-mobile bingbot; do
  R=$(api "$BASE/v2/scrape" -d "{\"url\":\"https://httpbin.org/headers\",\"formats\":[\"rawHtml\"],\"maxAge\":0,\"identity\":\"$id\"}")
  WANT=$(echo "$R" | jq -r '.frontdoor.identity.user_agent // "none"'); GOT=$(ua_of "$R")
  [ -n "$GOT" ] && [ "$GOT" = "$WANT" ] && pass "identity $id sends its user agent" || fail "identity $id" "want '$WANT' got '$GOT'"
done
R=$(api "$BASE/v2/scrape" -d '{"url":"https://httpbin.org/headers","formats":["rawHtml"],"maxAge":0,"location":{"country":"de"}}')
[ "$(al_of "$R")" = "de-DE,de;q=0.9,en;q=0.8" ] && pass "location de -> Accept-Language de-DE" || fail "location de -> Accept-Language" "$(al_of "$R")"
CU="https://example.com/?smoke-identity-$(date +%s)"  # a fresh URL each run, so the first copy is never cached
api "$BASE/v2/scrape" -d "{\"url\":\"$CU\",\"formats\":[\"markdown\"]}" >/dev/null
R1=$(api "$BASE/v2/scrape" -d "{\"url\":\"$CU\",\"formats\":[\"markdown\"],\"location\":{\"country\":\"fr\"}}")
R2=$(api "$BASE/v2/scrape" -d "{\"url\":\"$CU\",\"formats\":[\"markdown\"],\"location\":{\"country\":\"fr\"}}")
[ "$(echo "$R1" | jq -r .frontdoor.cached)/$(echo "$R2" | jq -r .frontdoor.cached)" = "false/true" ] && pass "another identity is cached separately" || fail "identity cache" "$(echo "$R1" | jq -r .frontdoor.cached)/$(echo "$R2" | jq -r .frontdoor.cached)"

echo "== MCP"
mcp() { c -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -H 'MCP-Protocol-Version: 2025-06-18' "$BASE/mcp" -d "$1" | sed -n 's/^data: //p;/^{/p' | head -1; }
[ "$(code -X POST "$BASE/mcp" -d '{}')" = 401 ] && pass "/mcp without key -> 401" || fail "/mcp without key -> 401"
R=$(mcp '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}')
echo "$R" | jq -e '.result.instructions | test("failureReason")' >/dev/null && pass "MCP initialize with local instructions" || fail "MCP initialize" "$(echo "$R" | head -c 200)"
R=$(mcp '{"jsonrpc":"2.0","id":2,"method":"tools/list"}')
WANT_TOOLS='["firecrawl_check_crawl_status","firecrawl_crawl","firecrawl_map","firecrawl_scrape","firecrawl_search"]'
[ -r config/models.json ] && WANT_TOOLS=$(echo "$WANT_TOOLS" | jq -c --argjson c "$(jq '[.models[]?.kind] | index("systemone") != null' config/models.json)" '. + ["firecrawl_ask","firecrawl_extract","firecrawl_models"] + (if $c then ["firecrawl_classify"] else [] end) | sort')
[ "$(echo "$R" | jq -c '[.result.tools[].name] | sort')" = "$WANT_TOOLS" ] && pass "MCP tools/list = $(echo "$WANT_TOOLS" | jq length) tools (local and AI)" || fail "MCP tools/list" "$(echo "$R" | jq -c '[.result.tools[]?.name]')"
WANT=$(printf '%s\n' all ${PAID} | jq -R . | jq -sc .)
echo "$R" | jq -e --argjson w "$WANT" '.result.tools[] | select(.name == "firecrawl_search") | .inputSchema.properties.engines.items.enum as $e | all($w[]; . as $x | $e | index($x))' >/dev/null && pass "MCP search lists 'all' and the paid engines with keys" || fail "MCP search engines enum"
echo "$R" | jq -e '.result.tools[] | select(.name == "firecrawl_scrape") | .inputSchema.properties.identity.enum | index("googlebot") and index("iphone")' >/dev/null && pass "MCP scrape lists the identities" || fail "MCP scrape identity enum"
R=$(mcp '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"firecrawl_search","arguments":{"query":"firecrawl web scraping","limit":5,"engines":["'"$FREE1"'"]}}}')
echo "$R" | jq -e '(.result.content[0].text | test("firecrawl")) and (.result.isError != true)' >/dev/null && pass "MCP search" || fail "MCP search" "$(echo "$R" | head -c 200)"
if has_engine bing; then
  R=$(mcp '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"firecrawl_search","arguments":{"query":"red squirrel","sources":["images"],"limit":5}}}')
  echo "$R" | jq -e '(.result.content[0].text | fromjson | (.images | length) >= 1 and (.images[0].imageUrl | test("^https?://")))' >/dev/null && pass "MCP image search" || fail "MCP image search" "$(echo "$R" | head -c 300)"
fi
R=$(mcp '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"firecrawl_scrape","arguments":{"url":"https://httpbin.org/headers","formats":["rawHtml"],"maxAge":0,"identity":"bingbot"}}}')
echo "$R" | jq -e '(.result.content[0].text | test("bingbot/2.0")) and (.result.isError != true)' >/dev/null && pass "MCP scrape with identity" || fail "MCP scrape with identity" "$(echo "$R" | head -c 200)"
R=$(mcp '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"firecrawl_scrape","arguments":{"url":"https://example.com","formats":["markdown"],"maxAge":0}}}')
echo "$R" | jq -e '(.result.content[0].text | test("documentation examples")) and (.result.isError != true)' >/dev/null && pass "MCP scrape" || fail "MCP scrape" "$(echo "$R" | head -c 200)"
R=$(mcp '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"firecrawl_agent","arguments":{"prompt":"x"}}}')
echo "$R" | jq -e '.error.code == -32601' >/dev/null && pass "MCP cloud-only tool refused" || fail "MCP cloud-only tool refused" "$(echo "$R" | head -c 200)"
[ "$(code -H 'Authorization: Bearer fc-mcp-0000000000000000' "$BASE/v2/scrape" -X POST -d '{}')" = 401 ] && pass "fc-mcp token not accepted at the gateway" || fail "fc-mcp token not accepted at the gateway"
O=$(pw "require('dns').lookup('firecrawl-mcp',(e,a)=>console.log(e?'NORESOLVE':'RESOLVED '+a))")
echo "$O" | grep -q NORESOLVE && pass "browser container cannot resolve firecrawl-mcp" || fail "browser container cannot resolve firecrawl-mcp" "$O"
O=$(sb "import socket
try: print('RESOLVED',socket.gethostbyname('firecrawl-mcp'))
except Exception: print('NORESOLVE')")
echo "$O" | grep -q NORESOLVE && pass "stealth-browser cannot resolve firecrawl-mcp" || fail "stealth-browser cannot resolve firecrawl-mcp" "$O"

echo "== language models"
if [ ! -r config/models.json ]; then info "no config/models.json; AI features off; skipped"; else
  R=$(api "$BASE/v2/models")
  NUP=$(echo "$R" | jq '[.data[] | select(.up and .kind == "chat")] | length')
  for n in $(echo "$R" | jq -r '.data[].name'); do
    M=$(echo "$R" | jq -c --arg n "$n" '.data[] | select(.name == $n)')
    if [ "$(echo "$M" | jq -r .up)" = true ]; then pass "model $n up, serving $(echo "$M" | jq -r .served)"
    else info "model $n is down: $(echo "$M" | jq -r .error)"; fi
  done
  [ "${NUP:-0}" -ge 1 ] && pass "at least one chat model up ($NUP)" || fail "at least one chat model up" "$(echo "$R" | jq -c '[.data[] | {name, up, error}]')"
  # firewall: only the front door reaches the model ports; nothing reaches other ports on those machines
  for hp in $(python3 -I -c '
import ipaddress, json, sys
from urllib.parse import urlparse
seen = []
for m in (json.load(open("config/models.json")).get("models") or {}).values():
    u = urlparse(m.get("url", ""))
    try: ip = ipaddress.ip_address(u.hostname or "")
    except ValueError: continue
    hp = f"{ip}:{u.port or 80}"
    if (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) and hp not in seen: seen.append(hp)
print(" ".join(seen))'); do
    h=${hp%:*}; p=${hp#*:}
    probe="import socket
s=socket.socket(); s.settimeout(4)
try: s.connect(('$h', PORT)); print('REACHED')
except Exception as e: print('BLOCKED', type(e).__name__)"
    O=$(docker compose exec -T frontdoor python -c "${probe/PORT/$p}" 2>&1)
    echo "$O" | grep -q REACHED && pass "front door reaches the model at $hp" || info "front door cannot reach $hp ($O): is that machine up?"
    O=$(docker compose exec -T api node -e "const s=require('net').connect({host:'$h',port:$p,timeout:4000},()=>{console.log('REACHED');process.exit(0)});s.on('error',e=>{console.log('BLOCKED',e.code);process.exit(0)});s.on('timeout',()=>{console.log('BLOCKED timeout');process.exit(0)})" 2>&1)
    echo "$O" | grep -q BLOCKED && pass "API container cannot reach the model at $hp" || fail "API container cannot reach $hp" "$O"
    O=$(sb "${probe/PORT/$p}")
    echo "$O" | grep -q BLOCKED && pass "stealth-browser cannot reach the model at $hp" || fail "stealth-browser cannot reach $hp" "$O"
    O=$(docker compose exec -T frontdoor python -c "${probe/PORT/22}" 2>&1)
    echo "$O" | grep -q BLOCKED && pass "front door cannot reach $h:22" || fail "front door cannot reach $h:22" "$O"
  done
  if [ "${NUP:-0}" -ge 1 ]; then
    SCHEMA='{"type":"object","properties":{"title":{"type":"string"}},"required":["title"]}'
    R=$(api "$BASE/v2/scrape" -d '{"url":"https://example.com","formats":["summary",{"type":"json","schema":'"$SCHEMA"'},{"type":"question","question":"What may this domain be used for?"}]}')
    echo "$R" | jq -e '(.data.summary | length) > 20 and (.data.json.title | test("Example"; "i")) and (.data.answer | length) > 5 and (.data.markdown == null) and .failureReason == null' >/dev/null \
      && pass "AI formats on a scrape: summary, json, answer ($(echo "$R" | jq -r '[.frontdoor.llm[] | "\(.model) \(.seconds)s"] | join(", ")'))" \
      || fail "AI formats on a scrape" "$(echo "$R" | jq -c '{d: (.data | del(.metadata)), fr: .failureReason, l: .frontdoor.llm, w: .frontdoor.warnings}' | head -c 500)"
    for n in $(jq -r '.auto[]?' config/models.json); do
      UP=$(api "$BASE/v2/models" | jq -r --arg n "$n" '.data[] | select(.name == $n) | .up')
      [ "$UP" = true ] || { info "model $n is down; named-model check skipped"; continue; }
      R=$(api "$BASE/v2/scrape" -d '{"url":"https://example.com","formats":[{"type":"question","question":"What is the page title?"}],"model":"'"$n"'"}')
      [ "$(echo "$R" | jq -r '.frontdoor.llm[0].model')" = "$n" ] && pass "named model $n answers ($(echo "$R" | jq -r '.frontdoor.llm[0].seconds')s)" || fail "named model $n" "$(echo "$R" | jq -c .frontdoor.llm)"
    done
    R=$(api "$BASE/v2/scrape" -d '{"url":"https://example.com","formats":[{"type":"question","question":"Is this page an example placeholder? Answer yes or no and why."}],"think":true}')
    echo "$R" | jq -e '(.data.answer | length) > 2 and .frontdoor.llm[0].think == true' >/dev/null && pass "think: true answers ($(echo "$R" | jq -r '.frontdoor.llm[0] | "\(.model) \(.seconds)s"'))" || fail "think: true" "$(echo "$R" | jq -c '{a: .data.answer, l: .frontdoor.llm}' | head -c 300)"
    ID=$(api "$BASE/v2/extract" -d '{"urls":["https://example.com","https://books.toscrape.com"],"prompt":"For each page give its URL and its main heading.","schema":{"type":"object","properties":{"pages":{"type":"array","items":{"type":"object","properties":{"url":{"type":"string"},"heading":{"type":"string"}}}}}}}' | jq -r '.id // empty')
    ST=none
    for _ in $(seq 1 60); do [ -n "$ID" ] || break; R=$(api "$BASE/v2/extract/$ID"); ST=$(echo "$R" | jq -r .status); [ "$ST" = processing ] || break; sleep 2; done
    echo "$R" | jq -e '.status == "completed" and (.data.pages | length) == 2' >/dev/null && pass "extract over 2 pages ($(echo "$R" | jq -r '.frontdoor.llm | "\(.model) \(.seconds)s"'))" || fail "extract over 2 pages" "$(echo "$R" | jq -c '{s: .status, d: .data, e: .error}' | head -c 300)"
    R=$(api "$BASE/v2/ask" -d '{"url":"https://example.com","question":"What may this domain be used for?"}')
    echo "$R" | jq -e '.data.found == true and .data.verified == true and (.data.quotes | length) >= 1 and (.data.answer | length) > 3' >/dev/null \
      && pass "ask: short answer with a quote checked on the page ($(echo "$R" | jq -r '.frontdoor.llm | "\(.model) \(.seconds)s"'))" || fail "ask (answer found)" "$(echo "$R" | jq -c '{d: .data, w: .frontdoor.warnings}' | head -c 400)"
    R=$(api "$BASE/v2/ask" -d '{"url":"https://example.com","question":"What is the chief executive'"'"'s mobile phone number?"}')
    echo "$R" | jq -e '.data.found == false and (.data.quotes | length) == 0' >/dev/null && pass "ask: says not found when the page doesn't answer" || fail "ask (not on the page)" "$(echo "$R" | jq -c .data | head -c 300)"
    R=$(mcp '{"jsonrpc":"2.0","id":10,"method":"tools/call","params":{"name":"firecrawl_ask","arguments":{"url":"https://books.toscrape.com","question":"What is the price of A Light in the Attic?"}}}')
    echo "$R" | jq -e '(.result.content[0].text | fromjson | .data.verified == true and (.data.answer | test("51.77")))' >/dev/null && pass "MCP firecrawl_ask (price, verified)" || fail "MCP firecrawl_ask" "$(echo "$R" | head -c 300)"
    R=$(mcp '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"firecrawl_extract","arguments":{"urls":["https://example.com"],"prompt":"Give the page title.","schema":'"$SCHEMA"'}}}')
    echo "$R" | jq -e '(.result.content[0].text | fromjson | .data.title | test("Example"; "i")) and (.result.isError != true)' >/dev/null && pass "MCP firecrawl_extract" || fail "MCP firecrawl_extract" "$(echo "$R" | head -c 300)"
    R=$(mcp '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"firecrawl_scrape","arguments":{"url":"https://example.com","formats":["summary"],"model":"auto"}}}')
    echo "$R" | jq -e '(.result.content[0].text | test("summary"; "i")) and (.result.isError != true)' >/dev/null && pass "MCP scrape with the summary format" || fail "MCP scrape summary" "$(echo "$R" | head -c 300)"
  fi
  if [ "$(echo "$(api "$BASE/v2/models")" | jq '[.data[] | select(.up and .kind == "systemone")] | length')" -ge 1 ]; then
    R=$(api "$BASE/v2/classify" -d '{"text":"Our checkout has been down since 9am and customers cannot pay. Please fix this today.","questions":{"team":{"type":"choice","options":{"billing":"payments or invoices","technical":"bugs or outages"}},"outage":{"type":"yes_no","instructions":"Is a service down?"},"urgency":{"type":"score","options":["can wait","this week","today"]}}}')
    echo "$R" | jq -e '.data.answers.team.choice == "technical" and .data.answers.outage.answer == true and .data.answers.urgency.level == "today"' >/dev/null \
      && pass "classify: choice, yes/no and score ($(echo "$R" | jq -r '.frontdoor.llm | "\(.model) \(.seconds)s"'))" || fail "classify" "$(echo "$R" | jq -c '{a: .data.answers, e: .error}' | head -c 400)"
    R=$(mcp '{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"firecrawl_classify","arguments":{"url":"https://books.toscrape.com","questions":{"kind":{"type":"choice","options":["shop","news","blog"]}}}}}')
    echo "$R" | jq -e '(.result.content[0].text | fromjson | .data.answers.kind.choice) == "shop"' >/dev/null && pass "MCP firecrawl_classify on a page" || fail "MCP firecrawl_classify" "$(echo "$R" | head -c 300)"
  else
    info "no classification model up; classify checks skipped"
  fi
fi

echo "== stats and host stats"
R=$(api "$BASE/stats")
echo "$R" | jq -e '.now | (.today | (.requests|type) == "number" and (.ok|type) == "number" and (.cache_hits|type) == "number" and (.median_secs|type) == "number" and (.p95_secs|type) == "number") and (.last_hour | (.requests|type) == "number" and (.median_secs|type) == "number" and (.p95_secs|type) == "number") and (.in_flight|type) == "number"' >/dev/null \
  && pass "/stats now block (today $(echo "$R" | jq -r '.now.today.requests') requests, median $(echo "$R" | jq -r '.now.today.median_secs')s)" || fail "/stats now block" "$(echo "$R" | jq -c .now)"
echo "$R" | jq -e 'has("updates")' >/dev/null && pass "/stats has updates ($(echo "$R" | jq -r '.updates.result // "none run yet"'))" || fail "/stats has updates"
echo "$R" | jq -e '(.paid | length) > 0 and all(.paid[]; (.used_pct | type) == "number" and (.warn | type) == "boolean" and (.by_agent | type) == "object" and all(.by_agent[]; (.searches | type) == "number" and (.usd | type) == "number"))' >/dev/null \
  && pass "/stats paid spend per agent and warn flag ($(echo "$R" | jq -r '[.paid | to_entries[] | "\(.key) \(.value.used_pct)%\(if .value.warn then " WARN" else "" end)"] | join(", ")'))" \
  || fail "/stats paid spend per agent and warn flag" "$(echo "$R" | jq -c '.paid' | head -c 300)"
# the updater itself (a local check: --check would query image registries on every smoke run)
"$ROOT/bin/fcl-update" --help >/dev/null 2>&1 && [ "$("$ROOT/bin/fcl-update" --show-pins | grep -c '^PIN_')" -ge 10 ] && pass "fcl update ready ($(systemctl is-enabled fcl-update.timer 2>/dev/null || echo 'timer not installed'))" || fail "fcl update ready"
if [ -n "${FC_GLANCES_FROM:-}" ]; then
  G="http://$FC_LAN_IP:61208/api/4"
  systemctl is-active --quiet glances && systemctl is-enabled --quiet glances && pass "Glances running and enabled at boot" || fail "Glances service" "$(systemctl is-active glances)"
  curl -s -m 10 "$G/quicklook" | jq -e 'has("cpu") and has("mem")' >/dev/null && pass "Glances quicklook (cpu, mem)" || fail "Glances quicklook"
  curl -s -m 10 "$G/fs" | jq -e 'any(.[]; .mnt_point == "/")' >/dev/null && pass "Glances fs lists /" || fail "Glances fs"
  [ "$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$G/processlist")" != 200 ] && pass "Glances serves no process list" || fail "Glances process list is exposed"
  O=$(sb "import socket
s=socket.socket(); s.settimeout(4)
try: s.connect(('$FC_LAN_IP', 61208)); print('REACHED')
except Exception as e: print('BLOCKED', type(e).__name__)")
  echo "$O" | grep -q BLOCKED && pass "stealth-browser cannot reach Glances" || fail "stealth-browser cannot reach Glances" "$O"
else
  info "Glances not configured (FC_GLANCES_FROM empty); skipped"
fi

echo "== network isolation"
O=$(pw "require('dns').lookup('gateway',(e,a)=>console.log(e?'NORESOLVE':'RESOLVED '+a))")
echo "$O" | grep -q NORESOLVE && pass "browser container cannot resolve gateway" || fail "browser container cannot resolve gateway" "$O"

echo
[ $FAILS -eq 0 ] && echo "ALL CHECKS PASSED" || echo "$FAILS CHECK(S) FAILED"
exit $FAILS
