"""Where the benchmark finds the server and its key: the same settings as clients/firecrawl-local-mcp.

Environment variables win; otherwise ~/.config/firecrawl-local/client.env is read. The endpoint is FIRECRAWL_URL, or
FIRECRAWL_MCP_URL without its /mcp. The key is FIRECRAWL_API_KEY, the macOS Keychain item FIRECRAWL_KEYCHAIN
("service/account", default firecrawl-local/<user>), or the key file (default ~/.config/firecrawl-local/api_key).
"""
import getpass, os, ssl, subprocess
from pathlib import Path

CONF_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "firecrawl-local"
NAMES = ("FIRECRAWL_URL", "FIRECRAWL_MCP_URL", "FIRECRAWL_KEYCHAIN", "FIRECRAWL_KEY_FILE", "FIRECRAWL_CA")


def settings():
    s = {}
    f = CONF_DIR / "client.env"
    if f.exists():
        for line in f.read_text().splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k in NAMES:
                s[k] = v.strip().strip('"').strip("'")
    s.update({k: os.environ[k] for k in NAMES if os.environ.get(k)})
    return s


def endpoint(override=None):
    if override:
        return override.rstrip("/")
    s = settings()
    url = s.get("FIRECRAWL_URL") or (s.get("FIRECRAWL_MCP_URL") or "").removesuffix("/mcp")
    if not url:
        raise SystemExit("set FIRECRAWL_URL (or FIRECRAWL_MCP_URL) in ~/.config/firecrawl-local/client.env, "
                         "or pass --endpoint")
    return url.rstrip("/")


def api_key():
    if os.environ.get("FIRECRAWL_API_KEY"):
        return os.environ["FIRECRAWL_API_KEY"].strip()
    s = settings()
    kc = s.get("FIRECRAWL_KEYCHAIN") or f"firecrawl-local/{getpass.getuser()}"
    service, _, account = kc.partition("/")
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-a", account, "-w"],
                           capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    kf = Path(s.get("FIRECRAWL_KEY_FILE") or CONF_DIR / "api_key").expanduser()
    if kf.exists():
        return kf.read_text().strip()
    raise SystemExit("no API key: see docs/mcp.md (Keychain, key file or FIRECRAWL_API_KEY)")


def ssl_context(url):
    """The server's local CA for LAN addresses; Tailscale names have a public certificate."""
    ca = Path(settings().get("FIRECRAWL_CA") or CONF_DIR / "ca.crt").expanduser()
    if ".ts.net" not in url and ca.exists():
        return ssl.create_default_context(cafile=str(ca))
    return ssl.create_default_context()
