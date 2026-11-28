FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        passwd \
        util-linux \
    && rm -rf /var/lib/apt/lists/*

# Create dedicated non-root user for optional CLI backends (privilege drop via runuser)
RUN useradd -m -s /bin/bash assistant

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY app ./app
COPY plugins ./plugins
COPY workspace_template ./workspace_template
COPY scripts ./scripts

RUN pip install --no-cache-dir . \
    && mkdir -p /app/data /app/private_overlay

COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3).read()"]

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
