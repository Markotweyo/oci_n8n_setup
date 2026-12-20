import csv
import io
import json
import re
from lxml import etree

ECCN_HEADER_RE = re.compile(
    r"^\s*([0-9][A-E][0-9]{3})\s+(.+?)(?=\s*(?:License Requirements|Reason for Control|$))",
    re.DOTALL,
)
REASON_RE = re.compile(
    r"Reason for Control:\s*([A-Z,\s]+?)(?=\n|Control\(s\)|License Exceptions|List Based|$)"
)
EXCEPTIONS_RE = re.compile(
    r"(?:LVS|GBS|CIV|TSR|APP|APR|RPL|GOV|GFT|TSU|BAG|AVS|ENC|STA):\s*([^\n]+)"
)


def clean_text(raw: str) -> str:
    """Normalize whitespace, non-breaking spaces, and control characters."""
    text = raw.replace("\xa0", " ").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_ccl_eccns(xml_root: etree._Element) -> list[dict]:
    """Extract and structure individual ECCN entries from Supplement No. 1 to Part 774."""
    records = []
    for node in xml_root.xpath("//APPENDIX | //DIV9"):
        head = clean_text(" ".join(node.xpath(".//HEAD//text()")))
        if "Supplement No. 1 to Part 774" not in head:
            continue

        blocks = [
            clean_text(" ".join(p.itertext()))
            for p in node.xpath(".//P | .//HD1 | .//HD2 | .//HD3")
        ]
        current_eccn = None
        buffer: list[str] = []

        def flush_entry(eccn_code: str | None, lines: list[str]) -> None:
            if not eccn_code or not lines:
                return
            full_text = "\n".join(lines)
            first_line = lines[0]
            title_match = ECCN_HEADER_RE.match(first_line)
            title = title_match.group(2).strip(" .—-") if title_match else first_line[:200]

            reason_match = REASON_RE.search(full_text)
            reasons = (
                [r.strip() for r in reason_match.group(1).split(",") if r.strip()]
                if reason_match
                else []
            )
            exceptions = {
                m.group(0).split(":")[0]: m.group(1).strip()
                for m in EXCEPTIONS_RE.finditer(full_text)
            }

            records.append(
                {
                    "eccn": eccn_code,
                    "category": int(eccn_code[0]),
                    "product_group": eccn_code[1],
                    "title": title,
                    "reasons_for_control": json.dumps(reasons),
                    "license_exceptions": json.dumps(exceptions),
                    "full_text": full_text,
                }
            )

        for block in blocks:
            if not block:
                continue
            m = re.match(r"^([0-9][A-E][0-9]{3})\b", block)
            if m:
                flush_entry(current_eccn, buffer)
                current_eccn = m.group(1)
                buffer = [block]
            elif current_eccn:
                buffer.append(block)

        flush_entry(current_eccn, buffer)

    deduped = {}
    for rec in records:
        code = rec["eccn"]
        if code not in deduped or len(rec["full_text"]) > len(deduped[code]["full_text"]):
            deduped[code] = rec
    return list(deduped.values())


def parse_country_chart(xml_root: etree._Element) -> list[dict]:
    """Parse Supplement No. 1 to Part 738 (Commerce Country Chart) XML tables."""
    rows_out = []
    for tr in xml_root.xpath("//APPENDIX//TABLE//TR"):
        cells = [clean_text(" ".join(td.itertext())) for td in tr.xpath("./TD")]
        if len(cells) < 2 or not cells[0] or cells[0].lower().startswith("countries"):
            continue
        country = cells[0]
        active_controls = [c for c in cells[1:] if c and c != "—"]
        rows_out.append(
            {
                "country": country,
                "controls_json": json.dumps(active_controls),
                "raw_columns_json": json.dumps(cells[1:]),
            }
        )
    return rows_out


def parse_csl_csv(csv_text: str) -> list[dict]:
    """Clean and normalize the Trade.gov Consolidated Screening List CSV."""
    reader = csv.DictReader(io.StringIO(csv_text))
    cleaned = []
    for row in reader:
        name = clean_text(row.get("name", ""))
        if not name:
            continue
        cleaned.append(
            {
                "csl_id": clean_text(row.get("_id") or row.get("id", "")),
                "source": clean_text(row.get("source", "")),
                "entity_number": clean_text(row.get("entity_number", "")),
                "type": clean_text(row.get("type", "")),
                "name": name,
                "alt_names": clean_text(row.get("alt_names", "")),
                "addresses": clean_text(row.get("addresses", "")),
                "programs": clean_text(row.get("programs", "")),
                "source_list_url": clean_text(row.get("source_list_url", "")),
            }
        )
    return cleaned
