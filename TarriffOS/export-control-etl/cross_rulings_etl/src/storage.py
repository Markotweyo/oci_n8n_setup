from pathlib import Path
import pandas as pd


def save_to_csv(df: pd.DataFrame, output_path: Path) -> Path:
    """Save a pandas DataFrame locally as a UTF-8 CSV file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(output_path, index=False, encoding="utf-8")
    print(f"Saved {len(df):,} rows to {output_path}")
    return output_path


def load_from_csv(csv_path: Path) -> pd.DataFrame:
    """Load the locally stored CSV back into a pandas DataFrame."""
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found at {csv_path}. Run run_etl.py first.")
    return pd.read_csv(csv_path)
