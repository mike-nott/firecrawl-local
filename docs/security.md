# Security

The server opens arbitrary web pages in a browser, on your own network. The design assumes any page might be
hostile, and keeps the browser away from everything except the public internet.

## Who can reach the server

- **Only your LAN** (`FC_LAN_CIDR`), and **your tailnet** if you use Tailscale. Nothing is published to the internet:
  there is no port-forward, no tunnel and no Tailscale Funnel.
- **Port 443** is the gateway (nginx). The firewall drops new connections to it from outside `FC_LAN_CIDR`.
- **Port 5900** (VNC) is published only while `fcl google-signin` runs, with a new password each time.
- **SSH** is key-only and LAN-only, for one user, if hardening is on.
- **An API key is needed for everything that does work** (scrape, search, crawl, map, extract, classify, MCP), checked
  by the gateway before anything else sees it: those drive the browser and can spend paid-engine money.
- **Read-only status is open** to anyone who can reach the server, which means your own LAN and tailnet only:
  `/healthz`, `/stats`, `/status` and `/v2/models`. Locking your own dashboards away from your own machines adds
  nothing. `/admin` and the queue dashboard are never exposed.

## Keys and certificates

- **API keys:**
  - one per client (`fcl key add`), stored on the server in `secrets/api_keys.map` (root only);
  - revoking one (`fcl key revoke`) takes effect within a few seconds, without a restart;
  - the gateway passes only the client's name onwards, never the key.
- **MCP:** the MCP container gets an internal per-agent token, never a real key, and can only call back into the front door.
- **TLS:**
  - **on the LAN,** a local certificate authority made by the installer (10 years), with a server certificate for
    the hostname and LAN address (2 years, renewed by re-running the installer in its last month);
  - **over Tailscale,** a public certificate managed by Tailscale.
- **Paid search keys** live in `secrets/search_keys.env`, readable by root and the front door only. The front door
  sends each key only to its own provider and removes keys from any error it logs or returns.
- **Nothing secret is in the repo or in `config/firecrawl.env`.**

## Inside the server: two networks

| Network | Members | Can reach |
|---|---|---|
| `llm` | gateway, front door, MCP server, Firecrawl API | each other |
| `backend` | Firecrawl API, stealth browser, fallback browser, queue, database | each other |

- **The browsers are only on `backend`.** They can't resolve or reach the gateway, the front door or the MCP server.
  So a hostile page can't call the API with the gateway's trust, or reach the MCP server.
- **The API is the only bridge.** It is on both networks.
- **Search result pages** are rendered by the browser through the API, so the front door never needs to be on `backend`.

## The egress firewall

`bin/egress-firewall.sh` writes Docker's `DOCKER-USER` chain. A systemd drop-in re-applies it every time Docker starts.

1. Replies to allowed connections pass.
2. Containers may talk to containers on the same network only. This also blocks `backend` → `llm` through the
   host's own published address.
3. DNS goes to `FC_DNS` only, on port 53.
4. **Containers can't reach** private (10/8, 172.16/12, 192.168/16), CGNAT/Tailscale (100.64/10), link-local,
   loopback, multicast or reserved addresses. That means your router's admin page, your NAS, your hypervisor, and
   every machine on your tailnet.
5. Published ports accept new connections from `FC_LAN_CIDR` only.

**The one exception (step 4a):** if you configure language models on private or tailnet addresses, the front door,
and only the front door, may connect to each model's `host:port`. It is identified by its fixed address,
`FC_FRONTDOOR_IP`. The browsers and the API stay blocked, and so do the other ports on those machines
([llm.md](llm.md)).

The stealth browser also refuses private addresses itself, and the front door refuses to scrape them
(`failureReason: blocked_target`). The smoke test checks all of this from inside the containers. Add your own
sensitive addresses to `FC_BLOCK_TEST_TARGETS` to have them checked too.

## Tailscale

Tailscale's default firewall mode inserts rules ahead of Docker's and ufw's. Those rules would let containers reach
other tailnet machines, and expose SSH on the tailnet. The installer joins with `--netfilter-mode=nodivert`, so this
project's firewall stays in charge, and ufw admits only port 443 (and Tailscale's own UDP port) on `tailscale0`. See
[tailscale.md](tailscale.md).

## The Google account

Signed-in search uses a spare Google account. Only its Google cookies are stored, in the `browser-state` Docker
volume (mode 600). They are used only for Google result pages; every other Google page is fetched signed out. The
password is typed into Google's page over a one-time VNC session and is never stored.

## Operations access and backups

- **An outside monitoring or backup agent** gets its own user, `fcl-ops`. Its key works only from the configured
  address, runs only a fixed list of commands, and has no shell, terminal or forwarding. Its sudo rule covers that one
  program and nothing else.
- **Backups contain every secret.** They are plain tar files by default, so keep them somewhere private, or set
  `FC_BACKUP_RECIPIENT` to have them encrypted with age before they leave the server.

See [operations.md](operations.md).

## Updates

- **Host:** unattended security upgrades are on. With `FC_AUTO_REBOOT_TIME`, the server reboots at that time when an
  update needs it.
- **Images:** pinned by digest. Update them deliberately, with `git pull && sudo ./install.sh`.
- **Tailscale:** updates itself (`tailscale set --auto-update`).
