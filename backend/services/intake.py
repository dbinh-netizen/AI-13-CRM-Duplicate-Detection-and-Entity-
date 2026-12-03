from __future__ import annotations
"""[PHáº¦N VIá»†C: Äá»ŒC & KIá»‚M TRA Dá»® LIá»†U Äáº¦U VÃ€O CSV]"""
from pathlib import Path
import pandas as pd

CSV_DIR = Path("data/sample_csv")

def load_all_csv_records() -> list[dict]:
    records = []
    for file_name in ["accounts_source_a.csv", "accounts_source_b.csv", "contacts_source.csv"]:
        path = CSV_DIR / file_name
        if path.exists():
            df = pd.read_csv(path, dtype=str).fillna("")
            records.extend(df.to_dict(orient="records"))
    return records

