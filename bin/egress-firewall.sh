#!/bin/bash
# Egress/ingress policy for the firecrawl Docker networks (DOCKER-USER chain).
# Re-applied on every Docker start by /etc/systemd/system/docker.service.d/10-egress.conf.
# Addresses come from config/firecrawl.env (see config/firecrawl.env.example).
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
CONF="$ROOT/config/firecrawl.env"
[ -r "$CONF" ] || { echo "egress-firewall: $CONF not found" >&2; exit 1; }
set -a; . "$CONF"; set +a

IPT=iptables
CHAIN=DOCKER-USER
BACKEND=${FC_BACKEND_SUBNET:-172.30.1.0/24}
LLM=${FC_LLM_SUBNET:-172.30.2.0/24}
ALL=${FC_DOCKER_RANGE:-172.30.0.0/16}
LAN=${FC_LAN_CIDR:?set FC_LAN_CIDR}
DNS=${FC_DNS:?set FC_DNS}
WAN_IF=${FC_WAN_IF:-eth0}

# Chain exists once dockerd has started; wait briefly if called early.
for _ in $(seq 1 30); do $IPT -nL $CHAIN >/dev/null 2>&1 && break; sleep 1; done

$IPT -F $CHAIN
# 1. Replies to allowed connections
$IPT -A $CHAIN -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
# 2. Container to container, same network only (blocks backend -> llm, incl. via the host IP's DNAT)
$IPT -A $CHAIN -s $BACKEND -d $BACKEND -j RETURN
$IPT -A $CHAIN -s $LLM -d $LLM -j RETURN
# 3. DNS to the configured resolver (Docker's embedded resolver forwards from the container namespace)
$IPT -A $CHAIN -s $ALL -d $DNS -p udp --dport 53 -j RETURN
$IPT -A $CHAIN -s $ALL -d $DNS -p tcp --dport 53 -j RETURN
# 4a. The one exception: the front door (and nothing else) may reach the language models in config/models.json
FRONTDOOR=${FC_FRONTDOOR_IP:-172.30.2.10}
if [ -r "$ROOT/config/models.json" ]; then
  python3 -I - "$ROOT/config/models.json" <<'PY' | while read -r host port; do
import ipaddress, json, sys
from urllib.parse import urlparse
seen = set()
try:
    models = json.load(open(sys.argv[1])).get("models") or {}
except ValueError as e:
    print(f"egress-firewall: {sys.argv[1]} is not valid JSON ({e}); no model exceptions added", file=sys.stderr)
    models = {}
for name, m in models.items():
    u = urlparse(str((m or {}).get("url") or ""))
    try:
        ip = ipaddress.ip_address(u.hostname or "")
    except ValueError:
        if u.hostname:
            print(f"egress-firewall: model '{name}': {u.hostname} is not an IP address; only public hosts work by name",
                  file=sys.stderr)
        continue
    port = u.port or (443 if u.scheme == "https" else 80)
    if ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10"):
        if (str(ip), port) not in seen:
            seen.add((str(ip), port)); print(ip, port)
PY
    $IPT -A $CHAIN -s "$FRONTDOOR" -d "$host" -p tcp --dport "$port" -j RETURN
    echo "  front door may reach the model at $host:$port"
  done
fi
# 4. Containers may not reach private, local, CGNAT, link-local or reserved ranges
for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 127.0.0.0/8 \
           0.0.0.0/8 192.0.0.0/24 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4; do
  $IPT -A $CHAIN -s $ALL -d $net -j REJECT --reject-with icmp-port-unreachable
done
# 5. Published ports: new inbound connections only from the LAN
$IPT -A $CHAIN -i $WAN_IF ! -s $LAN -m conntrack --ctstate NEW -j DROP
# 6. Everything else continues to Docker's own rules
$IPT -A $CHAIN -j RETURN
echo "firecrawl egress firewall applied ($($IPT -S $CHAIN | wc -l) rules)"
