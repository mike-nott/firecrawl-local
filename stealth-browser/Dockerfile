# Camoufox (anti-detect Firefox) implementing Firecrawl's playwright-service contract.
# Versions come from pins.env through build args (compose.yaml).
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}
ARG CAMOUFOX_VERSION=0.5.9
ARG PLAYWRIGHT_VERSION=1.62.0

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    XDG_CACHE_HOME=/opt/cache PLAYWRIGHT_BROWSERS_PATH=/opt/cache/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends tini xvfb x11vnc ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
# Chromium (Playwright's build, the version pinned by its playwright release) is for Chrome-style identities only:
# iPhone/Pixel emulation, Googlebot, Bingbot and free-form Chrome user agents (step 9).
RUN pip install "camoufox[geoip]==${CAMOUFOX_VERSION}" "playwright==${PLAYWRIGHT_VERSION}" -r /app/requirements.txt \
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
