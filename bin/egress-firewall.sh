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
