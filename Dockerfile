# erfaert web app.  Build:  docker build -t erfaert .
# Run:  docker run -p 8080:8080 -e ANTHROPIC_API_KEY erfaert   (passes the key from your shell)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml README.md LICENSE DATA_LICENSE.md ./
COPY src ./src
RUN pip install ".[web]"

# The prebuilt road network (derived from Vegagerðin data, CC BY 4.0; see DATA_LICENSE.md).
COPY data/network.json.gz ./data/network.json.gz

# Don't run as root.
RUN useradd --create-home --uid 10001 app
USER app

ENV HOST=0.0.0.0 \
    PORT=8080 \
    ERFAERT_NETWORK=/app/data/network.json.gz
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health', timeout=4)"

CMD ["erfaert-web"]
