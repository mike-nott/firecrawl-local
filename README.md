# firecrawl-local

A self-hosted [Firecrawl](https://github.com/firecrawl/firecrawl) for a home or office server, set up to be used by AI
agents over MCP. Pages are fetched from your own connection by a stealth browser. A small front door adds the things
an agent needs to use it well: clear failure reasons, retries, a cache, web search through Google and Bing, optional
paid search engines, and per-request language, mobile and user-agent identities.

It runs on one Ubuntu 24.04 VM with Docker. You install it with one config file and one script. You reach it on your
LAN, or from anywhere over [Tailscale](https://tailscale.com), never from the public internet.

```
AI clients (Claude Code, Claude Desktop, Codex, Cursor...)
  └─ clients/firecrawl-local-mcp  (stdio MCP → HTTPS, key from the Keychain or a key file)
        │ HTTPS 443 + API key: on the LAN (local CA), or over Tailscale (public certificate)
Server (Ubuntu 24.04, Docker)
  gateway (nginx: TLS, API keys)  ── llm network ──  frontdoor (retries, failureReason, cache, search, stats, /mcp)
                                                        ├─ your language models (optional; the front door alone
                                                        │   may reach them: extraction, summaries, classify)
                                                        ├─ firecrawl-mcp (official MCP server, 5 local tools)
                                                        └─ api (Firecrawl v2.11) ── backend network ──
                                                             stealth-browser (Camoufox; Chromium for phone and
                                                             crawler identities) → fallback playwright-service
                                                             redis · rabbitmq · nuq-postgres
  Egress firewall: containers reach the public internet only, never your LAN or tailnet.
```

## What you get

- **Scrape, map and crawl** with Firecrawl's v2 API and MCP tools. The stealth browser (Camoufox) gets through far
  more bot walls than stock Firecrawl: in our benchmark of 250 real pages, most of which had refused a plain fetch, success
  rose from 60% to 81%.
- **A `failureReason` on every failure** (`antibot`, `js_empty`, `dns`, `not_found`, `timeout`, ...), so an agent knows
  whether to retry, fix the URL or use a cloud scraper.
- **Web search** through Google and Bing, rendered in the browser, merged and labelled by engine. Google works
  anonymously, or faster with a signed-in spare account. Parallel, Exa and Tavily can be added per request, with a
  monthly cap each.
- **Identities:** look like a phone, another country's visitor, Googlebot or Bingbot, per request.
- **Your own language models** for Firecrawl's AI features: JSON extraction, summaries, questions, `/v2/extract`, and
  classification with probabilities. Models are discovered live; each request may choose one, and a model that is down
  hands over to the next.
- **For agents:** an MCP endpoint on the server, per-agent usage on `/status`, and instructions that tell the agent
  how to use this server.
- **Locked down:** an API key on every request, two Docker networks, and an egress firewall, so a page the browser
  opens can't reach your LAN.

## Quick start

On a fresh Ubuntu 24.04 VM (8 vCPU / 24 GB suggested; 4 vCPU / 12 GB works with the smaller sizing):

```sh
git clone https://github.com/mike-nott/firecrawl-local.git && cd firecrawl-local
cp config/firecrawl.env.example config/firecrawl.env
nano config/firecrawl.env            # FC_LAN_IP, FC_LAN_CIDR, FC_DNS at least
sudo ./install.sh                    # add --tailscale to reach it from anywhere
```

The installer hardens the host, installs Docker, generates the secrets, a local certificate authority and your first
API key, builds and starts everything, and runs the smoke test. Then connect your AI clients: [docs/mcp.md](docs/mcp.md).

## Documentation

| | |
|---|---|
| [docs/install.md](docs/install.md) | Requirements, installing, updating, uninstalling |
| [docs/configuration.md](docs/configuration.md) | Every setting in `config/firecrawl.env` |
| [docs/mcp.md](docs/mcp.md) | Connecting Claude Code, Claude Desktop, Codex and other MCP clients; agent rules |
| [docs/api.md](docs/api.md) | What the front door adds to the Firecrawl API: failure reasons, cache, identities, `/status` |
| [docs/search.md](docs/search.md) | Google (anonymous or signed in), Bing and the paid engines |
| [docs/llm.md](docs/llm.md) | Your own language models: extraction, summaries, questions, classification |
| [docs/security.md](docs/security.md) | Networks, firewall, keys and certificates |
| [docs/tailscale.md](docs/tailscale.md) | Remote access over Tailscale |
| [docs/benchmark.md](docs/benchmark.md) | Measuring changes against your own list of pages |
| [docs/operations.md](docs/operations.md) | Automatic reboots, restricted access for a monitoring agent, encrypted backups and restoring |
| [docs/design.md](docs/design.md) | Why it is built this way, and the numbers behind it |

## Day to day

```sh
sudo fcl status                 # health and addresses
sudo fcl smoke                  # about 80 checks, a few minutes
sudo fcl key add laptop         # a key per client; fcl key list / fcl key revoke laptop
sudo fcl google-signin          # sign a spare Google account in for search
sudo fcl logs frontdoor         # follow a service's log
sudo fcl models                 # reload config/models.json after editing it
git pull && sudo ./install.sh  # update
```

## Licence

MIT, for the code in this repository. Firecrawl itself is AGPL-3.0 and is used unmodified: its published API image,
and two images built from its source at a pinned tag.
