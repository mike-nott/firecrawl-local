# Front door for the self-hosted Firecrawl (standard library only).
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONUNBUFFERED=1
RUN useradd --create-home --uid 10002 app && mkdir -p /data && chown app:app /data
COPY --chown=app:app frontdoor.py /app/frontdoor.py
USER app
EXPOSE 8080
CMD ["python", "/app/frontdoor.py"]
