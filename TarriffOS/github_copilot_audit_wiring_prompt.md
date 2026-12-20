# GitHub Copilot Prompt: Audit, Data Check & Full-Stack Wiring (TariffFlow)

Copy and paste everything below the line into **GitHub Copilot Chat** (Agent mode recommended) from the root folder that contains both your FastAPI backend folder(s) and your frontend folder (`tariffflow-web/`).

---

## PROMPT

You are my senior full-stack engineer. I have both my **FastAPI backend** folder(s) and my **React/Vite frontend** folder (`src/TariffLayerWeb.jsx`) open in this workspace. Do not rebuild the tariff engine from scratch—your job is to audit both sides, verify all data and endpoints, and wire the frontend directly to the real FastAPI backend.

### Step 1 — Audit Both Repositories & Data
1. Inspect the backend directory structure, `main.py` (or app entrypoint), routers, database models, SQLite/FTS5 tables, and environment variables (`.env` / `.env.example`).
2. List **every existing FastAPI endpoint**, its HTTP method, request/response schema, and auth requirements.
3. Audit the **loaded tariff data** (US HTS, Chapter 99 / Section 301 & 232, rulings, legal notes, UK Global Tariff, EU TARIC, etc.).
   - Report clearly: **What data is already ingested and queryable?**
   - Report clearly: **What additional data do I still need to ingest** to support every feature in the frontend (e.g., UK/EU tariff snapshots, Chapter 99 exclusions, CBP CROSS / EBTI rulings, historical tariff change snapshots)?
4. Inspect `src/TariffLayerWeb.jsx` and list every feature and mock/helper function currently being used (`API_CONFIG`, `buildClassificationResult`, `SAMPLE_HTS_DB`, `SAMPLE_TARIFF_CHANGES`, `bulkRows`, `partsLibrary`, `classificationHistory`, `webhooks`, etc.).

Output this audit as a concise summary table before making edits, then proceed automatically to Step 2.

---

### Step 2 — Ensure All Available Backend Data Is Exposed & Endpoints Work
1. Verify CORS is configured in FastAPI to allow requests from the local Vite dev server (e.g., `http://localhost:5173` and `http://127.0.0.1:5173`).
2. Ensure all core endpoints are implemented, returning real data (never silent zeros or fake rates—return explicit `null` or `data_gap` warnings when a jurisdiction like UK/EU has no data loaded):
   - `GET /health` or `GET /v1/status` (dataset revision, loaded jurisdictions, sync timestamp)
   - `POST /v1/classify` (4-round GRI reasoning, confidence score, `clarifying_question`, carrier-ready description, duty stack, rulings)
   - `GET /v1/hs-codes/search` and `GET /v1/hs-codes/{code}` (or equivalent HTS lookup endpoint)
   - `POST /v1/validate` (HS/HTS code validation)
   - `POST /v1/duty/estimate` and/or `POST /v1/landed-cost`
   - `GET /v1/tariff/changes` (real diff/change feed)
   - `POST /v1/bulk/jobs`, `GET /v1/bulk/jobs/{id}`, `GET /v1/bulk/jobs/{id}/rows`, `PATCH /v1/bulk/jobs/{id}/rows/{row_id}`, `GET /v1/bulk/jobs/{id}/export.csv` (or map to existing `/v1/classify/batch`)
   - `GET /v1/usage` (credits used, plan limit, reset date)
   - `POST /v1/webhooks/subscribe` and `GET /v1/webhooks`
   - `GET/POST/DELETE /v1/watchlist` (or `/v1/catalog`)
   - `/admin/keys` (if used for key provisioning/rotation)
3. If an endpoint expected by the frontend is missing in the backend, **add only the minimal adapter/route needed** to expose the already-ingested data, or clearly document the gap if the underlying data does not exist.
4. Test the live endpoints (with `pytest` or `curl` against the running FastAPI server) and paste the real output.

---

### Step 3 — Wire Up `src/TariffLayerWeb.jsx` to the Live FastAPI Server
1. Update `API_CONFIG` at the top of `src/TariffLayerWeb.jsx`:
   - Set `BASE_URL` to read from `import.meta.env.VITE_API_URL || 'http://127.0.0.1:8000'`
   - Set `MODE: 'live'` (only fall back to demo/sample data with a visible warning banner if the backend is unreachable)
   - Add a `.env` (or `.env.example`) file in the frontend folder with `VITE_API_URL=http://127.0.0.1:8000`
2. Create a clean, typed API client helper (either at the top of `TariffLayerWeb.jsx` or in `src/api/tariffApi.js`) that attaches headers cleanly, handles timeouts, and normalizes errors (`401`, `403`, `422`, `429 Quota Exceeded`, `503`).
3. **Replace all mock/helper calls in `src/TariffLayerWeb.jsx` with real `fetch()` calls:**
   - Replace `buildClassificationResult(...)` in the Homepage Sandbox, Single Classifier (`/app/classify`), What-If Origin Switcher, Inline Clarifying Question Re-Classify, Duty Calculator, Landed Cost Estimator, and Country Comparison with `fetch()` calls to `POST /v1/classify` (and `/v1/duty/estimate` if separate).
   - Replace `SAMPLE_HTS_DB` filtering in **US HTS Code Lookup** and **HS Code Validator** with `GET /v1/hs-codes/search`, `GET /v1/hs-codes/{code}`, and `POST /v1/validate`.
   - Replace simulated `runBulkBatch` in **CSV Bulk Classifier** with real `POST /v1/bulk/jobs` (or `/v1/classify/batch`), progress polling (`GET /v1/bulk/jobs/{id}`), row edits/clarifications (`PATCH`), and CSV export download.
   - Replace `SAMPLE_TARIFF_CHANGES` and static `partsLibrary` updates in **SKU Watchlist & Compliance Radar** with `GET /v1/tariff/changes`, `GET /v1/status`, and `GET/POST/DELETE /v1/watchlist` (or `/v1/catalog`).
   - Replace hardcoded usage numbers in the header and **Developers** tab with `GET /v1/usage`.
   - Replace local-only webhook creation with `POST /v1/webhooks/subscribe` and `GET /v1/webhooks`.
   - Wire `classificationHistory` to the backend history endpoint if available (otherwise keep `localStorage` fallback clearly labeled).
4. Add proper loading spinners/disabled states on submit buttons, and show actionable error toasts when the API returns `4xx`/`5xx`.
5. Remove any remaining fake data fallbacks for live responses—if UK/EU has no loaded tariff data, keep showing the honest `"No data loaded for UK/EU"` message.

---

### Step 4 — Verify End-to-End & Report
1. Run the FastAPI backend and `npm run dev` in the frontend.
2. Verify every major flow against the real backend:
   - Single classification + 4-round GRI display + clarifying question re-classify
   - Origin switcher (`CN` vs `MX` vs `VN` vs `DE`)
   - HTS lookup & code validator
   - Duty calculator & landed cost
   - Bulk CSV upload → run → review → export
   - Radar/watchlist feed & webhook subscription
   - Usage/quota counter from `/v1/usage`
3. Finish with a clear report listing:
   - **Wired & Verified Endpoints**
   - **Data Already Available vs. Additional Data Still Needed**
   - **Any Remaining Blockers or Missing Backend Routes**
   - **Exact Commands to Start Both Backend and Frontend Locally**