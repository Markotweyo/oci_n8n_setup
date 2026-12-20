#!/usr/bin/env bash
# One-command local start (macOS / Linux). Creates .venv, installs deps, loads sample data if needed, starts the API.
set -e
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install -q -r requirements.txt
[ -f .env ] || cp .env.example .env
.venv/bin/python -m app.ingestion.ingest --seed-sample
if [ ! -f .initialized ]; then
  echo; echo "Demo API key (pro tier):"; .venv/bin/python -m scripts.create_key --owner demo --tier pro
  touch .initialized
fi
echo "Docs: http://127.0.0.1:8000/docs   (add GEMINI_API_KEY to .env for the AI endpoints)"
exec .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
