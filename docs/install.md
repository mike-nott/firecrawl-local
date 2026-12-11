# Installing

## What you need

- **A VM or small server** running Ubuntu 24.04 LTS (server, minimal is fine), on your home or office network.
  - **Suggested:** 8 vCPU, 24 GB RAM, 80 GB disk. The browsers are the hungry part.
  - **Smaller:** 4 vCPU and 12 GB RAM work, with the smaller sizing in [configuration.md](configuration.md).
  - Any hypervisor works (Proxmox, ESXi, Hyper-V, UTM...). On KVM the installer adds the QEMU guest agent.
- **A fixed LAN address** for it: a DHCP reservation on your router, or a static address.
- **An SSH key** for your admin user. With hardening on (the default), SSH becomes key-only and LAN-only.
- **Outbound internet.** Nothing has to be opened inbound on your router.

## Install

On the server, as your admin user:

```sh
git clone https://github.com/mike-nott/firecrawl-local.git
cd firecrawl-local
cp config/firecrawl.env.example config/firecrawl.env
nano config/firecrawl.env
sudo ./install.sh
```

**In `config/firecrawl.env`**, set at least:

| Setting | What to put | Example |
|---|---|---|
| `FC_LAN_IP` | the server's LAN address | `192.0.2.10` |
| `FC_LAN_CIDR` | your LAN | `192.0.2.0/24` |
| `FC_DNS` | your router's address (the containers' DNS) | `192.0.2.1` |
| `FC_ADMIN_USER` | the user you SSH in as | `ubuntu` |
| `FC_COUNTRY`, `FC_LANG`, `FC_TZ` | where the server is | `gb`, `en-GB`, `Europe/London` |

The rest is explained in [configuration.md](configuration.md).

**The installer, step by step** (it stops at the first error, and is safe to run again):

1. **Checks the config:** `FC_LAN_IP` must be this machine's address, and inside `FC_LAN_CIDR`.
2. **Installs packages** and turns on automatic security updates.
3. **Hardens the host** (skip with `--no-harden`):
   - sets the hostname and time zone;
   - SSH: keys only, no root, only `FC_ADMIN_USER`. This is skipped if that user has no `authorized_keys`;
   - ufw: incoming traffic denied, except SSH from `FC_LAN_CIDR`.

   If you are connected from outside `FC_LAN_CIDR`, SSH and ufw are left alone, so you can't be locked out.
4. **Kernel settings** for many browser connections, and **Docker** from Docker's own repository.
5. **Copies the stack to `/opt/firecrawl`** and clones Firecrawl's source at the pinned tag (two images are built from it).
6. **Creates the secrets that don't exist yet:**
   - database and queue passwords in `/opt/firecrawl/.env`;
   - a local certificate authority and a server certificate for `FC_HOSTNAME` and `FC_LAN_IP`, in `/opt/firecrawl/tls/`;
   - **your first API key**, for the client named after `FC_ADMIN_USER`. It is printed once: store it straight away.
7. **The egress firewall**, re-applied every time Docker starts.
8. **Builds and starts the stack.** The first build takes 10 to 20 minutes, mostly the browser image.
9. **Optional `--tailscale`:** joins your tailnet. See [tailscale.md](tailscale.md).
10. **The smoke test:** about 80 checks, which take a few minutes. A few search checks may show INFO lines; that's fine.

At the end, `fcl status` prints the addresses to use.

## After installing

1. **Store the API key** in your password manager, or straight into the macOS Keychain ([mcp.md](mcp.md)).
2. **Copy the CA certificate** (`/opt/firecrawl/tls/ca.crt`) to each computer that will use the LAN address:

   ```sh
   mkdir -p ~/.config/firecrawl-local
   ssh <admin>@<server> sudo cat /opt/firecrawl/tls/ca.crt > ~/.config/firecrawl-local/ca.crt
   ```

   You don't need it over Tailscale, which has a public certificate.
3. **Connect your AI clients:** [mcp.md](mcp.md).
4. **Optionally sign a spare Google account in for faster search:** [search.md](search.md).
5. **Optionally add paid search keys:** [search.md](search.md).
6. **Take a snapshot of the VM**, if your hypervisor has them.

**A first request from your computer:**

```sh
curl -s --cacert ~/.config/firecrawl-local/ca.crt https://192.0.2.10/v2/scrape \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

## Updating

```sh
cd firecrawl-local && git pull && sudo ./install.sh
```

Your config, secrets, certificates, keys, cache and Google session are kept. Images are rebuilt only where something changed.

## Changing settings

Edit `config/firecrawl.env` in your checkout and run `sudo ./install.sh` again. Or edit
`/opt/firecrawl/config/firecrawl.env` directly, then run `sudo fcl up`, and `sudo fcl firewall` if you changed an
address. The installer copies the checkout's config over the server's copy when the checkout has one.

## Moving the server to another address

Change `FC_LAN_IP` (and `FC_LAN_CIDR` / `FC_DNS` if needed) and run `sudo ./install.sh`. A new server certificate is
made for the new address, signed by the same CA, so clients need nothing new.

## Uninstalling

```sh
sudo fcl down
sudo docker volume rm firecrawl_pgdata firecrawl_browser-state firecrawl_frontdoor-data
sudo rm -rf /opt/firecrawl /usr/local/bin/fcl /etc/systemd/system/docker.service.d/10-egress.conf
sudo systemctl daemon-reload && sudo systemctl restart docker
```

Host hardening (SSH, ufw, sysctl) is left in place. If you used Tailscale, see the undo steps in [tailscale.md](tailscale.md).
