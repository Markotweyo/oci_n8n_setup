import csv
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def _write_csv(file_path: Path, rows: list[dict], fieldnames: list[str]) -> None:
    """Write a list of dictionaries to a UTF-8-SIG CSV file."""
    with open(file_path, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def save_datasets_to_csv(
    csv_dir: Path,
    eccns: list[dict],
    country_chart: list[dict],
    csl_entities: list[dict],
) -> dict[str, Path]:
    """Export all cleaned datasets locally as CSV files before SQLite ingestion."""
    csv_dir.mkdir(parents=True, exist_ok=True)

    eccn_csv = csv_dir / "ccl_eccns.csv"
    country_csv = csv_dir / "country_chart.csv"
    csl_csv = csv_dir / "csl_entities.csv"

    _write_csv(
        eccn_csv,
        eccns,
        [
            "eccn",
            "category",
            "product_group",
            "title",
            "reasons_for_control",
            "license_exceptions",
            "full_text",
        ],
    )
    _write_csv(
        country_csv,
        country_chart,
        ["country", "controls_json", "raw_columns_json"],
    )
    _write_csv(
        csl_csv,
        csl_entities,
        [
            "csl_id",
            "source",
            "entity_number",
            "type",
            "name",
            "alt_names",
            "addresses",
            "programs",
            "source_list_url",
        ],
    )

    return {
        "ccl_eccns": eccn_csv,
        "country_chart": country_csv,
        "csl_entities": csl_csv,
    }


def build_sqlite_db(
    staging_path: Path,
    final_path: Path,
    date_str: str,
    eccns: list[dict],
    country_chart: list[dict],
    csl_entities: list[dict],
) -> None:
    """Create schema, insert cleaned records, build FTS5 indexes, and swap atomically."""
    if staging_path.exists():
        staging_path.unlink()

    conn = sqlite3.connect(staging_path)
    cur = conn.cursor()

    cur.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        );

        CREATE TABLE ccl_eccns (
            eccn TEXT PRIMARY KEY,
            category INTEGER NOT NULL,
            product_group TEXT NOT NULL,
            title TEXT NOT NULL,
            reasons_for_control TEXT NOT NULL,
            license_exceptions TEXT NOT NULL,
            full_text TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE ccl_eccns_fts USING fts5(
            eccn,
            title,
            full_text,
            content='ccl_eccns',
            content_rowid='rowid'
        );

        CREATE TABLE country_chart (
            country TEXT PRIMARY KEY,
            controls_json TEXT NOT NULL,
            raw_columns_json TEXT NOT NULL
        );

        CREATE TABLE csl_entities (
            rowid INTEGER PRIMARY KEY AUTOINCREMENT,
            csl_id TEXT,
            source TEXT,
            entity_number TEXT,
            type TEXT,
            name TEXT NOT NULL,
            alt_names TEXT,
            addresses TEXT,
            programs TEXT,
            source_list_url TEXT
        );

        CREATE VIRTUAL TABLE csl_entities_fts USING fts5(
            name,
            alt_names,
            addresses,
            source,
            content='csl_entities',
            content_rowid='rowid'
        );
        """
    )

    cur.executemany(
        "INSERT INTO metadata (key, value) VALUES (?, ?)",
        [
            ("ecfr_up_to_date_as_of", date_str),
            ("ingested_at_utc", datetime.now(timezone.utc).isoformat()),
            ("eccn_count", str(len(eccns))),
            ("country_count", str(len(country_chart))),
            ("csl_count", str(len(csl_entities))),
        ],
    )

    cur.executemany(
        """
        INSERT INTO ccl_eccns (
            eccn, category, product_group, title,
            reasons_for_control, license_exceptions, full_text
        ) VALUES (:eccn, :category, :product_group, :title, :reasons_for_control, :license_exceptions, :full_text)
        """,
        eccns,
    )
    cur.execute("INSERT INTO ccl_eccns_fts(ccl_eccns_fts) VALUES('rebuild');")

    cur.executemany(
        """
        INSERT INTO country_chart (country, controls_json, raw_columns_json)
        VALUES (:country, :controls_json, :raw_columns_json)
        """,
        country_chart,
    )

    cur.executemany(
        """
        INSERT INTO csl_entities (
            csl_id, source, entity_number, type, name,
            alt_names, addresses, programs, source_list_url
        ) VALUES (:csl_id, :source, :entity_number, :type, :name, :alt_names, :addresses, :programs, :source_list_url)
        """,
        csl_entities,
    )
    cur.execute("INSERT INTO csl_entities_fts(csl_entities_fts) VALUES('rebuild');")

    conn.commit()
    conn.close()

    os.replace(staging_path, final_path)
