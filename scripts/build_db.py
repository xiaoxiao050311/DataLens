"""
build_db.py -- regenerate data/sales.db from data/sales.csv.

Run once after cloning:

    python scripts/build_db.py

Only the CSV is committed to git; the .db file is generated and gitignored, so
the repository has a single source of truth for the data.

By default the script refuses to overwrite an existing database. The original
version of this project rebuilt the table on every server import with
`if_exists="replace"`, which silently discarded whatever was there before.
Pass --force to rebuild deliberately.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = PROJECT_ROOT / "data" / "sales.csv"
DB_PATH = PROJECT_ROOT / "data" / "sales.db"
TABLE_NAME = "sales"


def build(csv_path: Path = CSV_PATH, db_path: Path = DB_PATH, force: bool = False) -> Path:
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found at {csv_path}")

    if db_path.exists() and not force:
        raise FileExistsError(
            f"{db_path} already exists. Pass --force to rebuild it from the CSV."
        )

    df = pd.read_csv(csv_path)
    # Normalise column names so they are usable as SQL identifiers without quoting.
    df.columns = df.columns.str.strip().str.replace(" ", "_")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        df.to_sql(TABLE_NAME, conn, if_exists="replace", index=False)
        conn.commit()
    finally:
        conn.close()

    print(f"Built {db_path} -- table '{TABLE_NAME}' with {len(df):,} rows "
          f"and {len(df.columns)} columns: {', '.join(df.columns)}")
    return db_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--force", action="store_true", help="Overwrite an existing database.")
    parser.add_argument("--csv", type=Path, default=CSV_PATH, help="Source CSV path.")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="Destination SQLite path.")
    args = parser.parse_args(argv)

    try:
        build(args.csv, args.db, force=args.force)
    except (FileNotFoundError, FileExistsError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
