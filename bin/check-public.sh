#!/bin/bash
# check-public.sh: refuse to publish private details. Scans every file git tracks or has staged, and the commit
# history's author/committer addresses. Run before every push; install as a pre-commit hook with:
#   ln -sf ../../bin/check-public.sh .git/hooks/pre-commit
# Extra private words go in local/denylist.txt (git-ignored): one Python regex per line, case-sensitive unless the
# line starts with (?i). Exit code 1 if anything is found.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
ALLOWED_EMAIL=${ALLOWED_EMAIL:-$(git config user.email)}
PY=$(cat <<'EOF'
import ipaddress, re, subprocess, sys
from pathlib import Path

allowed_email = sys.argv[1]
files = [f for f in sys.stdin.read().split("\0") if f]
problems = []

deny = []
d = Path("local/denylist.txt")
if d.exists():
    for line in d.read_text().splitlines():
        if line.strip() and not line.startswith("#"):
            deny.append(re.compile(line.strip()))

IP = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?(?![\d.])")
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]
OK_NETS = [ipaddress.ip_network(n) for n in ("172.30.0.0/16",)]  # this project's own Docker networks
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")
OK_EMAIL = re.compile(r"@(example\.(com|org|net)|users\.noreply\.github\.com)$|^git@github\.com$", re.I)
TSNET = re.compile(r"\b([\w-]+)\.ts\.net\b")
SECRET = re.compile(r"\bfc-[0-9a-f]{32}\b|\bfc-selfhost-[0-9a-f]+|\bsk-[A-Za-z0-9_-]{20,}|\btvly-[A-Za-z0-9_-]{16,}"
                    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bghp_[A-Za-z0-9]{30,}|\bxox[abp]-[A-Za-z0-9-]{10,}")
BINARY_OK = {".png", ".jpg", ".svg"}

for f in files:
    p = Path(f)
    if not p.is_file():
        continue
    raw = p.read_bytes()
    if b"\0" in raw[:4096]:
        if p.suffix.lower() not in BINARY_OK:
            problems.append(f"{f}: binary file (check it by hand, then allow its type here)")
        continue
    for n, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
        where = f"{f}:{n}"
        for m in IP.finditer(line):
            try:
                ip = ipaddress.ip_address(m.group(1))
            except ValueError:
                continue
            is_base = m.group(2) is not None and any(m.group(0) == str(net) for net in PRIVATE)  # e.g. 10.0.0.0/8
            if any(ip in net for net in PRIVATE) and not any(ip in net for net in OK_NETS) and not is_base:
                problems.append(f"{where}: private address {m.group(0)}")
        for m in EMAIL.finditer(line):
            if not OK_EMAIL.search(m.group(0)) and m.group(0) != allowed_email:
                problems.append(f"{where}: email address {m.group(0)}")
        for m in TSNET.finditer(line):
            if m.group(1) not in ("example", "your-tailnet"):
                problems.append(f"{where}: tailnet name {m.group(0)}")
        if SECRET.search(line):
            problems.append(f"{where}: looks like a key or secret")
        for rx in deny:
            if rx.search(line) or rx.search(f):
                problems.append(f"{where}: matches a private word (local/denylist.txt)")

for fmt in ("%ae", "%ce"):
    r = subprocess.run(["git", "log", "--all", f"--format={fmt}"], capture_output=True, text=True)
    for addr in sorted(set(r.stdout.split())):
        if addr != allowed_email:
            problems.append(f"git history: commit address {addr}")

if problems:
    print("check-public: NOT safe to publish:")
    for x in problems:
        print("  " + x)
    sys.exit(1)
print(f"check-public: {len(files)} files clean; history uses only {allowed_email}"
      + ("" if deny else " (no local/denylist.txt: private words not checked)"))
EOF
)
git ls-files -z --cached | python3 -I -c "$PY" "$ALLOWED_EMAIL"
