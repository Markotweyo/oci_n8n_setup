# AI-Powered Global Trade Compliance & Tariff Engineering API

FastAPI + SQLite/FTS5 + LangGraph + Gemini. GRI 1-6 customs classification with audit trails, deterministic stacked-duty
engineering, FTA/origin-document validation and EAR/ECCN screening.

> **Not legal advice.** Tariff, Chapter 99, FTA and export-control rules change constantly. The `--seed-sample` dataset is
> **illustrative only** (ruling numbers are prefixed `SAMPLE-`, notes are paraphrases). Ingest the official data for real use,
> and verify policy switches in `.env` (de minimis, FTA sunsets, MPF) before relying on any output.

## Quick start

**Easiest (macOS / Linux):** `bash run_local.sh`  -  **Windows:** double-click `run_local.bat`.
Either creates a virtualenv, installs dependencies, ingests the configured source datasets, prints a local API key and starts the server at
http://127.0.0.1:8000/docs. Requires Python 3.10+. Add `GEMINI_API_KEY` to `.env` and restart to enable LLM-backed
classification. Run offline tests with `python -m pytest -q`.

Manual steps:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                      # add GEMINI_API_KEY for LLM-backed classification
python -m app.ingestion.ingest --data-dir ../../export-control-etl --db ./data/tariffflow_mvp.sqlite
python -m scripts.create_key --owner acme --tier pro              # prints an API key once
uvicorn app.main:app --reload                                      # docs at http://localhost:8000/docs
```

## Data files (`DATA_DIR`, `.json`, `.jsonl` or `.csv`; each found dataset replaces its tables)

| File stem | Content | Key fields (aliases accepted) |
|---|---|---|
| `htsdata` / `hts*` | USITC HTS export, **in schedule order** | `htsno, indent, description, general, special, other, units, footnotes` |
| `notes` / `legal_notes` | Section/Chapter notes | `scope, ref (XI or 61), number, text` (nested `{"chapter":"61","notes":[...]}` also works) |
| `ch99` | Chapter 99 overlays | `ch99_code, description, hts_prefixes, origin_countries, exclude_origins, ad_valorem_pct, effective_date, expiry_date, blocks_de_minimis, supersedes` |
| `cross_rulings` | CROSS rulings | `ruling_number, hts_code, title, summary` |
| `eccn` | Commerce Control List | `eccn, category, group, description, control_reasons, license_exceptions, technical_parameters` |
| `csl_entities` / `csl` | Trade.gov Consolidated Screening List | `_id` or `id`, `source`, `entity_number`, `type`, `name`, `alt_names`, `addresses`, `programs`, `source_list_url` |

Ingestion searches recursively under `--data-dir`. It computes `indent_level`, `parent_code`, `is_leaf`, parses
`general/special/other` rates, builds FTS indexes, and bumps `dataset_version` to invalidate cached audit trails.
Use files with the schemas above; unsupported or empty files are not treated as legal data.

## Endpoints

Free (no key, zero LLM cost, per-IP rate limit): `GET /v1/free/hts/search?q=`, `GET /v1/free/hts/{code}`,
`GET /v1/free/csl/search?q=`, `POST /v1/free/duty-stacker`, `GET /v1/free/fta-check?hts_code=&origin=&destination=`.

Pro/Enterprise (`X-API-Key`): `POST /v1/classify`, `POST /v1/classify/batch` (<=25), `POST /v1/tariff-engineer`,
`POST /v1/export-screen`, `GET /v1/usage`. Plus `GET /health`.

Frontend adapters also expose public `GET /v1/status`, `GET /v1/hs-codes/search`, `GET /v1/hs-codes/{code}`,
`POST /v1/validate`, `POST /v1/duty/estimate`, and `GET /v1/tariff/changes`; API-key-scoped
`GET/POST/DELETE /v1/watchlist` and `GET/POST /v1/webhooks`. The change feed intentionally returns an empty
`data_gap` response until dated tariff snapshots are ingested. Webhook subscriptions are stored per API key, but
delivery is unavailable until a tariff-change event source exists. No `/admin/keys` HTTP route is exposed; create
keys locally with `python -m scripts.create_key --owner local --tier pro`.

```bash
KEY=tcp_...
# 1) first call may pause with questions instead of guessing
curl -s localhost:8000/v1/classify -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"product":{"description":"Men'"'"'s knitted crew-neck short-sleeve T-shirt"}}'
# -> {"status":"NEEDS_CLARIFICATION","clarification_questions":[...],"answer_template":{"<question text>":""}}

# 2) resubmit the same request with answers (keys = question text from answer_template)
curl -s localhost:8000/v1/classify -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"product":{"description":"Men'"'"'s knitted crew-neck short-sleeve T-shirt"},
       "clarification_answers":{"What is the percentage by weight of cotton vs. polyester?":"100% cotton"}}'

# 3) tariff engineering across origins, with origin documents
curl -s localhost:8000/v1/tariff-engineer -H "X-API-Key: $KEY" -H 'content-type: application/json' -d '{
  "product":{"description":"Men'"'"'s knitted cotton T-shirt"}, "hts_code_override":"6109.10.00.04",
  "candidate_origins":["CN","VN","MX","KE"], "customs_value_usd":5000, "quantity":200, "weight_kg":50,
  "origin_documents":{"KE":{"certificate_of_origin":"AGOA-123","program":"AGOA","issue_date":"2026-01-01",
                            "expiry_date":"2027-01-01","regional_value_content_pct":42}}}'
```

## Design notes

* **Stateless clarification interrupt.** The LangGraph run ends at `request_clarification` with `NEEDS_CLARIFICATION`; the client
  re-posts with `clarification_answers`. No server-side session state, and every outcome is cacheable.
* **LLM output is never trusted blindly.** Cited notes/rulings must exist in the retrieved set (others are discarded and
  lowered in confidence); GRI 1 headings must be among retrieved candidates; **GRI 3(c) is computed in Python** as
  `max(valid_headings)` (also the fallback if the model picks an invalid heading); the final code must exist in `hts_nodes`
  with `is_leaf = 1`, otherwise the status is `VALIDATION_FAILED`.
* **Models.** Gemini Interactions API, with stateless requests and JSON-schema outputs. Defaults are
  `gemini-3.5-flash-lite` for extraction/gap detection and each GRI 6 level, and `gemini-helium` for GRI 1/2,
  GRI 3 and ECCN parameter comparison. Set `FLASH_MODEL` or `PRO_MODEL` in `.env` to override; restart the service
  after changing model settings. If a Flash drill-down answer is below `GRI6_ESCALATION_CONFIDENCE` (or invalid),
  that level is re-run on Pro.
* **Confidence** is deterministic: mean of per-step model confidences, minus penalties (unresolved gaps, 3(c), failed
  validation, discarded citations), plus a small bonus when a retrieved ruling agrees with the final code.
* **Duties** (`tariff_stacker.py`): MFN (or Column 2 for CU/KP/RU/BY), rate inheritance from the 8-digit parent to 10-digit lines,
  ad valorem / specific / compound rates, Chapter 99 overlays matched by HTS prefix + origin + destination + dates,
  `supersedes` handling (e.g. Section 232 displaces reciprocal), de minimis, MPF. Zero LLM math.
* **Metering.** Atomic monthly quota reservation (`BEGIN IMMEDIATE`) per LLM-backed cache miss (1 unit; batch = 1 per unique
  miss; refunded on failure). Cache hits (SHA-256 of the canonicalised request + dataset version) are free and tracked
  as `estimated_llm_tokens_saved` in `/v1/usage`. `/v1/tariff-engineer` shares the `/v1/classify` cache.
* **Postgres migration path.** All SQL lives in `app/database.py` repositories: `parent_code`/`full_path` -> `ltree`;
  `*_fts` -> `tsvector` GIN or `pgvector` embeddings; quota reservation -> single `UPDATE ... RETURNING`.

## Known limits (by design for an MVP)

* Rules of origin are screened with programme-level defaults (RVC thresholds); product-specific rules (tariff shift,
  yarn-forward, labour value content) still need review.
* The Commerce Country Chart is simplified and Entity List / end-user screening is **not** performed.
* Policy switches that change often live in `.env`: `DE_MINIMIS_*`, `FTA_SUNSETS` (e.g. AGOA/GSP authorization), `MPF_*`.

## Load the datasets in this workspace

From `trade-compliance-platform\trade-compliance-platform`, the supplied `.env.example` defaults to
`DATA_DIR=../../export-control-etl` and `DATABASE_PATH=./data/tariffflow_mvp.sqlite`. Copy it to `.env`, then run
`run_local.bat` (Windows) or `./run_local.sh`.
The launcher re-ingests the configured source directory before starting the API. To ingest manually:

```powershell
python -m app.ingestion.ingest --data-dir ..\..\export-control-etl --db .\data\trade_compliance.db
$env:DATABASE_PATH = ".\data\trade_compliance.db"
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The workspace includes an HTS snapshot, CCL/ECCN CSV, and CSL CSV. CSL name/alias search is available at
`GET /v1/free/csl/search?q=...`; these are potential matches, not identity determinations. The following inputs are
deliberately not applied to duty or legal decisions:

* `additional_duties.csv` lacks product-scope HTS prefixes and cannot safely populate Chapter 99 overlays. Duty-stack
  responses warn when no Chapter 99 data is loaded.
* The EU duty files are aggregated HS6 ranges, while the current duty engine calculates exact US HTSUS duties only.
* `cross_rulings_combined.csv` has `messages,split` columns rather than ruling records, so ingestion skips it.
* The `country_chart.csv` export currently contains only its header. Country-chart logic remains simplified, and the CSL
  search is not an end-user screen in `/v1/export-screen`.

The local HTS dataset is a convenience snapshot identified as `2026-10-01`, not a live feed. Refresh and verify official
rates, Chapter 99 measures, policy settings, and export-control requirements before using this MVP for transactions.

## Container deployment

The Docker Compose setup builds a non-root API container, mounts the source datasets read-only, stores SQLite state in a
persistent named volume, ingests on startup, and exposes `/health` on port 8000. From this project directory:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Set GEMINI_API_KEY and any policy/CORS overrides in .env.
docker compose up --build -d
docker compose exec api python -m scripts.create_key --owner deployment --tier pro
curl http://localhost:8000/health
```

For another host, set `SOURCE_DATA_DIR` to the mounted dataset directory and persist
`/var/lib/trade-compliance-platform`. SQLite is configured for one worker; use a single instance with persistent storage.
This packages the MVP for deployment but does not deploy it to a hosting provider. Do not use an ephemeral container
filesystem for the database.
