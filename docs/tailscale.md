# Remote access over Tailscale

[Tailscale](https://tailscale.com) puts the server on your private tailnet. You and your agents can then use it from
anywhere, on a real HTTPS certificate, without opening anything to the internet. The LAN address keeps working
alongside it.

This is the only remote access the project supports. Don't publish the server with port-forwards, tunnels or
Tailscale Funnel: its API is meant for your own agents, not the world.

## Joining

You need a Tailscale account with your computers already on it, and HTTPS certificates turned on for the tailnet. In
the admin console: DNS → HTTPS Certificates → Enable.

```sh
sudo ./install.sh --tailscale
```

**What it does:**
1. Installs Tailscale from its signed apt repository.
2. Allows 443/tcp in on `tailscale0`, and 41641/udp for direct connections, in ufw.
3. Runs `tailscale up --hostname=<FC_HOSTNAME> --accept-dns=false --netfilter-mode=nodivert`. This prints a login
   link: open it and approve the machine. No auth key is created or stored, and no policy file, ACL or tag change is
   needed.
4. Turns on Tailscale's automatic updates.
5. Runs `tailscale serve --bg --https=443 https+insecure://<FC_LAN_IP>:443`. Tailscale ends HTTPS with its own
   certificate for `<FC_HOSTNAME>.<your-tailnet>.ts.net` and passes requests to the gateway. `insecure` applies only
   to that hop inside the server, which uses the local CA's certificate. The API key check is unchanged.

**Afterwards:**
- Use `https://<FC_HOSTNAME>.<your-tailnet>.ts.net/mcp` as `FIRECRAWL_MCP_URL` on your computers ([mcp.md](mcp.md)).
  No CA file is needed.
- In the admin console you may want to **disable key expiry** for the machine. Otherwise it needs a new login every
  180 days.

## Why these flags

- **`--accept-dns=false`:** the server keeps your LAN's DNS. The containers' DNS rule allows only `FC_DNS`.
- **`--netfilter-mode=nodivert`:** in its default mode, Tailscale inserts its own rules in front of Docker's and ufw's:
  - `ts-forward` accepts all traffic out to `tailscale0`, ahead of the `DOCKER-USER` chain. That would let
    containers, including the page-running browser, reach every machine on your tailnet.
  - `ts-input` accepts all traffic in from `tailscale0`, ahead of ufw. That would expose SSH on the tailnet.

  With `nodivert`, these rules aren't inserted, so:
  - containers stay blocked from `100.64.0.0/10`;
  - only 443 (and Tailscale's UDP port) is open on the tailnet;
  - SSH stays LAN-only.

  The smoke test checks the mode, the tailnet route, and that containers can't reach the server's own tailnet address.

## Undo

```sh
sudo tailscale serve --https=443 off
sudo tailscale down && sudo apt-get remove -y tailscale
sudo ufw delete allow in on tailscale0 to any port 443 proto tcp
sudo ufw delete allow 41641/udp
```

Then remove the machine in the Tailscale admin console.
