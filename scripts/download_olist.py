"""0101: Download Olist 9 transaction CSVs + 2 marketing funnel CSVs and load into DuckDB raw schema."""

from __future__ import annotations

import io
import os
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = PROJECT_ROOT / "data" / "raw"
WAREHOUSE_PATH = PROJECT_ROOT / "data" / "warehouse" / "olist_dw.duckdb"

# 11 source CSV files -> raw table names
FILES_TO_TABLES: dict[str, str] = {
    "olist_orders_dataset.csv": "raw_orders",
    "olist_order_items_dataset.csv": "raw_order_items",
    "olist_order_payments_dataset.csv": "raw_order_payments",
    "olist_order_reviews_dataset.csv": "raw_order_reviews",
    "olist_customers_dataset.csv": "raw_customers",
    "olist_products_dataset.csv": "raw_products",
    "olist_sellers_dataset.csv": "raw_sellers",
    "olist_geolocation_dataset.csv": "raw_geolocation",
    "product_category_name_translation.csv": "raw_category_translation",
    "olist_marketing_qualified_leads_dataset.csv": "raw_marketing_qualified_leads",
    "olist_closed_deals_dataset.csv": "raw_closed_deals",
}

MIRROR_BASES = [
    "https://raw.githubusercontent.com/Ganesh7699/Brazilian-E-Commerce-OList/main",
    "https://raw.githubusercontent.com/Ganesh7699/Brazilian-E-Commerce-OList/master",
]


def download_file(filename: str, dest: Path) -> bool:
    """Try downloading filename from known public GitHub mirrors."""
    for base in MIRROR_BASES:
        for subpath in ("", "/data", "/dataset", "/datasets"):
            url = f"{base}{subpath}/{urllib.parse.quote(filename)}"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "olist-data-agent/0.1"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    if resp.status == 200:
                        data = resp.read()
                        if len(data) > 100 and b"<html" not in data[:200].lower():
                            dest.write_bytes(data)
                            return True
            except Exception:
                continue
    if filename == "olist_geolocation_dataset.csv":
        for base in MIRROR_BASES:
            url = f"{base}/{urllib.parse.quote('Geolocation Dataset.zip')}"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "olist-data-agent/0.1"})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    if resp.status == 200:
                        data = resp.read()
                        with zipfile.ZipFile(io.BytesIO(data)) as zf:
                            for member in zf.namelist():
                                if member.endswith(".csv"):
                                    dest.write_bytes(zf.read(member))
                                    return True
            except Exception:
                continue
    return False


def ensure_raw_files() -> list[str]:
    """Ensure all 11 CSV files exist in data/raw/."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    missing: list[str] = []
    for filename in FILES_TO_TABLES:
        dest = RAW_DIR / filename
        if dest.exists() and dest.stat().st_size > 100:
            print(f"[SKIP] {filename} already exists ({dest.stat().st_size:,} bytes)")
            continue
        print(f"[DOWN] Downloading {filename} ...")
        ok = download_file(filename, dest)
        if ok:
            print(f"[ OK ] {filename} ({dest.stat().st_size:,} bytes)")
        else:
            print(f"[FAIL] Could not download {filename}")
            missing.append(filename)
    return missing


def load_into_duckdb() -> dict[str, int]:
    """Load all 11 CSV files losslessly into DuckDB `raw` schema."""
    WAREHOUSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(WAREHOUSE_PATH))
    con.execute("CREATE SCHEMA IF NOT EXISTS raw;")
    counts: dict[str, int] = {}
    for filename, table_name in FILES_TO_TABLES.items():
        csv_path = (RAW_DIR / filename).resolve().as_posix()
        con.execute(
            f"""
            CREATE OR REPLACE TABLE raw.{table_name} AS
            SELECT * FROM read_csv_auto('{csv_path}', header=true, all_varchar=false, ignore_errors=false);
            """
        )
        row_count = con.execute(f"SELECT COUNT(*) FROM raw.{table_name};").fetchone()[0]
        counts[f"raw.{table_name}"] = row_count
        print(f"[LOAD] raw.{table_name}: {row_count:,} rows")
    con.close()
    return counts


def main() -> int:
    missing = ensure_raw_files()
    if missing:
        print(f"Missing files: {missing}", file=sys.stderr)
        return 1
    counts = load_into_duckdb()
    print("\nSummary:")
    for tbl, cnt in counts.items():
        print(f"  {tbl}: {cnt:,}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
