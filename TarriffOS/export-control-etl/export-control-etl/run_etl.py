import sqlite3
import httpx
from etl.config import CSV_DIR, DB_PATH, STAGING_DB_PATH, USER_AGENT
from etl.fetcher import fetch_csl_csv_text, fetch_ecfr_part_xml, get_latest_title15_date
from etl.parsers import parse_ccl_eccns, parse_country_chart, parse_csl_csv
from etl.storage import build_sqlite_db, save_datasets_to_csv


def print_extracted_preview() -> None:
    """Query the newly created SQLite database and print sample records to the terminal."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    print("\n" + "=" * 70)
    print("DATABASE METADATA")
    print("=" * 70)
    for key, val in cur.execute("SELECT key, value FROM metadata;"):
        print(f"  {key:<24}: {val}")

    print("\n" + "=" * 70)
    print("SAMPLE ECCNs (15 CFR Part 774)")
    print("=" * 70)
    rows = cur.execute(
        """
        SELECT eccn, category, product_group, reasons_for_control, title
        FROM ccl_eccns
        ORDER BY eccn ASC
        LIMIT 5;
        """
    ).fetchall()
    for eccn, cat, grp, reasons, title in rows:
        short_title = (title[:65] + "...") if len(title) > 65 else title
        print(f"  [{eccn}] Cat {cat}{grp} | Controls: {reasons} | {short_title}")

    print("\n" + "=" * 70)
    print("SAMPLE COUNTRY CHART ROWS (15 CFR Part 738)")
    print("=" * 70)
    countries = cur.execute(
        "SELECT country, controls_json FROM country_chart LIMIT 5;"
    ).fetchall()
    for country, controls in countries:
        print(f"  {country:<28}: {controls}")

    print("\n" + "=" * 70)
    print("SAMPLE SCREENED ENTITIES (Trade.gov CSL)")
    print("=" * 70)
    entities = cur.execute(
        "SELECT name, source, programs FROM csl_entities LIMIT 5;"
    ).fetchall()
    for name, source, programs in entities:
        short_name = (name[:45] + "...") if len(name) > 45 else name
        print(f"  {short_name:<48} | {source} ({programs})")

    print("=" * 70 + "\n")
    conn.close()


def main() -> None:
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        date_str = get_latest_title15_date(client)
        print(f"[1/6] Title 15 current as of: {date_str}")

        part774_xml = fetch_ecfr_part_xml(client, date_str, "774")
        eccns = parse_ccl_eccns(part774_xml)
        print(f"[2/6] Extracted {len(eccns)} unique ECCNs (15 CFR Part 774)")

        part738_xml = fetch_ecfr_part_xml(client, date_str, "738")
        country_chart = parse_country_chart(part738_xml)
        print(f"[3/6] Extracted {len(country_chart)} countries (15 CFR Part 738)")

        csl_raw = fetch_csl_csv_text(client)
        csl_entities = parse_csl_csv(csl_raw)
        print(f"[4/6] Extracted {len(csl_entities)} denied/screened parties (ITA CSL)")

    csv_paths = save_datasets_to_csv(
        csv_dir=CSV_DIR,
        eccns=eccns,
        country_chart=country_chart,
        csl_entities=csl_entities,
    )
    print("[5/6] Saved cleaned CSV files locally:")
    for name, path in csv_paths.items():
        print(f"      - {name}: {path}")

    build_sqlite_db(
        staging_path=STAGING_DB_PATH,
        final_path=DB_PATH,
        date_str=date_str,
        eccns=eccns,
        country_chart=country_chart,
        csl_entities=csl_entities,
    )
    print(f"[6/6] Loaded data into SQLite database: {DB_PATH}")

    print_extracted_preview()


if __name__ == "__main__":
    main()
