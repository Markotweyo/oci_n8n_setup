FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir -r requirements.txt
ENV PATH="/opt/venv/bin:${PATH}"

COPY app ./app
COPY scripts ./scripts
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /var/lib/trade-compliance-platform /source \
    && chown -R app:app /var/lib/trade-compliance-platform \
    && chmod 0555 /usr/local/bin/docker-entrypoint.sh

ENV DATABASE_PATH=/var/lib/trade-compliance-platform/trade_compliance.db \
    DATA_DIR=/source \
    PORT=8000 \
    WEB_CONCURRENCY=1 \
    AUTO_INGEST=true

USER 10001:10001
EXPOSE 8000
VOLUME ["/var/lib/trade-compliance-platform"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).read()" || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
