@echo off
REM One-command local start (Windows). Creates .venv, installs deps, loads sample data if needed, starts the API.
cd /d "%~dp0"
if not exist .venv ( py -3 -m venv .venv || python -m venv .venv )
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if errorlevel 1 exit /b 1
if not exist .env copy .env.example .env >nul
.venv\Scripts\python.exe -m app.ingestion.ingest --seed-sample
if errorlevel 1 exit /b 1
if not exist .initialized (
  echo.
  echo Demo API key ^(pro tier^):
  .venv\Scripts\python.exe -m scripts.create_key --owner demo --tier pro
  echo done> .initialized
)
echo Docs: http://127.0.0.1:8000/docs   ^(add GEMINI_API_KEY to .env for the AI endpoints^)
.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000
