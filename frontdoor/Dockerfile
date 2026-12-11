# Front door for the self-hosted Firecrawl (standard library only).
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}
ENV PYTHONUNBUFFERED=1
RUN useradd --create-home --uid 10002 app && mkdir -p /data && chown app:app /data
COPY --chown=app:app frontdoor.py llm.py /app/
USER app
EXPOSE 8080
CMD ["python", "/app/frontdoor.py"]
