from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CSV_DIR = DATA_DIR / "csv"

DATA_DIR.mkdir(parents=True, exist_ok=True)
CSV_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "export_control.db"
STAGING_DB_PATH = DATA_DIR / "export_control_staging.db"

ECFR_BASE = "https://www.ecfr.gov"
CSL_CSV_URL = "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv"
USER_AGENT = "ExportComplianceETL/1.0"
