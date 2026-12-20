"""Multi-dataset ingestion CLI.

    python -m app.ingestion.ingest --data-dir ./data [--seed-sample] [--db ./trade_compliance.db]

Auto-detects (by file stem; .json / .jsonl / .csv):
    htsdata | hts*          USITC HTS export  (htsno, indent, description, general, special, other, units, footnotes)
    notes | legal_notes     Section / Chapter legal notes
    ch99 | chapter99        Chapter 99 overlay measures (Sec. 301 / 232 / reciprocal ...)
    cross_rulings | rulings CBP CROSS rulings
    eccn | ccl              Commerce Control List entries

Each dataset found REPLACES the corresponding tables (idempotent re-runs). Seed data is illustrative only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.config import get_settings
from app.database import Database, Repos, normalize_code, section_for_chapter
from app.engine.tariff_stacker import parse_rate, parse_special_rate

EXTS = (".json", ".jsonl", ".csv")
STEMS = {
    "hts": ("htsdata", "hts"),
    "notes": ("notes", "legal_notes", "legalnotes"),
    "ch99": ("ch99", "chapter99", "chapter_99"),
    "rulings": ("cross_rulings", "rulings", "cross"),
    "eccn": ("eccn", "ccl"),
    "csl": ("csl_entities", "consolidated_screening_list", "csl"),
}
UNSUPPORTED_FILES = {
    "additional_duties.csv": "Chapter 99 coverage cannot be safely derived without affected HTS prefixes and applicable notes.",
    "eu_duty_by_origin.csv": "The aggregated HS6 ranges are not supported by the exact US HTS duty engine.",
    "eu_duty_by_country.csv": "Country-level averages are not an exact tariff schedule and are not supported by this engine.",
    "country_chart.csv": "The current platform has no country-chart data model.",
}


# --------------------------------------------------------------------------- generic readers
def _k(d: Dict[str, Any]) -> Dict[str, Any]:
    return {re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_"): v for k, v in d.items()}


def _pick(d: Dict[str, Any], *names: str, default: Any = None) -> Any:
    for n in names:
        v = d.get(n)
        if v is not None and str(v).strip() != "":
            return v
    return default


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))).strip()


def _list(v: Any) -> List[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    if isinstance(v, dict):
        return [f"{key}: {value}".strip(": ") for key, value in v.items() if str(value).strip()]
    raw = str(v).strip()
    if raw.startswith(("[", "{")):
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(decoded, (list, tuple, dict)):
                return _list(decoded)
    return [x.strip() for x in re.split(r"[;,|]", raw) if x.strip()]


def _bool(v: Any) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "t")


def read_records(path: Path) -> List[Dict[str, Any]]:
    if path.suffix == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as fh:
            return [dict(r) for r in csv.DictReader(fh)]
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        for key in ("data", "records", "rows", "items", "results", "rulings", "notes", "measures", "entries"):
            if isinstance(data.get(key), list):
                return data[key]
        lists = [v for v in data.values() if isinstance(v, list)]
        if lists:
            return max(lists, key=len)
        return [v for v in data.values() if isinstance(v, dict)]
    return data


def detect_files(data_dir: Path) -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    files = sorted(p for p in data_dir.rglob("*") if p.is_file() and p.suffix.lower() in EXTS) if data_dir.exists() else []
    for ds, stems in STEMS.items():
        for exact in (True, False):
            for p in files:
                s = p.stem.lower()
                if (s in stems) if exact else any(s.startswith(x) for x in stems):
                    found.setdefault(ds, p)
    return found


# --------------------------------------------------------------------------- HTS
_INDENT_BY_LEN = {2: 0, 4: 0, 6: 1, 8: 2, 10: 3}


def normalize_hts(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for r in records:
        r = _k(r)
        htsno = str(_pick(r, "htsno", "hts_number", "hts_code", "hts", "code", "tariff_no", default="") or "").strip()
        desc = _clean(_pick(r, "description", "desc", default=""))
        if not htsno and not desc:
            continue
        rows.append({
            "digits": normalize_code(htsno), "desc": desc, "indent": _pick(r, "indent", "indent_level"),
            "general": _clean(_pick(r, "general", "general_rate", "general_rate_of_duty", "column_1_general", default="")),
            "special": _clean(_pick(r, "special", "special_rate", "column_1_special", default="")),
            "other": _clean(_pick(r, "other", "other_rate", "column_2", "column_2_rate", "column2_rate", default="")),
            "units": ";".join(_list(_pick(r, "units", "unit_of_quantity", "uoq", default=""))),
            "footnotes": json.dumps(r.get("footnotes")) if r.get("footnotes") else None,
        })
    if rows and all(x["indent"] is None for x in rows):  # derive structure from code length; order by code
        rows = [x for x in rows if x["digits"]]
        rows.sort(key=lambda x: x["digits"])
        for x in rows:
            x["indent"] = _INDENT_BY_LEN.get(len(x["digits"]), 3)

    nodes: List[Dict[str, Any]] = []
    stack: List[tuple[int, str, str]] = []  # (indent, code, description)
    heading: Optional[str] = None
    seen: set = set()
    group_seq = 0
    for order, x in enumerate(rows):
        indent = int(float(x["indent"])) if x["indent"] is not None else 0
        digits = x["digits"]
        is_group = len(digits) < 4
        if is_group:
            group_seq += 1
            code, htsno_fmt = f"G{group_seq:06d}", ""
        else:
            code = digits
            if code in seen:
                continue
            htsno_fmt = ".".join(p for p in (digits[:4], digits[4:6], digits[6:8], digits[8:10]) if p)
        seen.add(code)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1] if stack else None
        if not is_group and len(digits) == 4:
            heading = digits
        elif not is_group:
            heading = digits[:4]
        path = " > ".join([s[2].rstrip(": ") for s in stack] + [x["desc"].rstrip(": ")])
        stack.append((indent, code, x["desc"]))
        nodes.append({
            "code": code, "htsno": htsno_fmt, "description": x["desc"], "full_path": path, "indent_level": indent,
            "parent_code": parent, "is_leaf": 0, "is_group": 1 if is_group else 0,
            "chapter": heading[:2] if heading else None, "heading": heading, "sort_order": order,
            "units": x["units"] or None, "general_rate": x["general"], "special_rate": x["special"],
            "other_rate": x["other"],
            "general_parsed": parse_rate(x["general"]).model_dump_json() if x["general"] else None,
            "special_parsed": json.dumps([e.model_dump() for e in parse_special_rate(x["special"])]) if x["special"] else None,
            "other_parsed": parse_rate(x["other"]).model_dump_json() if x["other"] else None,
            "footnotes": x["footnotes"],
        })
    parents = {n["parent_code"] for n in nodes if n["parent_code"]}
    for n in nodes:
        n["is_leaf"] = 1 if (n["code"] not in parents and not n["is_group"]) else 0
    return nodes


# --------------------------------------------------------------------------- notes
_EXCL = re.compile(r"\b(does not cover|do not cover|does not apply|do not apply|exclud\w*|not included|except(?:ing)?)\b", re.I)


def _flatten_notes(records: Iterable[Dict[str, Any]], inherit: Optional[Dict[str, Any]] = None) -> Iterable[Dict[str, Any]]:
    for r in records:
        r = _k(r) if isinstance(r, dict) else {}
        ctx = dict(inherit or {})
        for key in ("scope", "type", "section", "chapter", "ref"):
            if r.get(key) not in (None, ""):
                ctx[key] = r[key]
        nested = r.get("notes")
        if isinstance(nested, list):
            yield from _flatten_notes(nested, ctx)
            continue
        text = _clean(_pick(r, "text", "note_text", "content", default=""))
        if text:
            yield {**ctx, "number": _pick(r, "number", "note_number", "note", "no", default="1"), "text": text,
                   "is_exclusion": r.get("is_exclusion")}


def normalize_notes(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for n in _flatten_notes(records):
        scope = str(n.get("scope") or n.get("type") or ("section" if n.get("section") else "chapter")).lower()
        scope = "section" if scope.startswith("sec") else "chapter"
        ref = str(n.get("ref") or n.get(scope) or "").strip()
        if not ref:
            continue
        ref = ref.upper() if scope == "section" else str(int(re.sub(r"\D", "", ref) or 0))
        number = str(n["number"]).strip()
        note_ref = f"{'Section' if scope == 'section' else 'Chapter'} {ref} Note {number}"
        excl = _bool(n["is_exclusion"]) if n.get("is_exclusion") not in (None, "") else bool(_EXCL.search(n["text"]))
        out[note_ref] = {"scope": scope, "ref": ref, "note_number": number, "note_ref": note_ref,
                         "text": n["text"], "is_exclusion": 1 if excl else 0}
    return list(out.values())


# --------------------------------------------------------------------------- chapter 99
def infer_measure_type(code: str, desc: str) -> str:
    c, d = code.replace(" ", ""), desc.lower()
    if "301" in d or c.startswith(("9903.88", "9903.91")):
        return "SECTION_301"
    if "232" in d or c.startswith(("9903.81", "9903.85", "9903.78", "9903.74")):
        return "SECTION_232"
    if "reciprocal" in d:
        return "RECIPROCAL"
    if "ieepa" in d or "fentanyl" in d or c.startswith("9903.01"):
        return "IEEPA_OTHER"
    return "OTHER"


def normalize_ch99(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in records:
        r = _k(r)
        code = str(_pick(r, "ch99_code", "ch99", "htsno", "hts_code", "code", default="")).strip()
        desc = _clean(_pick(r, "description", "desc", "title", default=""))
        if not code:
            continue
        pct = _pick(r, "ad_valorem_pct", "rate_pct", "duty_pct")
        spec_amt, spec_unit = _pick(r, "specific_amount"), _pick(r, "specific_unit")
        if pct is None:
            pr = parse_rate(str(_pick(r, "rate", "duty_rate", "general", default="")))
            pct = pr.ad_valorem_pct
            if pr.specific and spec_amt is None:
                spec_amt, spec_unit = pr.specific[0].amount_usd, pr.specific[0].per
        prefixes = _list(_pick(r, "hts_prefixes", "hts_prefix", "affected_hts", "prefixes", default="*")) or ["*"]
        origins = ",".join(c.upper() for c in _list(_pick(r, "origin_countries", "origin_country", "origins", default="*"))) or "*"
        mtype = str(_pick(r, "measure_type", "type", default="") or "").upper().replace(" ", "_") or infer_measure_type(code, desc)
        for p in prefixes:
            out.append({
                "measure_type": mtype, "ch99_code": code, "description": desc or code,
                "hts_prefix": "" if p in ("*", "") else normalize_code(p),
                "origin_countries": origins,
                "exclude_origins": ",".join(c.upper() for c in _list(_pick(r, "exclude_origins", "excluded_origins", default=""))),
                "destination_country": str(_pick(r, "destination_country", "destination", default="US")).upper(),
                "ad_valorem_pct": float(pct or 0), "specific_amount": float(spec_amt) if spec_amt not in (None, "") else None,
                "specific_unit": spec_unit, "effective_date": _pick(r, "effective_date", "start_date"),
                "expiry_date": _pick(r, "expiry_date", "end_date"),
                "blocks_de_minimis": 1 if _bool(_pick(r, "blocks_de_minimis", default=mtype in ("SECTION_301", "SECTION_232"))) else 0,
                "supersedes": ",".join(s.upper() for s in _list(_pick(r, "supersedes", default=""))),
                "notes": _clean(_pick(r, "notes", "note", default="")) or None,
            })
    return out


# --------------------------------------------------------------------------- rulings / eccn
def normalize_rulings(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in records:
        r = _k(r)
        num = str(_pick(r, "ruling_number", "ruling", "number", "id", default="")).strip()
        if not num:
            continue
        raw = str(_pick(r, "hts_code", "hts", "tariff_no", "tariffs", "hts_codes", default="") or "")
        first = next(iter(re.findall(r"\d{4}(?:\.\d{2}){0,3}", raw)), "")
        out[num] = {"ruling_number": num, "hts_code": first or None, "hts_codes_raw": raw or None,
                    "title": _clean(_pick(r, "title", "subject", default="")),
                    "summary": _clean(_pick(r, "summary", "text", "body", "description", default="")),
                    "ruling_date": _pick(r, "ruling_date", "date")}
    return list(out.values())


def normalize_eccn(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in records:
        r = _k(r)
        code = str(_pick(r, "eccn", "code", default="")).strip().upper()
        if not code:
            continue
        out[code] = {"eccn": code, "category": str(_pick(r, "category", default=code[:1] if code[0].isdigit() else "")),
                     "product_group": str(_pick(r, "group", "product_group", default=code[1:2] if len(code) > 1 else "")),
                     "description": _clean(_pick(r, "description", "full_text", "title", default=code)),
                     "control_reasons": ", ".join(_list(_pick(
                         r, "control_reasons", "reasons_for_control", "reason_for_control", "reasons", default=""))),
                     "license_exceptions": ", ".join(_list(_pick(r, "license_exceptions", default=""))),
                     "technical_parameters": _clean(_pick(r, "technical_parameters", "parameters", "items", default="")) or None}
    return list(out.values())


def normalize_csl(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    for r in records:
        r = _k(r)
        name = _clean(_pick(r, "name", "entity_name", default=""))
        if not name:
            continue
        source = _clean(_pick(r, "source", default=""))
        csl_id = _clean(_pick(r, "csl_id", "id", default=""))
        key = (source.casefold(), csl_id.casefold(), name.casefold())
        out[key] = {
            "csl_id": csl_id or None,
            "source": source or None,
            "entity_number": _clean(_pick(r, "entity_number", default="")) or None,
            "entity_type": _clean(_pick(r, "type", "entity_type", default="")) or None,
            "name": name,
            "alt_names": _clean(_pick(r, "alt_names", "aliases", default="")) or None,
            "addresses": _clean(_pick(r, "addresses", "address", default="")) or None,
            "programs": _clean(_pick(r, "programs", "program", default="")) or None,
            "source_list_url": _clean(_pick(r, "source_list_url", "source_information_url", default="")) or None,
        }
    return list(out.values())


# --------------------------------------------------------------------------- seed sample (illustrative only)
_PREF = "Free (AU,BH,CL,CO,IL,JO,KR,MA,OM,P,PA,PE,S,SG)"
_PREF_D = "Free (AU,BH,CL,CO,D,IL,JO,KR,MA,OM,P,PA,PE,S,SG)"
_H = [  # (htsno, indent, description, general, special, other, units)
    ("6109", 0, "T-shirts, singlets, tank tops and similar garments, knitted or crocheted", "", "", "", ""),
    ("6109.10.00", 1, "Of cotton:", "16.5%", _PREF_D, "90%", "doz.;kg"),
    ("6109.10.00.04", 2, "Men's or boys'", "", "", "", "doz.;kg"),
    ("6109.10.00.12", 2, "Women's or girls'", "", "", "", "doz.;kg"),
    ("6109.90", 1, "Of other textile materials:", "", "", "", ""),
    ("6109.90.10", 2, "Of man-made fibers", "32%", _PREF, "90%", "doz.;kg"),
    ("6109.90.20", 2, "Of wool or fine animal hair", "16%", _PREF, "90%", "doz.;kg"),
    ("6109.90.80", 2, "Other", "6.9%", _PREF, "90%", "doz.;kg"),
    ("6110", 0, "Sweaters, pullovers, sweatshirts, waistcoats (vests) and similar articles, knitted or crocheted", "", "", "", ""),
    ("6110.20", 1, "Of cotton:", "", "", "", ""),
    ("6110.20.20", 2, "Other", "16.5%", _PREF, "90%", "doz.;kg"),
    ("6110.20.20.65", 3, "Men's or boys'", "", "", "", "doz.;kg"),
    ("6110.20.20.70", 3, "Women's or girls'", "", "", "", "doz.;kg"),
    ("6110.30", 1, "Of man-made fibers:", "", "", "", ""),
    ("6110.30.30", 2, "Other", "32%", _PREF, "90%", "doz.;kg"),
    ("6110.30.30.20", 3, "Men's or boys'", "", "", "", "doz.;kg"),
    ("6110.30.30.30", 3, "Women's or girls'", "", "", "", "doz.;kg"),
    ("7318", 0, "Screws, bolts, nuts, coach screws, screw hooks, rivets, cotters, cotter pins, washers (including spring washers) and similar articles, of iron or steel", "", "", "", ""),
    ("7318.15", 1, "Other screws and bolts, whether or not with their nuts or washers:", "", "", "", ""),
    ("7318.15.20", 2, "Machine screws, having a shank diameter of 6 mm or more", "Free", "", "45%", "kg"),
    ("7318.15.80", 2, "Other", "Free", "", "45%", "kg"),
    ("7323", 0, "Table, kitchen or other household articles and parts thereof, of iron or steel; iron or steel wool; pot scourers and scouring or polishing pads, gloves and the like, of iron or steel", "", "", "", ""),
    ("7323.93", 1, "Other: Of stainless steel:", "", "", "", ""),
    ("7323.93.00", 2, "Other", "3.4%", _PREF, "45%", "kg"),
    ("7323.99", 1, "Other: Other:", "", "", "", ""),
    ("7323.99.90", 2, "Other", "3.4%", _PREF, "45%", "kg"),
    ("7326", 0, "Other articles of iron or steel", "", "", "", ""),
    ("7326.90", 1, "Other:", "", "", "", ""),
    ("7326.90.86", 2, "Other", "2.9%", _PREF, "45%", "kg"),
    ("7326.90.86.88", 3, "Other", "", "", "", "kg"),
    ("8414", 0, "Air or vacuum pumps, air or other gas compressors and fans; ventilating or recycling hoods incorporating a fan, whether or not fitted with filters; parts thereof", "", "", "", ""),
    ("8414.51", 1, "Table, floor, wall, window, ceiling or roof fans, with a self-contained electric motor of an output not exceeding 125 W:", "", "", "", ""),
    ("8414.51.30", 2, "Other", "4.7%", _PREF, "35%", "No."),
    ("8467", 0, "Tools for working in the hand, pneumatic, hydraulic or with self-contained electric or non-electric motor, and parts thereof", "", "", "", ""),
    ("8467.21", 1, "Drills of all kinds:", "", "", "", ""),
    ("8467.21.00", 2, "Drills of all kinds", "Free", "", "35%", "No."),
    ("8471", 0, "Automatic data processing machines and units thereof; magnetic or optical readers, machines for transcribing data onto data media in coded form and machines for processing such data, not elsewhere specified or included", "", "", "", ""),
    ("8471.30", 1, "Portable automatic data processing machines, weighing not more than 10 kg, consisting of at least a central processing unit, a keyboard and a display:", "", "", "", ""),
    ("8471.30.01", 2, "Laptop, notebook, tablet and similar portable computers", "Free", "", "35%", "No."),
    ("8471.50", 1, "Processing units other than those of subheading 8471.41 or 8471.49, whether or not containing in the same housing one or two of the following types of units: storage units, input units, output units:", "", "", "", ""),
    ("8471.50.01", 2, "Processing units", "Free", "", "35%", "No."),
    ("8504", 0, "Electrical transformers, static converters (for example, rectifiers) and inductors, and parts thereof", "", "", "", ""),
    ("8504.40", 1, "Static converters:", "", "", "", ""),
    ("8504.40.95", 2, "Other (including power adapters and chargers)", "Free", "", "35%", "No."),
    ("8507", 0, "Electric accumulators, including separators therefor, whether or not rectangular (including square); parts thereof", "", "", "", ""),
    ("8507.60", 1, "Lithium-ion:", "", "", "", ""),
    ("8507.60.00", 2, "Lithium-ion accumulators", "3.4%", _PREF, "35%", "No."),
    ("8507.60.00.10", 3, "Of a kind used as the primary source of power for electric vehicles", "", "", "", "No."),
    ("8507.60.00.20", 3, "Other (including portable power banks)", "", "", "", "No."),
    ("8517", 0, "Telephone sets, including smartphones and other telephones for cellular networks or for other wireless networks; other apparatus for the transmission or reception of voice, images or other data", "", "", "", ""),
    ("8517.13", 1, "Smartphones:", "", "", "", ""),
    ("8517.13.00", 2, "Smartphones", "Free", "", "35%", "No."),
    ("8517.62", 1, "Machines for the reception, conversion and transmission or regeneration of voice, images or other data, including switching and routing apparatus:", "", "", "", ""),
    ("8517.62.00", 2, "Machines for the reception, conversion and transmission of data (including wireless routers, smartwatches)", "Free", "", "35%", "No."),
    ("8518", 0, "Microphones and stands therefor; loudspeakers, whether or not mounted in their enclosures; headphones and earphones, whether or not combined with a microphone; audio-frequency electric amplifiers", "", "", "", ""),
    ("8518.30", 1, "Headphones and earphones, whether or not combined with a microphone, and sets consisting of a microphone and one or more loudspeakers:", "", "", "", ""),
    ("8518.30.20", 2, "Other (including wireless earbuds)", "Free", "", "35%", "No."),
    ("8542", 0, "Electronic integrated circuits; parts thereof", "", "", "", ""),
    ("8542.31", 1, "Processors and controllers, whether or not combined with memories, converters, logic circuits, amplifiers, clock and timing circuits, or other circuits:", "", "", "", ""),
    ("8542.31.00", 2, "Processors and controllers", "Free", "", "35%", "No."),
    ("8543", 0, "Electrical machines and apparatus, having individual functions, not specified or included elsewhere in this chapter; parts thereof", "", "", "", ""),
    ("8543.70", 1, "Other machines and apparatus:", "", "", "", ""),
    ("8543.70.99", 2, "Other", "2.6%", _PREF, "35%", "No."),
    ("9401", 0, "Seats (other than those of heading 9402), whether or not convertible into beds, and parts thereof", "", "", "", ""),
    ("9401.61", 1, "Other seats, with wooden frames: Upholstered:", "", "", "", ""),
    ("9401.61.40", 2, "Other", "Free", "", "35%", "No."),
    ("9401.71", 1, "Other seats, with metal frames: Upholstered:", "", "", "", ""),
    ("9401.71.00", 2, "Upholstered", "Free", "", "35%", "No."),
    ("9401.79", 1, "Other seats, with metal frames: Other:", "", "", "", ""),
    ("9401.79.00", 2, "Other", "Free", "", "35%", "No."),
    ("9403", 0, "Other furniture and parts thereof", "", "", "", ""),
    ("9403.20", 1, "Other metal furniture:", "", "", "", ""),
    ("9403.20.00", 2, "Other metal furniture", "Free", "", "35%", "No."),
    ("9403.20.00.20", 3, "Household-type metal furniture (tables, desks, shelving)", "", "", "", "No."),
    ("9403.20.00.90", 3, "Other", "", "", "", "No."),
    ("9403.60", 1, "Other wooden furniture:", "", "", "", ""),
    ("9403.60.80", 2, "Other", "Free", "", "35%", "No."),
    ("9405", 0, "Luminaires and lighting fittings, including searchlights and spotlights, and parts thereof, not elsewhere specified or included; illuminated signs, illuminated nameplates and the like, having a permanently fixed light source, and parts thereof not elsewhere specified or included", "", "", "", ""),
    ("9405.11", 1, "Chandeliers and other electric ceiling or wall lighting fittings, designed for use solely with LED light sources:", "", "", "", ""),
    ("9405.11.40", 2, "Other", "3.9%", _PREF, "35%", "No."),
    ("9405.21", 1, "Electric table, desk, bedside or floor-standing luminaires, designed for use solely with LED light sources:", "", "", "", ""),
    ("9405.21.40", 2, "Other", "3.9%", _PREF, "35%", "No."),
]

_SEED_NOTES = [  # paraphrased for the sample dataset; load the official HTSUS text for production
    ("section", "XI", "1", "[SAMPLE PARAPHRASE] This section does not cover: (a) animal brush-making hair; (b) human hair articles other than filtering cloth; (c) cotton linters or other vegetable materials of chapter 14; (d) asbestos goods of heading 6812; (e) articles of heading 3005 or 3006; (f) articles of chapter 90 or 96."),
    ("section", "XI", "2", "[SAMPLE PARAPHRASE] Goods of chapters 50 to 55 consisting of a mixture of two or more textile materials are classified as if consisting wholly of the textile material which predominates by weight over any other single textile material; when none predominates, the material covered by the heading that occurs last in numerical order among those equally meriting consideration."),
    ("section", "XI", "14", "[SAMPLE PARAPHRASE] Textile garments of different headings are classified in their own headings even if put up in sets for retail sale, except as otherwise provided for sets of garments in the chapter notes."),
    ("chapter", "61", "1", "[SAMPLE PARAPHRASE] This chapter applies only to made up knitted or crocheted articles."),
    ("chapter", "61", "2", "[SAMPLE PARAPHRASE] This chapter does not cover: (a) goods of heading 6212; (b) worn clothing or other articles of heading 6309; or (c) orthopaedic appliances, surgical belts, trusses or the like (heading 9021)."),
    ("chapter", "61", "4", "[SAMPLE PARAPHRASE] Headings 6105 and 6106 do not cover garments with pockets below the waist, with a ribbed waistband or other elastication at the bottom of the garment."),
    ("section", "XV", "1", "[SAMPLE PARAPHRASE] This section does not cover: (a) prepared paints, inks or other products with a basis of metallic flakes; (b) headgear of chapter 65; (c) umbrellas of chapter 66; (d) goods of chapter 71; (e) articles of section XVI (machines, mechanical appliances and electrical goods); (f) articles of section XVII; (g) instruments and apparatus of chapter 90; (h) clocks and watches of chapter 91; (i) arms of chapter 93; (j) articles of chapter 94 (for example, furniture, mattress supports, luminaires and lighting fittings, illuminated signs, prefabricated buildings); (k) articles of chapters 95 and 96."),
    ("section", "XV", "2", "[SAMPLE PARAPHRASE] 'Parts of general use' means articles of heading 7307, 7312, 7315, 7317 or 7318 and similar articles of other base metals, and parts of those articles."),
    ("chapter", "73", "1", "[SAMPLE PARAPHRASE] In this chapter the expression 'cast iron' applies to products obtained by casting in which iron predominates by weight over each other element."),
    ("section", "XVI", "1", "[SAMPLE PARAPHRASE] This section does not cover: (a) transmission or conveyor belts of plastics (chapter 39) or vulcanised rubber (chapter 40); (b) articles of leather (chapter 42); (c) textile articles of chapter 59; (d) articles of chapter 68 or 69; (e) laboratory glassware of heading 7019; (f) parts of general use of base metal (section XV) or similar goods of plastics (chapter 39); (g) articles of chapter 82 or 83 other than those of heading 8467 and certain others; (h) articles of section XVII; (i) instruments and apparatus of chapter 90; (j) articles of chapter 94 (furniture, luminaires and lighting fittings, illuminated signs); (k) articles of chapter 95."),
    ("section", "XVI", "3", "[SAMPLE PARAPHRASE] Unless the context otherwise requires, composite machines consisting of two or more machines fitted together to form a whole, and other machines designed for the purpose of performing two or more complementary or alternative functions, are classified as if consisting only of that component or as being that machine which performs the principal function."),
    ("section", "XVI", "4", "[SAMPLE PARAPHRASE] Where a machine (including a combination of machines) consists of individual components intended to contribute together to a clearly defined function covered by one of the headings of chapter 84 or 85, the whole is classified in the heading appropriate to that function."),
    ("chapter", "84", "5", "[SAMPLE PARAPHRASE] (A) 'Automatic data processing machines' for heading 8471 means machines capable of storing the processing program, being freely programmed, performing arithmetical computations specified by the user, and executing without human intervention a processing program. (E) Machines performing a specific function other than data processing and incorporating or working in conjunction with an automatic data processing machine are classified in the headings appropriate to their respective functions or, failing that, in residual headings."),
    ("chapter", "85", "1", "[SAMPLE PARAPHRASE] This chapter does not cover: (a) electrically warmed blankets, bed pads, footwarmers and the like; (b) articles of glass of heading 7011; (c) machines and apparatus of heading 8486; (d) vacuum apparatus of a kind used in medical, surgical, dental or veterinary sciences; or (e) electrically heated furniture of chapter 94."),
    ("chapter", "94", "1", "[SAMPLE PARAPHRASE] This chapter does not cover: (a) pneumatic or water mattresses, pillows or cushions of chapter 39, 40 or 63; (b) mirrors designed for placing on the floor or ground of heading 7009; (c) articles of chapter 71; (d) parts of general use of base metal (section XV) or similar goods of plastics (chapter 39); (e) appliances of heading 8418 or 8516; (f) articles of chapter 95."),
    ("chapter", "94", "2", "[SAMPLE PARAPHRASE] The articles (other than parts) referred to in headings 9401 to 9403 are to be classified in those headings only if they are designed for placing on the floor or ground, with exceptions for built-in cupboards and seats or beds."),
]

_SEED_CH99 = [
    dict(measure_type="SECTION_301", ch99_code="9903.88.03", description="Section 301 China tariffs, List 3 (SAMPLE)", hts_prefixes="7318;7323;7326;8414;8467;8504;9401;9403;9405", origin_countries="CN", ad_valorem_pct=25, effective_date="2018-09-24", blocks_de_minimis=1, notes="SAMPLE data: verify against the current Chapter 99 / USTR notices."),
    dict(measure_type="SECTION_301", ch99_code="9903.88.15", description="Section 301 China tariffs, List 4A (SAMPLE)", hts_prefixes="6109;6110;8518", origin_countries="CN", ad_valorem_pct=7.5, effective_date="2019-09-01", blocks_de_minimis=1, notes="SAMPLE data."),
    dict(measure_type="SECTION_301", ch99_code="9903.91.07", description="Section 301 China, lithium-ion non-EV batteries (SAMPLE)", hts_prefixes="850760", origin_countries="CN", ad_valorem_pct=25, effective_date="2026-01-01", blocks_de_minimis=1, notes="SAMPLE data."),
    dict(measure_type="SECTION_301", ch99_code="9903.91.01", description="Section 301 China, semiconductors (SAMPLE)", hts_prefixes="8542", origin_countries="CN", ad_valorem_pct=50, effective_date="2025-01-01", blocks_de_minimis=1, notes="SAMPLE data."),
    dict(measure_type="SECTION_232", ch99_code="9903.81.91", description="Section 232 steel & derivative articles (SAMPLE)", hts_prefixes="7318;7323;7326", origin_countries="*", exclude_origins="GB", ad_valorem_pct=50, effective_date="2025-06-04", blocks_de_minimis=1, supersedes="RECIPROCAL", notes="SAMPLE data. Section 232 goods are displaced from reciprocal tariffs."),
    dict(measure_type="SECTION_232", ch99_code="9903.81.90", description="Section 232 steel & derivative articles, United Kingdom (SAMPLE)", hts_prefixes="7318;7323;7326", origin_countries="GB", ad_valorem_pct=25, effective_date="2025-06-04", blocks_de_minimis=1, supersedes="RECIPROCAL", notes="SAMPLE data."),
    dict(measure_type="RECIPROCAL", ch99_code="9903.01.25", description="Reciprocal tariff, baseline (SAMPLE)", hts_prefixes="*", origin_countries="*", exclude_origins="CN;VN;CA;MX", ad_valorem_pct=10, effective_date="2025-04-05", notes="SAMPLE data. USMCA-qualifying goods from CA/MX are modelled as excluded."),
    dict(measure_type="RECIPROCAL", ch99_code="9903.01.43", description="Reciprocal tariff, Vietnam (SAMPLE)", hts_prefixes="*", origin_countries="VN", ad_valorem_pct=20, effective_date="2025-08-07", notes="SAMPLE data."),
    dict(measure_type="RECIPROCAL", ch99_code="9903.01.63", description="Reciprocal tariff, China (SAMPLE)", hts_prefixes="*", origin_countries="CN", ad_valorem_pct=10, effective_date="2025-04-05", notes="SAMPLE data."),
    dict(measure_type="IEEPA_OTHER", ch99_code="9903.01.24", description="IEEPA fentanyl-related duty, China (SAMPLE)", hts_prefixes="*", origin_countries="CN", ad_valorem_pct=10, effective_date="2025-03-04", notes="SAMPLE data."),
]

_SEED_RULINGS = [
    ("SAMPLE-N000001", "6109.10.0004", "Men's knit 100% cotton crew-neck T-shirt", "Short-sleeved crew-neck T-shirt knitted from 100 percent cotton jersey, for men. Classified in subheading 6109.10.00 as T-shirts of cotton, knitted."),
    ("SAMPLE-N000002", "6109.90.1007", "Women's knit tank top, polyester/cotton blend", "Sleeveless knit tank top, 65% polyester and 35% cotton by weight. Polyester predominates by weight (Section XI Note 2); classified as of man-made fibers in 6109.90.10."),
    ("SAMPLE-N000003", "6110.20.2065", "Cotton knit pullover sweater, half zip", "Men's pullover of 100% cotton knit fabric with a half-zip neck closure. Classified as a pullover of cotton in 6110.20.20."),
    ("SAMPLE-N000004", "7326.90.8688", "Stamped steel wall bracket", "Wall-mounted storage bracket stamped from carbon steel sheet. Not a fastener or household article; classified as other articles of iron or steel in 7326.90.86."),
    ("SAMPLE-N000005", "9403.20.0020", "Steel-frame desk with laminate top", "Home-office desk with powder-coated steel frame and particleboard top. Metal frame gives the desk its essential character by role and value; classified as other metal furniture, 9403.20."),
    ("SAMPLE-N000006", "9405.21.4000", "LED desk lamp with USB charging port", "Desk lamp using integrated LED light source with a secondary USB-A charging outlet. The lighting function is the essential character; classified in 9405.21 as LED table luminaires."),
    ("SAMPLE-N000007", "8507.60.0020", "Portable lithium-ion power bank", "Rechargeable power bank with lithium-ion cells and USB outputs, not for vehicles. Classified as a lithium-ion accumulator in 8507.60."),
    ("SAMPLE-N000008", "8471.30.0100", "Tablet computer with detachable keyboard", "Tablet with touchscreen display, CPU and detachable Bluetooth keyboard. Classified as a portable automatic data processing machine in 8471.30."),
    ("SAMPLE-N000009", "8414.51.3000", "USB-powered 5W desk fan", "Table fan with a self-contained 5 W electric motor powered through USB. Classified as a table fan with motor not exceeding 125 W in 8414.51."),
    ("SAMPLE-N000010", "8467.21.0000", "Cordless drill/driver kit with battery and charger", "Retail kit containing a cordless drill/driver, one lithium-ion battery, charger and case. The drill gives the set its essential character (GRI 3(b)); classified in 8467.21."),
    ("SAMPLE-N000011", "8518.30.2000", "Bluetooth wireless earbuds with charging case", "Wireless earbuds with built-in microphone, sold with a charging case. Classified as earphones in 8518.30."),
    ("SAMPLE-N000012", "7318.15.2000", "Hex-head steel machine screws, 8 mm", "Zinc-plated carbon steel hex-head machine screws, shank diameter 8 mm. Classified in 7318.15.20."),
]

_SEED_ECCN = [
    dict(eccn="3A001", category="3", group="A", description="Electronic components and specially designed components: radiation-hardened integrated circuits, high-speed analog-to-digital converters, microwave monolithic ICs and similar", control_reasons="NS2, RS1, AT", license_exceptions="LVS, GBS", technical_parameters="Radiation tolerance total dose >= 5x10^3 Gy(Si); ADC resolution >= 12 bit with sample rate > 200 MSPS; operating temperature above 125 C"),
    dict(eccn="3A090", category="3", group="A", description="Advanced computing integrated circuits and commodities containing them (high-performance data-center accelerators and GPUs)", control_reasons="NS, RS, AT", license_exceptions="", technical_parameters="Total processing performance (TPP) >= 4800; or TPP >= 1600 and performance density >= 5.92"),
    dict(eccn="3A991", category="3", group="A", description="Electronic devices and components not controlled by 3A001: microprocessors, microcomputers and microcontrollers with clock frequency above 25 MHz", control_reasons="AT", license_exceptions="", technical_parameters="Clock frequency > 25 MHz"),
    dict(eccn="4A003", category="4", group="A", description="Digital computers, electronic assemblies and related equipment with adjusted peak performance above a stated threshold", control_reasons="NS2, AT", license_exceptions="APP, TSR", technical_parameters="Adjusted Peak Performance (APP) > 70 Weighted TeraFLOPS"),
    dict(eccn="4A994", category="4", group="A", description="Computers, electronic assemblies and related equipment not controlled by 4A001 to 4A004, including general-purpose laptops and servers", control_reasons="AT", license_exceptions="", technical_parameters="Below 4A003 performance threshold"),
    dict(eccn="5A002", category="5", group="A", description="Information security systems and equipment: cryptography for data confidentiality with symmetric key length exceeding 56 bits where cryptography is the primary function", control_reasons="NS, EI, AT", license_exceptions="ENC", technical_parameters="Symmetric key length > 56 bits; asymmetric > 512-bit RSA; primary function information security"),
    dict(eccn="5A992", category="5", group="A", description="Mass market encryption commodities meeting the mass market criteria of Note 3 to Category 5 Part 2 (cryptography is not the primary function)", control_reasons="AT", license_exceptions="", technical_parameters="Mass market consumer product; cryptography secondary function; generally available to the public"),
    dict(eccn="5D002", category="5", group="D", description="Software for the development, production or use of information security equipment, including cryptographic software", control_reasons="NS, EI, AT", license_exceptions="ENC", technical_parameters="Cryptographic functionality > 56-bit symmetric key; primary function information security"),
    dict(eccn="6A003", category="6", group="A", description="Cameras, systems or equipment: thermal imaging cameras and focal plane arrays", control_reasons="NS2, RS1, AT", license_exceptions="LVS", technical_parameters="Frame rate greater than 9 Hz; uncooled microbolometer focal plane array; thermal imaging"),
    dict(eccn="7A994", category="7", group="A", description="Other navigation direction finding equipment, airborne communication equipment, all aircraft inertial navigation systems not controlled under 7A003 or 7A103", control_reasons="AT", license_exceptions="", technical_parameters=""),
    dict(eccn="9A610", category="9", group="A", description="Military aircraft and related commodities, parts, components, accessories and attachments", control_reasons="NS, RS, AT", license_exceptions="", technical_parameters="Specially designed for military aircraft"),
    dict(eccn="EAR99", category="", group="", description="Items subject to the EAR that are not listed on the Commerce Control List (most consumer goods: apparel, furniture, basic hardware)", control_reasons="", license_exceptions="", technical_parameters=""),
]


def seed_records() -> Dict[str, List[Dict[str, Any]]]:
    return {
        "hts": [dict(htsno=a, indent=b, description=c, general=d, special=e, other=f, units=g) for a, b, c, d, e, f, g in _H],
        "notes": [dict(scope=s, ref=r, number=n, text=t) for s, r, n, t in _SEED_NOTES],
        "ch99": list(_SEED_CH99),
        "rulings": [dict(ruling_number=a, hts_code=b, title=c, summary=d) for a, b, c, d in _SEED_RULINGS],
        "eccn": list(_SEED_ECCN),
    }


# --------------------------------------------------------------------------- orchestration
def ingest(data_dir: Path, db_path: str, seed_sample: bool = False) -> Dict[str, int]:
    db = Database(db_path)
    db.init_schema()
    repos = Repos.create(db)
    files = detect_files(data_dir)
    if data_dir.exists():
        for path in sorted(p for p in data_dir.rglob("*") if p.is_file()):
            reason = UNSUPPORTED_FILES.get(path.name.lower())
            if reason:
                print(f"  NOT INGESTED: {path} - {reason}")
    raw_sources: Dict[str, List[Dict[str, Any]]] = {}
    digest = hashlib.sha256()
    for ds, path in files.items():
        raw_sources[ds] = read_records(path)
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        print(f"  found {ds:8s} <- {path} ({len(raw_sources[ds])} records)")
    seeded = False
    if not files and seed_sample:
        raw_sources = seed_records()
        digest.update(b"seed-sample-v1")
        seeded = True
        print("  ./data is empty: loading illustrative SAMPLE dataset (chapters 61, 73, 84, 85, 94, 99, rulings, ECCNs)")
    normalizers = {
        "hts": normalize_hts,
        "notes": normalize_notes,
        "ch99": normalize_ch99,
        "rulings": normalize_rulings,
        "eccn": normalize_eccn,
        "csl": normalize_csl,
    }
    sources = {}
    for ds, records in raw_sources.items():
        normalized = normalizers[ds](records)
        if not normalized:
            source = files.get(ds, "sample dataset")
            print(f"  WARNING: {source} contained no usable {ds} records; existing records were left unchanged.")
            continue
        sources[ds] = normalized
    if not sources:
        print("No recognised data files found. Drop htsdata.json/notes.json/ch99.json/cross_rulings.json/eccn.json into "
              f"{data_dir} or re-run with --seed-sample.", file=sys.stderr)
        return {}
    counts: Dict[str, int] = {}
    if not seeded and repos.meta.get("dataset_is_sample") == "1":
        empty_replacers = {
            "hts": lambda: repos.hts.replace_all([]),
            "notes": lambda: repos.notes.replace_all([]),
            "ch99": lambda: repos.ch99.replace_all([]),
            "rulings": lambda: repos.rulings.replace_all([]),
            "eccn": lambda: repos.eccn.replace_all([]),
            "csl": lambda: repos.csl.replace_all([]),
        }
        for ds, clear_records in empty_replacers.items():
            if ds not in sources:
                clear_records()
    if "hts" in sources:
        nodes = sources["hts"]; repos.hts.replace_all(nodes); counts["hts_nodes"] = len(nodes)
    if "notes" in sources:
        notes = sources["notes"]; repos.notes.replace_all(notes); counts["legal_notes"] = len(notes)
    if "ch99" in sources:
        ms = sources["ch99"]; repos.ch99.replace_all(ms); counts["ch99_measures"] = len(ms)
    if "rulings" in sources:
        rs = sources["rulings"]; repos.rulings.replace_all(rs); counts["rulings"] = len(rs)
    if "eccn" in sources:
        es = sources["eccn"]; repos.eccn.replace_all(es); counts["eccn"] = len(es)
    if "csl" in sources:
        entities = sources["csl"]; repos.csl.replace_all(entities); counts["csl_entities"] = len(entities)
    version = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{digest.hexdigest()[:10]}"
    repos.meta.set("dataset_version", version)
    repos.meta.set("dataset_synced_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    repos.meta.set("dataset_is_sample", "1" if seeded else "0")
    with db.session(write=True) as c:  # new dataset => stale cached audit trails must not be served
        c.execute("DELETE FROM response_cache")
    print(f"Ingested: {counts}\nDataset version: {version}")
    return counts


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Ingest tariff, legal notes, Chapter 99, CROSS rulings and ECCN data.")
    ap.add_argument("--data-dir", default=get_settings().data_dir)
    ap.add_argument("--db", default=get_settings().database_path)
    ap.add_argument("--seed-sample", action="store_true", help="load illustrative sample data if --data-dir has no datasets")
    args = ap.parse_args(argv)
    print(f"Ingesting from {args.data_dir} into {args.db}")
    return 0 if ingest(Path(args.data_dir), args.db, args.seed_sample) else 1


if __name__ == "__main__":
    raise SystemExit(main())
