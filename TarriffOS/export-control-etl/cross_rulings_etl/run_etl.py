from src.config import COMBINED_CSV_PATH, DATASET_NAME
from src.extractor import fetch_and_combine_splits
from src.storage import save_to_csv


def main() -> None:
    # 1. Extract and merge all splits
    df = fetch_and_combine_splits(DATASET_NAME, include_split_col=True)

    # 2. Store locally as CSV
    saved_path = save_to_csv(df, COMBINED_CSV_PATH)

    # 3. Preview summary
    print("\n--- Extraction Preview ---")
    print(f"File location : {saved_path}")
    print(f"Shape         : {df.shape[0]:,} rows x {df.shape[1]} columns")
    print(f"Columns       : {list(df.columns)}")
    print("\nFirst 3 rows:")
    print(df.head(3))


if __name__ == "__main__":
    main()
