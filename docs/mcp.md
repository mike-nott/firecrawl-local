# MCP: connecting AI clients

The server has an MCP endpoint at `https://<server>/mcp`. Any MCP client can use it: Claude Code, Claude Desktop,
Codex, Cursor, and others. It offers Firecrawl's scrape, map, crawl and search tools, running on your own server.

## How it works on the server

```
client ── stdio ── firecrawl-local-mcp (on your computer) ── HTTPS + API key ──▶ gateway ─▶ front door ─▶ firecrawl-mcp
                                                                                               ▲              │
                                                                                               └── REST ──────┘
```

- **The gateway** checks the API key, as for every other request.
- **The front door** relays `/mcp` to the official `firecrawl-mcp` server, which runs in its own container with no key of its own.
  - **Per-agent tokens:** each agent gets an internal `fc-mcp-` token, made from its key's client name and its agent name. When the MCP server calls back into the API, the front door knows which agent it is, so `/status` shows usage per agent. The real API key never reaches the MCP container.
  - **The tool list is cut to what works locally:** `firecrawl_scrape`, `firecrawl_map`, `firecrawl_crawl`, `firecrawl_check_crawl_status` and `firecrawl_search`. Calls to cloud-only tools are refused.
  - **Extra arguments:** `firecrawl_scrape` accepts `identity` and `userAgent`, and `model` and `think` for its `summary` format; `firecrawl_search` accepts `engines` and `depth`, and `sources: ["images"]` for image search. The front door answers search itself ([search.md](search.md)).
  - **AI tools,** answered by the front door itself when language models are configured ([llm.md](llm.md)):
    - `firecrawl_ask`: a short answer to one question about 1-10 pages, with quotes the server checks against the
      page, instead of the whole page;
    - `firecrawl_extract`: JSON from 1-10 pages;
    - `firecrawl_classify`: choice, yes/no and score questions, with probabilities;
    - `firecrawl_models`: which models are up.

    Their descriptions carry each model's `good_for` line and whether it is up, so the agent can choose a model.
  - **Server notes:** `initialize` gains notes for the agent: which engines exist, what each `failureReason` means and what to do about it, the server's region, and to keep crawls small. They follow your config.

## Set up a computer

Each step is done once per computer.

**1. Make a key for it,** on the server:

```sh
sudo fcl key add laptop
```

One key per computer or app means you can revoke one (`sudo fcl key revoke laptop`) without touching the others. Usage on `/status` is grouped by key name.

**2. Store the key** on the computer:

- **macOS:** in the Keychain. The command asks for the key; paste it.

  ```sh
  security add-generic-password -s firecrawl-local -a "$USER" -w
  ```

- **Linux, or anywhere:** in a file only you can read.

  ```sh
  mkdir -p ~/.config/firecrawl-local
  ( umask 077; read -rs -p 'API key: ' k; echo "$k" > ~/.config/firecrawl-local/api_key )
  ```

**3. Tell it where the server is:** `~/.config/firecrawl-local/client.env`.

```sh
# over Tailscale (works anywhere; public certificate)
FIRECRAWL_MCP_URL=https://firecrawl.example.ts.net/mcp
# or on the LAN (needs the server's CA in ~/.config/firecrawl-local/ca.crt; see install.md)
# FIRECRAWL_MCP_URL=https://192.0.2.10/mcp
# optional: how this computer is named on /status (default: its host name)
# FIRECRAWL_AGENT=laptop
```

**4. Install the launcher.** It needs Node.js 18 or newer, for `npx`.

```sh
mkdir -p ~/.local/bin
install -m 755 clients/firecrawl-local-mcp ~/.local/bin/
```

**What the launcher does:**
- reads the settings, and finds the key: the `FIRECRAWL_API_KEY` variable, the Keychain item `firecrawl-local`, or the key file;
- trusts the server's CA for LAN addresses;
- starts [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) (pinned version) to relay stdio to the server.

`mcp-remote` fills in the headers itself, so the key never appears in command-line arguments or in any client's config file. To use a differently named Keychain item, set `FIRECRAWL_KEYCHAIN=service/account` in `client.env`.

**5. Check it:**

```sh
. ~/.config/firecrawl-local/client.env
curl -s ${FIRECRAWL_MCP_URL%/mcp}/healthz      # add --cacert ~/.config/firecrawl-local/ca.crt for a LAN address
```

## Add it to your clients

Use the full path to the launcher. Replace `/Users/you` with your home directory.

**Claude Code** (all projects):

```sh
claude mcp add --scope user firecrawl-local -- ~/.local/bin/firecrawl-local-mcp
```

**Claude Desktop:** in `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "firecrawl-local": {
      "command": "/Users/you/.local/bin/firecrawl-local-mcp",
      "env": { "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" }
    }
  }
}
```

The `PATH` line is there because apps started from the Dock don't see your shell's `PATH`, so they may not find `npx`.

**Codex:** `~/.codex/config.toml`:

```toml
[mcp_servers.firecrawl-local]
command = "/Users/you/.local/bin/firecrawl-local-mcp"
```

**Cursor, Windsurf and other clients that take a JSON `mcpServers` list:** the same entry as Claude Desktop.

**Clients that speak Streamable HTTP and can send headers** don't need the launcher. Point them at
`https://<server>/mcp` with these headers:
- `Authorization: Bearer <key>`;
- optionally, `X-Agent: <a name for this client>`.

The key then sits in that client's config file, so prefer the launcher where you can.

## Tell your agents to use it

Agents use a tool more reliably when their standing instructions mention it. Paste something like this into
`CLAUDE.md`, `AGENTS.md` or your client's custom instructions:

```markdown
- **Web pages: self-hosted Firecrawl first.** Read web pages with the `firecrawl-local` MCP tools (scrape, map,
  crawl, search) before any paid or cloud scraper. If a result has `failureReason: antibot`, use a cloud scraper.
  On `js_empty`, retry once with `waitFor: 3000`. On `dns` or `not_found`, fix the URL instead of escalating.
  For one specific fact (phone, price, hours, yes/no), use `firecrawl_ask` instead of reading the whole page, and
  check `verified`. Keep crawls small (`limit` 50 or fewer unless asked).
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `no API key` from the launcher | The key isn't where the launcher looks: check the Keychain item name, or the key file's path and permissions. |
| 401 Unauthorized | Wrong or revoked key. On the server, `sudo fcl key list` shows the client names that have keys. |
| Certificate error on a LAN address | `~/.config/firecrawl-local/ca.crt` is missing or from another server. Copy it again ([install.md](install.md)). |
| Works in a terminal but not in Claude Desktop | Desktop can't find `npx`: add the `env` `PATH` shown above. |
| Tools appear but every call fails | Run `sudo fcl smoke` on the server. The MCP section checks the whole path. |
| A search says an engine is `paused` | That engine refused recent searches; it is retried automatically ([search.md](search.md)). |
