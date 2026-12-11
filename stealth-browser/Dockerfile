# Camoufox (anti-detect Firefox) implementing Firecrawl's playwright-service contract.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    XDG_CACHE_HOME=/opt/cache PLAYWRIGHT_BROWSERS_PATH=/opt/cache/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends tini xvfb x11vnc ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
# Chromium (Playwright's build, the version pinned by its playwright release) is for Chrome-style identities only:
# iPhone/Pixel emulation, Googlebot, Bingbot and free-form Chrome user agents (step 9).
RUN pip install -r /app/requirements.txt \
    && playwright install-deps firefox chromium \
    && playwright install chromium \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /opt/cache /state \
    && chown -R app:app /opt/cache /state \
    # camoufox and its fingerprint packages write into their package folders
    && for d in camoufox fpgen browserforge; do \
         p=/usr/local/lib/python3.12/site-packages/$d; [ -d "$p" ] && chown -R app:app "$p"; done; true

USER app
# Downloads the browser build pinned by this camoufox release, plus the GeoIP database.
RUN python -m camoufox fetch && python -m camoufox version > /opt/cache/camoufox-version.txt 2>&1 || true \
    && test -n "$(ls -A /opt/cache/camoufox)"

# google_signin.py: the by-hand Google sign-in (bin/fcl google-signin); the scrape service never runs x11vnc.
COPY --chown=app:app app.py google_signin.py /app/
WORKDIR /app
EXPOSE 3000
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/app.py"]
