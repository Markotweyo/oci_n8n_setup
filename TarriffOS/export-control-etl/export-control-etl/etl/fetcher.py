import httpx
from lxml import etree
from etl.config import CSL_CSV_URL, ECFR_BASE


def get_latest_title15_date(client: httpx.Client) -> str:
    """Fetch the most recent amendment date for CFR Title 15."""
    resp = client.get(f"{ECFR_BASE}/api/versioner/v1/titles.json", timeout=30.0)
    resp.raise_for_status()
    for title in resp.json().get("titles", []):
        if title.get("number") == 15:
            return title["up_to_date_as_of"]
    raise RuntimeError("Title 15 metadata not found in eCFR titles endpoint.")


def fetch_ecfr_part_xml(client: httpx.Client, date_str: str, part: str) -> etree._Element:
    """Download and parse XML for a specific Title 15 Part (e.g., '774' or '738')."""
    url = f"{ECFR_BASE}/api/versioner/v1/full/{date_str}/title-15.xml"
    resp = client.get(
        url,
        params={"part": part},
        headers={"Accept-Encoding": "gzip, deflate"},
        timeout=120.0,
    )
    resp.raise_for_status()
    parser = etree.XMLParser(recover=True, remove_blank_text=True)
    return etree.fromstring(resp.content, parser=parser)


def fetch_csl_csv_text(client: httpx.Client) -> str:
    """Download raw CSV text for the Trade.gov Consolidated Screening List."""
    resp = client.get(CSL_CSV_URL, follow_redirects=True, timeout=60.0)
    resp.raise_for_status()
    return resp.text
