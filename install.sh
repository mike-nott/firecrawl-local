#!/bin/bash
# install.sh: install or update firecrawl-local on Ubuntu 24.04. Run as root from a copy of this repository:
#
#   cp config/firecrawl.env.example config/firecrawl.env   # then edit it
#   sudo ./install.sh [--no-harden] [--tailscale] [--no-smoke]
#
# Safe to run again (for updates or after changing the config): existing secrets, certificates, keys and data are kept.
#   --no-harden   leave SSH, ufw, hostname and time zone alone (use this on a machine you manage yourself)
#   --tailscale   also join your tailnet and serve HTTPS on the tailnet name (docs/tailscale.md)
#   --no-smoke    skip the smoke test at the end
set -euo pipefail

SRC=$(cd "$(dirname "$0")" && pwd)
DEST=/opt/firecrawl
FIRECRAWL_REPO=https://github.com/firecrawl/firecrawl.git
HARDEN=1 TAILSCALE=0 SMOKE=1
for a in "$@"; do
  case "$a" in
    --no-harden) HARDEN=0 ;; --tailscale) TAILSCALE=1 ;; --no-smoke) SMOKE=0 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "install.sh: unknown option $a" >&2; exit 2 ;;
  esac
done

step() { printf '\n== %s\n' "$*"; }
warn() { printf '  WARNING: %s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

[ "$(id -u)" = 0 ] || die "run as root: sudo ./install.sh"
. /etc/os-release
[ "${ID:-}" = ubuntu ] && [ "${VERSION_ID:-}" = 24.04 ] || warn "tested on Ubuntu 24.04 only; this is ${PRETTY_NAME:-unknown}"

# ------------------------------------------------------------------ config
step "config"
if [ -f "$SRC/config/firecrawl.env" ]; then
  CONF_IN="$SRC/config/firecrawl.env"
elif [ -f "$DEST/config/firecrawl.env" ]; then
  CONF_IN="$DEST/config/firecrawl.env"
else
  die "no config: cp config/firecrawl.env.example config/firecrawl.env, edit it, and run again"
fi
set -a; . "$CONF_IN"; set +a
: "${FC_LAN_IP:?set FC_LAN_IP}" "${FC_LAN_CIDR:?set FC_LAN_CIDR}" "${FC_DNS:?set FC_DNS}"
FC_HOSTNAME=${FC_HOSTNAME:-firecrawl} FC_WAN_IF=${FC_WAN_IF:-eth0} FC_TZ=${FC_TZ:-Europe/London}
FC_ADMIN_USER=${FC_ADMIN_USER:-ubuntu}
ip -4 -o addr show | grep -qw "inet $FC_LAN_IP" || die "FC_LAN_IP $FC_LAN_IP is not an address of this machine"
ip link show "$FC_WAN_IF" >/dev/null 2>&1 || die "FC_WAN_IF $FC_WAN_IF is not a network interface here"
in_lan() { python3 -c "import ipaddress,sys; sys.exit(0 if ipaddress.ip_address(sys.argv[1]) in ipaddress.ip_network(sys.argv[2], strict=False) else 1)" "$1" "$FC_LAN_CIDR"; }
in_lan "$FC_LAN_IP" || die "FC_LAN_IP $FC_LAN_IP is not inside FC_LAN_CIDR $FC_LAN_CIDR"
echo "  using $CONF_IN"

# ------------------------------------------------------------------ packages and host
step "packages"
apt-get update -q
apt-get -y -q install ca-certificates curl gnupg jq openssl git ufw unattended-upgrades python3 age >/dev/null
[ "$(systemd-detect-virt 2>/dev/null)" = kvm ] && { apt-get -y -q install qemu-guest-agent >/dev/null; systemctl enable --now qemu-guest-agent >/dev/null 2>&1 || true; }
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
if [ -n "${FC_AUTO_REBOOT_TIME:-}" ]; then
  [[ "$FC_AUTO_REBOOT_TIME" =~ ^[0-2][0-9]:[0-5][0-9]$ ]] || die "FC_AUTO_REBOOT_TIME must look like 03:30"
  printf 'Unattended-Upgrade::Automatic-Reboot "true";\nUnattended-Upgrade::Automatic-Reboot-WithUsers "true";\nUnattended-Upgrade::Automatic-Reboot-Time "%s";\n' \
    "$FC_AUTO_REBOOT_TIME" > /etc/apt/apt.conf.d/52firecrawl-reboot
  echo "  automatic reboot at $FC_AUTO_REBOOT_TIME when an update needs one"
else
  rm -f /etc/apt/apt.conf.d/52firecrawl-reboot
fi

if [ "$HARDEN" = 1 ]; then
  step "host hardening (skip with --no-harden)"
  hostnamectl set-hostname "$FC_HOSTNAME"
  grep -q "^127.0.1.1 $FC_HOSTNAME\$" /etc/hosts || { sed -i '/^127\.0\.1\.1 /d' /etc/hosts; echo "127.0.1.1 $FC_HOSTNAME" >> /etc/hosts; }
  timedatectl set-timezone "$FC_TZ"
  # Every open SSH connection must come from the LAN, or SSH and ufw are left alone (sudo hides SSH_CLIENT).
  OUTSIDE=""
  for peer in $(ss -Htn state established '( sport = :22 )' 2>/dev/null | awk '{print $NF}' | sed -E 's/^\[?(::ffff:)?//; s/\]?:[0-9]+$//'); do
    in_lan "$peer" 2>/dev/null || OUTSIDE="$OUTSIDE $peer"
  done
  if [ -n "$OUTSIDE" ]; then
    warn "SSH connections from outside FC_LAN_CIDR ($OUTSIDE): SSH and ufw left unchanged so nobody is locked out"
  else
    AK=$(getent passwd "$FC_ADMIN_USER" | cut -d: -f6)/.ssh/authorized_keys
    if id "$FC_ADMIN_USER" >/dev/null 2>&1 && [ -s "$AK" ]; then
      printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\nAllowUsers %s\n' \
        "$FC_ADMIN_USER${FC_OPS_KEY:+ fcl-ops}" > /etc/ssh/sshd_config.d/10-hardening.conf
      sshd -t && systemctl reload ssh
      echo "  SSH: keys only, user $FC_ADMIN_USER only"
    else
      warn "user $FC_ADMIN_USER has no SSH authorized_keys: SSH settings left unchanged"
    fi
    ufw default deny incoming >/dev/null
    ufw default allow outgoing >/dev/null
    ufw allow from "$FC_LAN_CIDR" to any port 22 proto tcp comment 'SSH from LAN' >/dev/null
    ufw --force enable >/dev/null
    echo "  ufw: incoming denied except SSH from $FC_LAN_CIDR (port 443 is limited by the egress firewall)"
  fi
fi

step "kernel settings"
echo nf_conntrack > /etc/modules-load.d/nf_conntrack.conf
modprobe nf_conntrack
install -m 0644 "$SRC/host/sysctl-90-firecrawl.conf" /etc/sysctl.d/90-firecrawl.conf
sysctl --system >/dev/null

step "Docker"
if ! command -v docker >/dev/null 2>&1; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get -y -q install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null
fi
mkdir -p /etc/docker
if ! cmp -s "$SRC/host/docker-daemon.json" /etc/docker/daemon.json; then
  install -m 0644 "$SRC/host/docker-daemon.json" /etc/docker/daemon.json
  systemctl restart docker
fi
docker compose version

# ------------------------------------------------------------------ files
step "files in $DEST"
install -d -m 0750 "$DEST"
install -d -m 0755 "$DEST/config"  # mounted read-only into the front door (models.json); holds no secrets
(cd "$SRC" && tar cf - pins.env compose.yaml bin frontdoor stealth-browser gateway host config/*.example) | (cd "$DEST" && tar xf - --no-same-owner)
[ -f "$DEST/config/pins.local.env" ] || install -m 0644 /dev/null "$DEST/config/pins.local.env"
# versions: the repo's pins, then any newer ones this server's updater has tested
set -a; . "$DEST/pins.env"; . "$DEST/config/pins.local.env"; set +a
FIRECRAWL_TAG=$PIN_FIRECRAWL_TAG
if [ -s "$DEST/config/pins.local.env" ]; then
  echo "  this server runs newer tested versions than the repo for: $(grep -o '^PIN_[A-Z_]*' "$DEST/config/pins.local.env" | tr '\n' ' ')"
fi
chmod 755 "$DEST"/bin/*
# the helper was called fc before (a name bash keeps for a builtin): remove the old copy and link
rm -f "$DEST/bin/fc" "$DEST/bin/google-signin.sh"
[ "$(readlink /usr/local/bin/fc 2>/dev/null)" = "$DEST/bin/fc" ] && rm -f /usr/local/bin/fc
[ "$CONF_IN" = "$DEST/config/firecrawl.env" ] || install -m 0640 "$CONF_IN" "$DEST/config/firecrawl.env"
if [ -f "$SRC/config/models.json" ]; then
  python3 -I -c 'import json,sys; json.load(open(sys.argv[1]))' "$SRC/config/models.json" || die "config/models.json is not valid JSON"
  install -m 0644 "$SRC/config/models.json" "$DEST/config/models.json"
  echo "  language models: $(python3 -I -c 'import json,sys; print(", ".join(json.load(open(sys.argv[1])).get("models") or {}) or "none")' "$DEST/config/models.json")"
fi
if [ ! -d "$DEST/src/.git" ]; then
  git clone -q --depth 1 --branch "$FIRECRAWL_TAG" "$FIRECRAWL_REPO" "$DEST/src"
elif ! git -C "$DEST/src" tag --points-at HEAD | grep -qx "$FIRECRAWL_TAG"; then
  git -C "$DEST/src" fetch -q --depth 1 origin tag "$FIRECRAWL_TAG"
  git -C "$DEST/src" checkout -q "$FIRECRAWL_TAG"
fi
echo "  Firecrawl source: $FIRECRAWL_TAG"

step "secrets (kept if present)"
if [ ! -f "$DEST/.env" ]; then
  umask 077
  printf 'POSTGRES_PASSWORD=%s\nBULL_AUTH_KEY=%s\n' "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > "$DEST/.env"
  umask 022
  echo "  created .env"
fi
install -d -m 0700 "$DEST/secrets" "$DEST/tls"
if [ ! -f "$DEST/secrets/search_keys.env" ]; then
  printf '# Paid search engines: put a key after = to enable one (docs/search.md), then: sudo fcl restart frontdoor\nPARALLEL_SEARCH_API_KEY=\nEXA_API_KEY=\nTAVILY_API_KEY=\n' \
    > "$DEST/secrets/search_keys.env"
fi
[ -f "$DEST/secrets/llm_keys.env" ] || printf '# API keys for language models that need one (models.json "api_key_env" names the variable)\n' > "$DEST/secrets/llm_keys.env"
chown root:10002 "$DEST/secrets/search_keys.env" "$DEST/secrets/llm_keys.env"  # readable by the front door's user (uid/gid 10002) only
chmod 640 "$DEST/secrets/search_keys.env" "$DEST/secrets/llm_keys.env"
T="$DEST/tls"
if [ ! -f "$T/ca.key" ]; then
  openssl ecparam -name prime256v1 -genkey -noout -out "$T/ca.key"
  openssl req -x509 -new -key "$T/ca.key" -sha256 -days 3650 -subj "/CN=firecrawl-local CA ($FC_HOSTNAME)" -out "$T/ca.crt"
  echo "  created a local certificate authority (10 years)"
fi
if [ ! -f "$T/server.crt" ] || ! openssl x509 -in "$T/server.crt" -noout -ext subjectAltName 2>/dev/null | grep -q "IP Address:$FC_LAN_IP\b" \
   || ! openssl x509 -in "$T/server.crt" -noout -checkend 2592000 >/dev/null; then
  printf 'subjectAltName=DNS:%s,DNS:%s.lan,IP:%s\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n' \
    "$FC_HOSTNAME" "$FC_HOSTNAME" "$FC_LAN_IP" > "$T/server.ext"
  openssl ecparam -name prime256v1 -genkey -noout -out "$T/server.key"
  openssl req -new -key "$T/server.key" -subj "/CN=$FC_HOSTNAME" -out "$T/server.csr"
  openssl x509 -req -in "$T/server.csr" -CA "$T/ca.crt" -CAkey "$T/ca.key" -CAcreateserial -days 730 -sha256 \
    -extfile "$T/server.ext" -out "$T/server.crt" 2>/dev/null
  rm -f "$T/server.csr"
  echo "  created the server certificate (2 years) for $FC_HOSTNAME and $FC_LAN_IP"
fi
chmod 600 "$T"/*.key; chmod 644 "$T"/*.crt
NEW_KEY=0
if [ ! -s "$DEST/secrets/api_keys.map" ]; then
  echo
  "$DEST/bin/fcl" key add "$FC_ADMIN_USER"
  NEW_KEY=1
fi

step "egress firewall"
install -d /etc/systemd/system/docker.service.d
install -m 0644 "$SRC/host/docker.service.d-10-egress.conf" /etc/systemd/system/docker.service.d/10-egress.conf
systemctl daemon-reload
"$DEST/bin/egress-firewall.sh"
ln -sf "$DEST/bin/fcl" /usr/local/bin/fcl

# ------------------------------------------------------------------ ops access for an outside agent (optional)
step "ops access (docs/operations.md)"
if [ -n "${FC_OPS_KEY:-}" ]; then
  [ -n "${FC_OPS_FROM:-}" ] || die "FC_OPS_KEY is set but FC_OPS_FROM (the address it may connect from) is not"
  [[ "$FC_OPS_KEY" =~ ^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa)\ [A-Za-z0-9+/=]+(\ [^\"]*)?$ ]] || die "FC_OPS_KEY is not a public key line"
  [[ "$FC_OPS_FROM" =~ ^[0-9a-fA-F.:/,*]+$ ]] || die "FC_OPS_FROM must be an address or a comma-separated list of them"
  id fcl-ops >/dev/null 2>&1 || useradd --system --home-dir /var/lib/fcl-ops --shell /bin/sh fcl-ops
  passwd -l fcl-ops >/dev/null 2>&1 || true
  install -d -m 0755 -o root -g root /var/lib/fcl-ops /var/lib/fcl-ops/.ssh  # root-owned: the user can't change its key
  printf 'command="/usr/local/bin/fcl-ops",from="%s",restrict %s\n' "$FC_OPS_FROM" "$FC_OPS_KEY" \
    > /var/lib/fcl-ops/.ssh/authorized_keys
  chown root:root /var/lib/fcl-ops/.ssh/authorized_keys; chmod 0644 /var/lib/fcl-ops/.ssh/authorized_keys
  printf '#!/bin/sh\n# Forced command for the fcl-ops SSH key: the command line goes to the root whitelist as one argument.\nexec sudo -n /opt/firecrawl/bin/fcl-ops "${SSH_ORIGINAL_COMMAND:-}"\n' \
    > /usr/local/bin/fcl-ops
  chown root:root /usr/local/bin/fcl-ops; chmod 0755 /usr/local/bin/fcl-ops
  T=$(mktemp)
  echo 'fcl-ops ALL=(root) NOPASSWD: /opt/firecrawl/bin/fcl-ops' > "$T"
  visudo -cf "$T" >/dev/null && install -m 0440 "$T" /etc/sudoers.d/fcl-ops
  rm -f "$T"
  if [ -f /etc/ssh/sshd_config.d/10-hardening.conf ] && ! grep -qw fcl-ops /etc/ssh/sshd_config.d/10-hardening.conf; then
    sed -i 's/^AllowUsers .*/& fcl-ops/' /etc/ssh/sshd_config.d/10-hardening.conf
  fi
  # a second layer behind the key's "restrict": no terminal or forwarding for this user, whatever the key says
  printf 'Match User fcl-ops\n    AuthenticationMethods publickey\n    PermitTTY no\n    X11Forwarding no\n    AllowTcpForwarding no\n    AllowAgentForwarding no\n    AllowStreamLocalForwarding no\n    PermitTunnel no\n    PermitUserRC no\n' \
    > /etc/ssh/sshd_config.d/20-fcl-ops.conf
  sshd -t && systemctl reload ssh
  install -d -m 0700 /var/lib/fcl-ops-state
  OPS_CLIENT=${FC_OPS_CLIENT:-ops}
  if ! "$DEST/bin/fcl" key list | grep -qx "$OPS_CLIENT"; then
    # the agent's API key is parked for one fcl-ops key-handoff call; it is never shown here
    ( umask 077; "$DEST/bin/fcl" key add "$OPS_CLIENT" | grep -o 'fc-[0-9a-f]\{32\}' > /var/lib/fcl-ops-state/handoff.key )
    echo "  API key for '$OPS_CLIENT' created and parked for fcl-ops key-handoff"
  fi
  echo "  fcl-ops: key from $FC_OPS_FROM only, whitelisted commands only"
else
  if id fcl-ops >/dev/null 2>&1; then userdel fcl-ops; echo "  removed the fcl-ops user"; fi
  rm -rf /var/lib/fcl-ops /usr/local/bin/fcl-ops /etc/sudoers.d/fcl-ops /etc/ssh/sshd_config.d/20-fcl-ops.conf
  if [ -f /etc/ssh/sshd_config.d/10-hardening.conf ] && grep -qw fcl-ops /etc/ssh/sshd_config.d/10-hardening.conf; then
    sed -i 's/ fcl-ops$//' /etc/ssh/sshd_config.d/10-hardening.conf && sshd -t && systemctl reload ssh
  fi
  echo "  off (FC_OPS_KEY not set)"
fi

# ------------------------------------------------------------------ automatic updates
step "automatic updates (docs/operations.md)"
install -m 0644 "$SRC/host/fcl-update.service" /etc/systemd/system/fcl-update.service
install -m 0644 "$SRC/host/fcl-update.timer" /etc/systemd/system/fcl-update.timer
systemctl daemon-reload
if [ "${FC_AUTO_UPDATE:-weekly}" = off ]; then
  systemctl disable --now fcl-update.timer >/dev/null 2>&1 || true
  echo "  off (FC_AUTO_UPDATE=off); run by hand with: sudo fcl update"
else
  systemctl enable --now fcl-update.timer >/dev/null 2>&1
  echo "  weekly, Sundays 05:00: test, apply, test again, roll back on failure (sudo fcl update --check to preview)"
fi

# ------------------------------------------------------------------ host stats for a dashboard (optional)
step "host stats: Glances (docs/operations.md)"
GLANCES_VERSION=4.5.10   # API v4; Glances 5 changed the API
if [ -n "${FC_GLANCES_FROM:-}" ]; then
  apt-get -y -q install python3-venv >/dev/null
  id glances >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin glances
  [ -x /opt/glances/bin/python ] || python3 -m venv /opt/glances
  if [ "$(/opt/glances/bin/python -c 'import importlib.metadata as m; print(m.version("glances"))' 2>/dev/null)" != "$GLANCES_VERSION" ]; then
    /opt/glances/bin/pip install -q --disable-pip-version-check "glances[web]==$GLANCES_VERSION"
  fi
  cat > /etc/systemd/system/glances.service <<UNIT
[Unit]
Description=Glances host stats (REST API only, for a status dashboard)
After=network-online.target
Wants=network-online.target

[Service]
User=glances
Group=glances
Environment=HOME=/tmp
# process names and command lines, and container details, stay off the network
ExecStart=/opt/glances/bin/glances -w --disable-webui -B 0.0.0.0 -p 61208 --disable-plugin processlist,containers
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable glances >/dev/null 2>&1
  systemctl restart glances
  WANT=" $(echo "$FC_GLANCES_FROM" | tr ',' ' ') "
  for a in $(ufw status | awk '$1 == "61208/tcp" && $2 == "ALLOW" {print $3}'); do
    [[ "$WANT" == *" $a "* ]] || ufw delete allow from "$a" to any port 61208 proto tcp >/dev/null
  done
  for a in $WANT; do ufw allow from "$a" to any port 61208 proto tcp comment 'Glances host stats' >/dev/null; done
  echo "  Glances $GLANCES_VERSION on port 61208, open to:$WANT (ufw denies everything else, containers included)"
else
  if [ -f /etc/systemd/system/glances.service ]; then
    systemctl disable --now glances >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/glances.service; systemctl daemon-reload
    rm -rf /opt/glances
    id glances >/dev/null 2>&1 && userdel glances
    for a in $(ufw status | awk '$1 == "61208/tcp" && $2 == "ALLOW" {print $3}'); do
      ufw delete allow from "$a" to any port 61208 proto tcp >/dev/null
    done
    echo "  removed Glances"
  else
    echo "  off (FC_GLANCES_FROM not set)"
  fi
fi

# ------------------------------------------------------------------ build and start
step "build and start (the first build takes 5-20 minutes)"
# Our own images are always rebuilt (cheap when unchanged). Firecrawl's two are built only when their pinned version
# isn't on disk yet: their upstream Dockerfiles start from unpinned Docker Hub tags, and every build would ask
# Docker Hub about them, which counts against its anonymous rate limit.
BUILD=(frontdoor stealth-browser)
docker image inspect "local/playwright-service:$PIN_PLAYWRIGHT_SERVICE_TAG" >/dev/null 2>&1 || BUILD+=(playwright-service)
docker image inspect "local/nuq-postgres:$PIN_NUQ_TAG" >/dev/null 2>&1 || BUILD+=(nuq-postgres)
"$DEST/bin/fcl" compose build -q "${BUILD[@]}"
"$DEST/bin/fcl" up --remove-orphans
# The gateway mounts nginx.conf and the certificate as single files. A new copy is a new file, which a running
# container never sees (not even on reload), so recreate the gateway whenever either has changed.
GW_SUM=$(cat "$DEST/gateway/nginx.conf" "$DEST/tls/server.crt" | sha256sum | cut -c1-16)
if [ "$(cat "$DEST/.gateway.sum" 2>/dev/null)" != "$GW_SUM" ]; then
  "$DEST/bin/fcl" compose up -d --force-recreate --no-deps gateway
  echo "$GW_SUM" > "$DEST/.gateway.sum"
fi
printf '  waiting for the services to be healthy'
for _ in $(seq 1 60); do
  bad=$("$DEST/bin/fcl" compose ps --format '{{.Service}} {{.Health}}' | awk '$2 != "" && $2 != "healthy"' | wc -l)
  [ "$bad" = 0 ] && break
  printf '.'; sleep 5
done
echo
"$DEST/bin/fcl" compose ps --format 'table {{.Service}}\t{{.Status}}'

# ------------------------------------------------------------------ Tailscale (optional)
if [ "$TAILSCALE" = 1 ]; then
  step "Tailscale"
  if ! command -v tailscale >/dev/null 2>&1; then
    install -d -m 0755 /usr/share/keyrings
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$VERSION_CODENAME.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
    apt-get update -q && apt-get -y -q install tailscale >/dev/null
  fi
  ufw allow in on tailscale0 to any port 443 proto tcp comment 'firecrawl-local over Tailscale' >/dev/null
  ufw allow 41641/udp comment 'Tailscale direct connections' >/dev/null
  echo "  Open the link below and approve this machine (nothing else is needed on the tailnet)."
  tailscale up --hostname="$FC_HOSTNAME" --accept-dns=false --netfilter-mode=nodivert
  tailscale set --auto-update
  tailscale serve --bg --https=443 "https+insecure://$FC_LAN_IP:443"
fi

# ------------------------------------------------------------------ check
if [ "$SMOKE" = 1 ]; then
  step "smoke test"
  "$DEST/bin/fcl" smoke || warn "some smoke checks failed (see above); sudo fcl smoke runs them again"
fi

step "done"
"$DEST/bin/fcl" status
cat <<EOF

Next:
  - Copy $DEST/tls/ca.crt to each computer that uses the LAN address (not needed over Tailscale).
  - Set up your AI clients: docs/mcp.md.  Add keys per client: sudo fcl key add <name>.
$( [ "$NEW_KEY" = 1 ] && echo "  - Store the API key printed above now; it is not shown again." )
EOF
