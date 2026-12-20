# Operations: monitoring, backups, updates

firecrawl-local looks after itself in the ordinary ways:
- containers restart when they crash;
- security updates install themselves;
- the cache prunes itself;
- logs are capped.

For the rest (watching it, backing it up, telling you when something needs a person), hand it to whatever runs your
other machines: a monitoring system, a cron job on another computer, or an AI operations agent. This page describes
the narrow door the server offers them, and how to restore a backup.

## Automatic reboots

Ubuntu installs security updates every day. Some, such as a new kernel, take effect only after a reboot. Set
`FC_AUTO_REBOOT_TIME=03:30` in `config/firecrawl.env` and re-run `install.sh`: the server then reboots at that time,
but only on nights when an update needs it.

After a reboot:
- every container comes back by itself;
- the egress firewall is re-applied when Docker starts;
- Tailscale reconnects.

## Automatic updates

Every version the stack runs is pinned in one file, `pins.env`: images by digest, plus the Firecrawl tag and the
browser's Python packages. Once a week (Sundays 05:00, `FC_AUTO_UPDATE=weekly`), `fcl update` keeps the server
current, carefully.

**What it follows** (nothing newer than these rules is ever applied):

| Component | Rule |
|---|---|
| Firecrawl (API image, queue database, stock browser) | Official GitHub releases only, at least 7 days old. Firecrawl's continuous builds are never used. A release that changes the queue database is skipped, because that can't be rolled back. |
| Firecrawl's MCP server | The newest `vX.Y.Z` image, at least 7 days old |
| camoufox, playwright | The newest camoufox release at least 7 days old, with the newest playwright that version allows. Camoufox was renamed Camoucat in December 2026; camoufox 0.5.11 and later are only stubs that install Camoucat, so they are skipped (with a note) and the stealth browser stays on 0.5.9 until it is moved to Camoucat by hand. |
| Redis, RabbitMQ, nginx, Python base | The current build of the same tag (patch and security rebuilds) |
| Camoufox's browser build | Refreshed by rebuilding the stealth browser every 28 days |

**How it applies them:**
1. **A baseline:** it runs the full smoke test first. If the stack already fails, it changes nothing and reports
   `baseline_failing`.
2. **Back up:** it keeps the current pins and backs up the usage database.
3. **Apply:** it writes the new pins to `config/pins.local.env`, pulls and builds, and restarts what changed. When the
   browser is rebuilt, it reads the new Firefox and Chromium versions, so the identities stay truthful.
4. **Test:** it runs the smoke test again, retrying once to rule out a fluke. If anything fails, it **rolls back**:
   the previous pins come back, and the previous images, which are still on disk, restart. Then it tests again.
5. **Record:** the result goes in `/stats` (`updates`) and on `/status`: `nothing_new`, `updated`, `rolled_back`,
   `baseline_failing` or `error`, with each change, old to new.

**By hand:**

```sh
sudo fcl update --check     # list what's new; changes nothing
sudo fcl update             # do it now
sudo fcl update --show-pins # this server's tested versions, to copy into the repo's pins.env
```

**Folding updates back into the repo:** `config/pins.local.env` on the server holds the versions it has tested
that are newer than the repo's `pins.env`. Copy them into `pins.env` and commit, so new installs start there. The
installer reminds you while they differ.

Set `FC_AUTO_UPDATE=off` and re-run `install.sh` to stop the weekly run.

## Host stats for a dashboard (Glances)

Set `FC_GLANCES_FROM` to the addresses or ranges that may read it, for example your LAN and tailnet:
`192.0.2.0/24,100.64.0.0/10`. Then re-run `install.sh`. It runs [Glances](https://github.com/nicolargo/glances) 4.5
(API v4) on port 61208, in REST mode only (no web page):
- **How it runs:** as an unprivileged `glances` user, under systemd, and it starts at boot.
- **Who can read it:** ufw lets in only the listed ranges. Containers are never allowed.
- **Useful endpoints:** `/api/4/quicklook` (CPU, RAM), `/api/4/fs` (disks; everything lives on `/`) and `/api/4/mem`.
- **What it doesn't serve:** process lists and container details. The API has no login, and command lines can carry
  things that shouldn't leave the server.

Clear the setting and re-run `install.sh` to remove Glances completely.

## Restricted access for an operations agent (`fcl-ops`)

Set these in `config/firecrawl.env`, then re-run `install.sh`:

| Setting | Meaning |
|---|---|
| `FC_OPS_KEY` | The agent's SSH public key line, e.g. `"ssh-ed25519 AAAA... ops@monitor"` |
| `FC_OPS_FROM` | The address (or comma-separated addresses) it connects from |
| `FC_OPS_CLIENT` | The name of the API key made for it (default `ops`) |
| `FC_BACKUP_RECIPIENT` | Optional: an age public key to encrypt backups to (see below) |

**What the installer sets up:**
- **A system user, `fcl-ops`,** with no password and no other login.
  - Its key is installed with `command="/usr/local/bin/fcl-ops"`, `from="<FC_OPS_FROM>"` and `restrict`: no shell,
    no terminal, and no forwarding of any kind.
  - The key file belongs to root, so the user can't change it.
- **sudo** for exactly one program, `/opt/firecrawl/bin/fcl-ops`. That program accepts only the commands below,
  matched as whole words, never passed to a shell. Anything else exits 64 with `refused`, and every call is logged to
  syslog (`journalctl -t fcl-ops`).
- **An API key** for `FC_OPS_CLIENT`, parked once for `key-handoff`.

**The agent runs commands like this:**

```sh
ssh -i ops_key fcl-ops@<server> ps
```

| Command | Output |
|---|---|
| `ps` | `{"services":[{"name":"api","state":"running","health":"healthy","since":"2026-12-11T14:00:00+00:00"}, ...]}` for the nine services. `health` is `healthy`, `unhealthy`, `starting` or `none`. `since` is when the agent first saw the current state, so it is as precise as how often the agent asks. |
| `disk` | `{"mount":"/","used_pct":41}` |
| `reboot-required` | `{"required":false}` |
| `versions` | `{"images":[{"service":..., "image":..., "digest":..., "version":..., "local_build":...}], "python":{"camoufox":...,"playwright":...}, "firecrawl_source":"v2.11.0"}` |
| `smoke` | The smoke test's output. The last line is `{"checks":N,"failed":N,"failed_names":[...]}`, and the exit code is the number of failures. It runs a few fixed paid searches, which are cached for a day, so run it at most daily. |
| `restart <service>` | Restarts one of: `api`, `playwright-service`, `stealth-browser`, `redis`, `rabbitmq`, `nuq-postgres`, `frontdoor`, `firecrawl-mcp`, `gateway` |
| `ca` | The local CA certificate (public), so the agent can verify TLS to the LAN address |
| `key-handoff` | Prints the agent's API key **once** and deletes the stored copy. Later calls exit 1. |
| `backup-export` | A tar on stdout (encrypted with age if `FC_BACKUP_RECIPIENT` is set; see below) |

**Good practice for the agent:**
- Docker restarts containers that crash, but not ones that hang. So restart a service that stays `unhealthy` for
  about 10 minutes, at most once an hour, then alert a person.
  - An `api` that is `unhealthy` with one process at 100% CPU is usually stuck on one page. The last `Scraping URL`
    lines in `docker compose logs api` show which; report that URL, so the cause can be fixed rather than restarted
    each time. (The JavaScript markdown converter caused this on huge tables until the Go converter was switched on.)
- Check `/stats` (no key needed) for:
  - the Google session;
  - paid search spend against the caps: alert when `paid.<engine>.warn` turns true (once per engine per month),
    and `paid.<engine>.by_agent` shows who spent it;
  - whether the language models are up.
- Alert on disk use above 80%.

**To revoke the agent's access:** clear `FC_OPS_KEY` and re-run `install.sh`. That removes the user, its key, the
sudo rule and the wrapper. Then run `sudo fcl key revoke <FC_OPS_CLIENT>`.

## Backups

**What `backup-export` includes:** a few MB in all, everything needed to rebuild the server's identity.

| In the archive | Why |
|---|---|
| `config/` | your settings and `models.json` |
| `secrets/` | API keys, paid search keys, model keys |
| `tls/` | the local CA and server certificate, so clients keep trusting the server |
| `.env` | database and queue passwords |
| `browser-state/google-*.json` | the signed-in Google session and its browser identity (saves a manual sign-in). `google-pause.json` exists only after Google has paused search. |
| `frontdoor-data/frontdoor.db` | usage stats and MCP agent tokens (the page cache is left out) |
| `MANIFEST.txt` | file names, sizes and export time |

**What it leaves out:** the queue and database contents (transient), the page cache, and Firecrawl's source (cloned
again by the installer).

**Plain or encrypted:** by default, the archive is a plain tar. **It contains every secret the server has** (API
keys, the CA's private key, the Google session), so store it only somewhere private, such as a NAS share that only
you can read.

**To encrypt it,** set `FC_BACKUP_RECIPIENT` to an [age](https://age-encryption.org) public key. The NAS then holds
only ciphertext, but restoring needs the matching private key: lose it, and the backups are useless.

```sh
age-keygen -pq=false -o backup-identity.txt     # private: keep safe
age-keygen -y backup-identity.txt               # public: the age1... value for FC_BACKUP_RECIPIENT
```

`-pq=false` makes a classic key, which Ubuntu 24.04's packaged `age` can use.

## Restoring from a backup

On a fresh server installed with the same `config/firecrawl.env`, or on the old one:

1. **Unpack** on your computer: `tar -x -f firecrawl-2026-12-11.tar -C restore/`. For an encrypted backup, use
   `age -d -i backup-identity.txt firecrawl-2026-12-11.tar.age | tar -x -C restore/`.
2. **Copy the files back** to the server, as root:
   - `restore/config`, `restore/secrets`, `restore/tls` and `restore/.env` → `/opt/firecrawl/`;
   - keep the permissions: `secrets/` and `tls/` 0700, the files in them 0600, except `search_keys.env` and
     `llm_keys.env`, which are 0640 with group 10002.
3. **Re-run the installer:** `sudo ./install.sh --no-smoke`. It keeps what's there.
4. **Put the Google session back:**
   `sudo fcl compose cp restore/browser-state/. stealth-browser:/state/`, then
   `sudo fcl compose exec -u 0 stealth-browser chown app:app /state/google-session.json /state/google-identity.json`.
5. **Put the stats back:**
   - `sudo fcl compose stop frontdoor`;
   - copy `frontdoor.db` into the `firecrawl_frontdoor-data` volume, for example with
     `docker run --rm -v firecrawl_frontdoor-data:/d -v $PWD/restore/frontdoor-data:/s alpine sh -c 'cp /s/frontdoor.db /d/ && chown 10002:10002 /d/frontdoor.db'`;
   - `sudo fcl up`.

   The page cache table is recreated empty.
6. **Check:** `sudo fcl smoke`.

**Test a restore now and then:** list the latest backup without unpacking its secrets anywhere shared:
`tar -t -v -f latest.tar`.
