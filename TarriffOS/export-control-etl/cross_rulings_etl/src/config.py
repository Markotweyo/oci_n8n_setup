from pathlib import Path

# Source dataset on Hugging Face
DATASET_NAME = "Dayanand314Krishna/cross_rulings_hts_dataset_for_tariffs"

# Project and output paths
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CSV_DIR = DATA_DIR / "csv"

COMBINED_CSV_FILENAME = "cross_rulings_combined.csv"
COMBINED_CSV_PATH = CSV_DIR / COMBINED_CSV_FILENAME
