# CROSS Rulings ETL Pipeline

Extracts all splits from `Dayanand314Krishna/cross_rulings_hts_dataset_for_tariffs`, merges them into a single pandas DataFrame, and exports the result locally to `data/csv/cross_rulings_combined.csv`.

## Setup & Usage

1. **Create and activate a virtual environment:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Run the pipeline:**
   ```bash
   python run_etl.py
   ```

4. **Load the DataFrame in your own scripts:**
   ```python
   from src.config import COMBINED_CSV_PATH
   from src.storage import load_from_csv

   df = load_from_csv(COMBINED_CSV_PATH)
   ```
