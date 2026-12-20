from datasets import load_dataset
import pandas as pd


def fetch_and_combine_splits(dataset_name: str, include_split_col: bool = True) -> pd.DataFrame:
    """Download all splits from a Hugging Face dataset and combine them into one DataFrame."""
    print(f"Downloading dataset '{dataset_name}' from Hugging Face...")
    ds = load_dataset(dataset_name)

    dfs = []
    for split_name, split_data in ds.items():
        df_split = split_data.to_pandas()
        if include_split_col:
            df_split["split"] = split_name
        dfs.append(df_split)
        print(f"  - Extracted split '{split_name}': {len(df_split):,} rows")

    combined_df = pd.concat(dfs, ignore_index=True)
    print(f"Combined total: {len(combined_df):,} rows across {len(dfs)} splits.")
    return combined_df
