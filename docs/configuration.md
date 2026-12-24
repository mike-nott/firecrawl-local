# Configuration

All settings live in one file, `config/firecrawl.env`. Start from `config/firecrawl.env.example`.

- **On the server,** the installer copies it to `/opt/firecrawl/config/firecrawl.env`. `fcl`, Docker Compose and the scripts all read that copy.
- **It holds no secrets.** Those are generated on the server:
  - `/opt/firecrawl/.env`: database and queue passwords;
  - `secrets/api_keys.map`: API keys, managed with `fcl key`;
  - `secrets/search_keys.env`: paid search keys;
  - `tls/`: the certificate authority and server certificate.

**After a change:** run `sudo ./install.sh` from your checkout, or `sudo fcl up` if you edited the server's copy. Add `sudo fcl firewall` if you changed an address.

## Required

| Setting | Meaning |
|---|---|
| `FC_LAN_IP` | The server's LAN address. Port 443 (and port 5900 during a Google sign-in) is published on this address only. |
| `FC_LAN_CIDR` | Your LAN. Only these addresses may open connections to the server's published ports and, with hardening, to SSH. |
| `FC_DNS` | The resolver the containers use, normally your router. It is the one private address they may reach, and on port 53 only. |

## Host

| Setting | Default | Meaning |
|---|---|---|
| `FC_HOSTNAME` | `firecrawl` | The machine's hostname, and the name on the server certificate (plus `<name>.lan`). On Tailscale it becomes `<name>.<tailnet>.ts.net`. |
| `FC_ADMIN_USER` | `ubuntu` | The only user SSH allows, with hardening on. Their first API key uses this name. |
| `FC_TZ` | `Europe/London` | The host's time zone, and the default browser's time zone. |
| `FC_WAN_IF` | `eth0` | The network interface facing the LAN. The firewall drops new connections on it that don't come from `FC_LAN_CIDR`. |

## Region

| Setting | Default | Meaning |
|---|---|---|
| `FC_COUNTRY` | `gb` | Where the server's IP address is: the note agents get that sites choosing content by IP will show this country's version. |
| `FC_SEARCH_COUNTRY` | (empty) | Empty: searches are international (English) unless a request passes `country`/`lang`. Set a country (e.g. `gb`) to make it the default. |
| `FC_LANG` | `en-GB` | The browser's default language for scraping. A scrape can ask for another with `location`. Searches don't use it. |

## Search

| Setting | Default | Meaning |
|---|---|---|
| `FC_SEARCH_ENGINES` | `google,bing` | The free engines, run through the server's browser. Leave `google` out to turn Google off completely. |
| `GOOGLE_GAP_S` | `15` | Minimum seconds between Google result pages. Google rate-limits sustained use at about one page every 4 s. |
| `BING_GAP_S` | `2` | The same for Bing. |
| `PAID_CAP_USD` | `50` | The monthly cap, in US dollars, for each paid engine (Parallel, Exa, Tavily), counted at list price. |
| `PAID_CAP_USD_PARALLEL`, `_EXA`, `_TAVILY` | (empty) | A different cap for one engine. |
| `PAID_WARN_PCT` | `80` | The share of a cap, in per cent, at which `/stats` sets `paid.<engine>.warn` to true. |

The paid engines' keys go in `/opt/firecrawl/secrets/search_keys.env` on the server, not here. See [search.md](search.md).

## Sizing

The defaults suit an 8 vCPU / 24 GB VM. For 4 vCPU / 12 GB, use the values in the right-hand column.

| Setting | Default | 4 vCPU / 12 GB | Meaning |
|---|---|---|---|
| `FC_API_CPUS`, `FC_API_MEM` | `4.0`, `8G` | `2.0`, `4G` | Firecrawl API and its workers |
| `FC_API_WORKERS` | `8` | `4` | Workers per queue |
| `FC_CRAWL_CONCURRENCY` | `10` | `5` | Pages a crawl fetches at once |
| `FC_MAX_JOBS` | `5` | `3` | Jobs at once |
| `FC_BROWSER_POOL` | `5` | `3` | Browser sessions the API keeps |
| `FC_BROWSER_CPUS`, `FC_BROWSER_MEM` | `4.0`, `10G` | `2.0`, `5G` | The stealth browser |
| `FC_BROWSER_PAGES` | `5` | `3` | Pages the stealth browser renders at once |
| `FC_BROWSER_RECYCLE` | `100` | `100` | Pages before the stealth browser is replaced by a fresh one (it keeps about 30 MB per page served) |
| `FC_PLAYWRIGHT_CPUS`, `FC_PLAYWRIGHT_MEM` | `1.0`, `2G` | `1.0`, `2G` | The stock fallback browser |

The front door, MCP server and gateway use 1 CPU and 1 GB or less each.

## Docker networks

| Setting | Default | Meaning |
|---|---|---|
| `FC_BACKEND_SUBNET` | `172.30.1.0/24` | API, browsers, queue and database |
| `FC_LLM_SUBNET` | `172.30.2.0/24` | Gateway, front door, MCP server and API |
| `FC_DOCKER_RANGE` | `172.30.0.0/16` | Must contain both of the above. The firewall uses it to recognise this stack's containers. |
| `FC_FRONTDOOR_IP` | `172.30.2.10` | The front door's fixed address. Only it may reach your language models. |
| `FC_LLM_DYNAMIC_RANGE` | `172.30.2.128/25` | Where Docker places the other containers on `llm`. It must not contain `FC_FRONTDOOR_IP`. |

Change these only if they clash with networks you already use. Then run `sudo fcl down`, `sudo ./install.sh`.

## Language models

Optional. Your models go in a second file, `config/models.json` (start from `config/models.json.example`); it is
copied to the server like the main config. See [llm.md](llm.md). After editing the server's copy, run
`sudo fcl models`.

## Smoke test

| Setting | Default | Meaning |
|---|---|---|
| `FC_BLOCK_TEST_TARGETS` | (empty) | Extra addresses that the smoke test checks containers can't reach, separated by spaces. Use URLs (`https://192.0.2.3:8006`) or `host:port` pairs (`192.0.2.20:8080`, or a tailnet address). Good choices are a hypervisor's web page, a NAS, or a machine on your tailnet. |

The smoke test always checks that containers can't reach your DNS resolver's web page, the server's own LAN address,
the internal network gateway, or the server's own Tailscale address.

## Client settings

Computers that use the server keep their settings in `~/.config/firecrawl-local/client.env`. See [mcp.md](mcp.md).
