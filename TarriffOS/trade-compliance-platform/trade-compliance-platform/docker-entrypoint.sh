#!/bin/sh
set -eu

mkdir -p "$(dirname "$DATABASE_PATH")"

case "${AUTO_INGEST:-true}" in
    1|true|TRUE)
        if [ ! -d "$DATA_DIR" ]; then
            echo "Configured data directory does not exist: $DATA_DIR" >&2
            exit 1
        fi
        python -m app.ingestion.ingest --data-dir "$DATA_DIR" --db "$DATABASE_PATH"
        ;;
esac

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers "${WEB_CONCURRENCY:-1}"
