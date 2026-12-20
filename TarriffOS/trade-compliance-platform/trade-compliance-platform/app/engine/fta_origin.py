"""Deterministic FTA / preference eligibility and origin-document validation.

Eligibility is derived from the HTS ``special_rate`` program indicators on the classified line
(e.g. ``Free (A+,AU,KR,S)``) intersected with each program's member countries. Rules of origin are
product-specific; the RVC threshold used here is a screening default, and every result says so.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Set

from app.config import Settings
from app.database import Repos, normalize_code
from app.engine.tariff_stacker import COLUMN_2_COUNTRIES, PreferenceClaim, parse_rate, parse_special_rate
from app.models.schemas import DocumentFinding, FTAResult, OriginDocument, ProgramEligibility


@dataclass(frozen=True)
class Program:
    code: str
    name: str
    symbols: frozenset
    members: frozenset
    destination: str = "US"
    rvc_threshold_pct: Optional[float] = 35.0
    rvc_method: str = "build-up (cost of local materials + direct processing) as % of appraised value"
    cert_validity_days: Optional[int] = None
    documents: tuple = ()
    notes: tuple = ()


_STD_DOCS = ("Written origin certification / declaration supported by production and cost records",
             "Commercial invoice and packing list consistent with the certification",
             "Direct-shipment evidence (bills of lading) showing no processing in transit")

PROGRAMS: Dict[str, Program] = {p.code: p for p in [
    Program("USMCA", "United States-Mexico-Canada Agreement", frozenset({"S", "S+"}), frozenset({"CA", "MX"}),
            rvc_threshold_pct=60.0,
            rvc_method="transaction-value method (60%; net-cost 50% for many goods; 75% for core auto parts)",
            cert_validity_days=4 * 365,
            documents=("USMCA certification of origin with the 9 minimum data elements (importer, exporter or producer)",
                       "Producer/exporter supporting records retained 5 years",
                       "Commercial invoice and packing list"),
            notes=("Product-specific rules (tariff shift / RVC / labour value content) in USMCA Annex 4-B govern; "
                   "textile/apparel goods typically follow yarn-forward rules rather than RVC.",)),
    Program("AGOA", "African Growth and Opportunity Act",
            frozenset({"D"}),
            frozenset({"BJ", "BW", "BF", "BI", "CV", "CM", "TD", "KM", "CG", "CD", "CI", "DJ", "GQ", "ER", "SZ", "ET", "GA",
                       "GM", "GH", "GN", "GW", "KE", "LS", "LR", "MG", "MW", "ML", "MR", "MU", "MZ", "NA", "NE", "NG",
                       "RW", "ST", "SN", "SC", "SL", "SO", "ZA", "SS", "TZ", "TG", "UG", "ZM", "ZW"}),
            rvc_threshold_pct=35.0,
            rvc_method="35% value-added: cost of beneficiary-country materials + direct processing costs",
            documents=("AGOA certificate of origin / exporter declaration",
                       "Export visa / textile-visa from the beneficiary-country authority (apparel and textile goods)",
                       "Direct-shipment evidence"),
            notes=("Country eligibility is re-determined annually by the President and the programme is time-limited by "
                   "statute: confirm current authorization and the country's status (set FTA_SUNSETS to model a sunset).",)),
    Program("KORUS", "US-Korea FTA", frozenset({"KR"}), frozenset({"KR"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("AUSFTA", "US-Australia FTA", frozenset({"AU"}), frozenset({"AU"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("CHILE", "US-Chile FTA", frozenset({"CL"}), frozenset({"CL"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("COLOMBIA", "US-Colombia TPA", frozenset({"CO"}), frozenset({"CO"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("PANAMA", "US-Panama TPA", frozenset({"PA"}), frozenset({"PA"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("PERU", "US-Peru TPA", frozenset({"PE"}), frozenset({"PE"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("SINGAPORE", "US-Singapore FTA", frozenset({"SG"}), frozenset({"SG"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("MOROCCO", "US-Morocco FTA", frozenset({"MA"}), frozenset({"MA"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("OMAN", "US-Oman FTA", frozenset({"OM"}), frozenset({"OM"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("BAHRAIN", "US-Bahrain FTA", frozenset({"BH"}), frozenset({"BH"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("JORDAN", "US-Jordan FTA", frozenset({"JO"}), frozenset({"JO"}), documents=_STD_DOCS),
    Program("ISRAEL", "US-Israel FTA", frozenset({"IL"}), frozenset({"IL"}),
            documents=("Form A / EUR-style invoice declaration for Israel",) + _STD_DOCS),
    Program("CAFTA-DR", "Dominican Republic-Central America FTA", frozenset({"P", "P+"}),
            frozenset({"CR", "DO", "SV", "GT", "HN", "NI"}), cert_validity_days=4 * 365, documents=_STD_DOCS),
    Program("CBERA", "Caribbean Basin Economic Recovery Act", frozenset({"E"}),
            frozenset({"AG", "AW", "BS", "BB", "BZ", "VG", "CW", "DM", "GD", "GY", "HT", "JM", "MS", "KN", "LC", "VC", "TT", "PA"}),
            documents=_STD_DOCS),
    Program("GSP", "Generalized System of Preferences", frozenset({"A", "A+", "A*"}),
            frozenset({"IN", "ID", "TH", "BR", "TR", "PK", "BD", "KH", "NP", "PH", "UA", "UZ", "KE", "ZA", "EG", "LK"}),
            documents=("GSP Form A (or equivalent importer declaration)",) + _STD_DOCS,
            notes=("GSP has statutory sunset dates; verify current authorization (FTA_SUNSETS).",)),
]}


class FTAEngine:
    def __init__(self, repos: Repos, settings: Settings):
        self.repos = repos
        self.settings = settings

    # ---- eligibility
    def eligible_programs(self, hts_code: str, origin: str, destination: str,
                          entry_date: Optional[date] = None) -> tuple[List[ProgramEligibility], Dict[str, PreferenceClaim], str, List[str]]:
        on = entry_date or date.today()
        origin, destination = origin.upper(), destination.upper()
        warnings: List[str] = []
        node = self.repos.hts.resolve_rates(normalize_code(hts_code))
        if node is None:
            raise LookupError(f"HTS code {hts_code} not found in the ingested tariff schedule")
        mfn = node["general_rate"] or "n/a"
        if destination != "US":
            return [], {}, mfn, ["Preference programs are modelled for US destination (HTSUS special-rate indicators) only."]
        if origin in COLUMN_2_COUNTRIES:
            return [], {}, mfn, [f"Origin {origin} is subject to Column 2 duty rates; no preferential programs apply."]
        if node.get("rate_source_code") and node["rate_source_code"] != node["code"]:
            warnings.append(f"Special-rate indicators inherited from HTS {node['rate_source_code']}.")
        entries = parse_special_rate(node["special_rate"])
        sunsets = self.settings.fta_sunset_map
        out: List[ProgramEligibility] = []
        claims: Dict[str, PreferenceClaim] = {}
        for prog in PROGRAMS.values():
            if origin not in prog.members or prog.destination != destination:
                continue
            for entry in entries:
                matched = [s for s in entry.programs if s in prog.symbols]
                if not matched:
                    continue
                status = "ACTIVE"
                notes = list(prog.notes)
                sunset = sunsets.get(prog.code)
                if sunset and on > sunset:
                    status = "LAPSED"
                    notes.append(f"Configured statutory sunset {sunset.isoformat()} has passed; preference not claimable "
                                 "unless the programme has since been renewed (update FTA_SUNSETS).")
                out.append(ProgramEligibility(
                    program=prog.code, program_name=prog.name, symbol_matched=matched[0],
                    preferential_rate=entry.rate.raw, rvc_threshold_pct=prog.rvc_threshold_pct,
                    required_documents=list(prog.documents), authorization_status=status, notes=notes))
                if status == "ACTIVE":
                    claims[prog.code] = PreferenceClaim(prog.code, prog.name, entry.rate)
                break
        return out, claims, mfn, warnings

    def check(self, *, hts_code: str, origin: str, destination: str = "US",
              document: Optional[OriginDocument] = None, entry_date: Optional[date] = None,
              evaluate_documents: bool = False) -> tuple[FTAResult, Optional[PreferenceClaim]]:
        on = entry_date or date.today()
        programs, claims, mfn, warnings = self.eligible_programs(hts_code, origin, destination, on)
        active = [p for p in programs if p.authorization_status == "ACTIVE"]
        result = FTAResult(
            hts_code=normalize_code(hts_code), origin_country=origin.upper(), destination_country=destination.upper(),
            mfn_rate=mfn, eligible=bool(active), programs=programs, warnings=warnings)
        if not programs:
            result.documentation_status = "NOT_EVALUATED"
            return result, None
        # choose the lowest-rate active program (documents may force the claimed program)
        def rate_key(p: ProgramEligibility) -> float:
            r = parse_rate(p.preferential_rate)
            return r.ad_valorem_pct + sum(s.amount_usd for s in r.specific) * 100
        chosen: Optional[ProgramEligibility] = None
        if document and document.program:
            chosen = next((p for p in active if p.program == document.program.upper()), None)
        if chosen is None and active:
            chosen = sorted(active, key=rate_key)[0]
        result.selected_program = chosen.program if chosen else None
        result.document_checklist = list(chosen.required_documents) if chosen else []
        if chosen is None:
            result.documentation_status = "NOT_EVALUATED"
            return result, None
        if not (evaluate_documents or document is not None):
            result.documentation_status = "NOT_EVALUATED"
            return result, None
        findings = self._validate_document(PROGRAMS[chosen.program], document, on)
        result.findings = findings
        errors = [f for f in findings if f.severity == "ERROR"]
        warns = [f for f in findings if f.severity == "WARNING"]
        result.documentation_status = "NON_COMPLIANT" if errors else "INCOMPLETE" if warns else "COMPLIANT"
        claim = claims.get(chosen.program) if result.documentation_status == "COMPLIANT" else None
        return result, claim

    # ---- documents
    def _validate_document(self, prog: Program, doc: Optional[OriginDocument], on: date) -> List[DocumentFinding]:
        f: List[DocumentFinding] = []
        if doc is None or not (doc.certificate_of_origin or "").strip():
            return [DocumentFinding(code="MISSING", severity="ERROR",
                                    message=f"No {prog.code} origin certification supplied; preference cannot be claimed.")]
        if doc.program and doc.program.upper() != prog.code:
            f.append(DocumentFinding(code="PROGRAM_MISMATCH", severity="ERROR",
                                     message=f"Document claims {doc.program.upper()} but the eligible programme is {prog.code}."))
        if doc.issue_date and doc.issue_date > on:
            f.append(DocumentFinding(code="NOT_YET_VALID", severity="ERROR",
                                     message=f"Certification issue date {doc.issue_date} is after the entry date {on}."))
        expiry: Optional[date] = doc.expiry_date
        if expiry is None and doc.issue_date and prog.cert_validity_days:
            expiry = doc.issue_date + timedelta(days=prog.cert_validity_days)
            f.append(DocumentFinding(code="VALIDITY_UNKNOWN", severity="INFO",
                                     message=f"No expiry supplied; applying programme default validity "
                                             f"({prog.cert_validity_days // 365} years) -> {expiry}."))
        if expiry is None:
            msg = ("Issue date supplied but no expiry date, and this programme has no fixed default validity; confirm validity."
                   if doc.issue_date else "Neither expiry nor issue date supplied; validity cannot be confirmed.")
            f.append(DocumentFinding(code="VALIDITY_UNKNOWN", severity="WARNING", message=msg))
        elif expiry < on:
            f.append(DocumentFinding(code="EXPIRED", severity="ERROR", message=f"Certification expired on {expiry}; entry date {on}."))
        if prog.rvc_threshold_pct is not None:
            if doc.regional_value_content_pct is None:
                f.append(DocumentFinding(code="RVC_NOT_PROVIDED", severity="WARNING",
                                         message=f"Regional value content not provided; {prog.code} screening default is "
                                                 f"{prog.rvc_threshold_pct:g}% ({prog.rvc_method})."))
            elif doc.regional_value_content_pct < prog.rvc_threshold_pct:
                f.append(DocumentFinding(code="INSUFFICIENT_RVC", severity="ERROR",
                                         message=f"RVC {doc.regional_value_content_pct:g}% is below the {prog.rvc_threshold_pct:g}% "
                                                 f"screening threshold for {prog.code}. A product-specific rule may still be met via tariff shift."))
        if not any(x.severity in ("ERROR", "WARNING") for x in f):
            f.append(DocumentFinding(code="OK", severity="INFO", message=f"{prog.code} documentation passes screening checks."))
        return f
