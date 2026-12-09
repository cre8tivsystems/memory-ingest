# memory-ingest web interface
#   docker run -p 127.0.0.1:8765:8765 -v memory-ingest:/data -v /path/to/exports:/imports:ro \
#     ghcr.io/cre8tivsystems/memory-ingest
FROM python:3.12-slim

LABEL org.opencontainers.image.title="memory-ingest" \
      org.opencontainers.image.description="Turn AI chat exports into reviewed long-term memories for MCP memory servers" \
      org.opencontainers.image.source="https://github.com/cre8tivsystems/memory-ingest" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY memory_ingest ./memory_ingest
RUN pip install ".[web]" \
 && useradd --system --uid 10001 --home-dir /data memoryingest \
 && mkdir -p /data /imports \
 && chown memoryingest /data

USER memoryingest
ENV MEMORY_INGEST_DB=/data/memory-ingest.db \
    MEMORY_INGEST_IMPORT_DIR=/imports
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/health')"]

# Inside the container it listens on all interfaces; publish it on 127.0.0.1 only, or set
# MEMORY_INGEST_UI_TOKEN before exposing it to a network.
CMD ["memory-ingest", "serve", "--host", "0.0.0.0", "--port", "8765"]
