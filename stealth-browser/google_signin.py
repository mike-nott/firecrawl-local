"""Sign the server's Google account in, by hand, in the server's own browser.

Run through `bin/fcl google-signin`. Starts a virtual screen shared over VNC (one-time password, printed below),
opens Camoufox with the same fixed identity the search pages use, and waits for someone to sign in through a VNC
viewer (on a Mac: Finder > Go > Connect to Server > vnc://<server LAN IP>:5900). Then it runs one test search, saves
only Google's cookies to /state/google-session.json and exits. The Google password is typed into Google's own page;
nothing here sees it.
"""
import asyncio, os, re, secrets, string, subprocess, sys, time, urllib.parse

from camoufox.async_api import AsyncCamoufox

from app import FC_LANG, FC_LANG_BASE, FC_REGION, GOOGLE_SESSION, ensure_socs, google_context, log, organic_gotos, save_google_session

DISPLAY = ":99"
WAIT_S = 15 * 60
SIGNIN_URL = ("https://accounts.google.com/ServiceLogin?hl=" + FC_LANG + "&continue="
              + urllib.parse.quote(f"https://www.google.com/?hl={FC_LANG_BASE}", safe=""))
TEST_URL = f"https://www.google.com/search?q=wikipedia&hl={FC_LANG_BASE}&gl={FC_REGION.lower()}"
VNC_HOST = os.environ.get("FC_LAN_IP") or "<server LAN IP>"


def start_screen() -> list[subprocess.Popen]:
    procs = [subprocess.Popen(["Xvfb", DISPLAY, "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)]
    time.sleep(1.5)
    pw = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(8))  # VNC uses 8 characters
    passfile = "/tmp/vncpass"
    subprocess.run(["x11vnc", "-storepasswd", pw, passfile], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs.append(subprocess.Popen(["x11vnc", "-display", DISPLAY, "-rfbport", "5900", "-rfbauth", passfile,
                                   "-forever", "-shared", "-noxdamage", "-quiet"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    os.environ["DISPLAY"] = DISPLAY
    print(f"\n  Connect a VNC viewer to:  vnc://{VNC_HOST}:5900   (Mac: Finder > Go > Connect to Server)", flush=True)
    print(f"  One-time password:  {pw}\n", flush=True)
    return procs


async def main() -> int:
    procs = start_screen()
    try:
        async with AsyncCamoufox(headless=False, os="windows", geoip=True, locale=FC_LANG, block_webrtc=True) as browser:
            ctx = await google_context(browser)
            await ensure_socs(ctx)
            page = await ctx.new_page()
            await page.goto(SIGNIN_URL, wait_until="domcontentloaded")
            print(f"  Waiting up to {WAIT_S // 60} minutes for the sign-in to finish...", flush=True)
            end = time.monotonic() + WAIT_S
            signed_in = False
            while time.monotonic() < end:
                names = {c["name"] for c in await ctx.cookies("https://www.google.com")}
                host = re.sub(r"^https?://([^/]+).*", r"\1", page.url if not page.is_closed() else "")
                if "SID" in names and host.startswith("www.google."):
                    signed_in = True
                    break
                if page.is_closed():
                    page = await ctx.new_page()
                    await page.goto(SIGNIN_URL, wait_until="domcontentloaded")
                await asyncio.sleep(2)
            if not signed_in:
                print("  Not signed in within the time limit; nothing saved.", flush=True)
                return 1
            await asyncio.sleep(3)
            await page.goto(TEST_URL, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)
            html = await page.content()
            gotos = organic_gotos(html)
            results = len(re.findall(r"<h3", html))
            await save_google_session(ctx)
            log(event="google_signin_saved", results=results, goto_links=len(gotos))
            if gotos:
                print(f"  Signed in, but the test search still shows {len(gotos)} /goto links of {results} results.", flush=True)
                print("  Session saved anyway; search will use the slow fallback for those.", flush=True)
                return 2
            print(f"  Signed in. Test search: {results} results, all with real links. Session saved to {GOOGLE_SESSION}.", flush=True)
            return 0
    finally:
        for p in reversed(procs):
            p.terminate()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
