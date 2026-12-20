"""Dual-use EAR / ECCN screener (CCL retrieval + Pro technical-parameter comparison) and PGA flags.

The LLM only maps technical parameters to the retrieved ECCN text. Everything that produces a legal-looking
conclusion (control reasons, license determination, exceptions, PGA flags) is deterministic and sourced from the
ingested ECCN data or the rule tables below. The Commerce Country Chart is simplified; results say so.
"""
from __future__ import annotations

import asyncio
import re
from typing import Dict, List, Optional

from app.config import Settings
from app.database import Repos, normalize_code
from app.engine.gri_graph import LLM, SYSTEM_BASE, clamp
from app.models.schemas import (
    ExportScreenRequest, ExportScreenResult, LLMECCNScreen, PGAFlag, ParamCheck, ReasonForControl,
)

# ---- simplified country groups (EAR Supp. 1 to Part 740) -------------------------------------------------
GROUP_A1 = {"AU", "AT", "BE", "BG", "CA", "HR", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IS", "IE", "IT", "JP", "LV",
            "LT", "LU", "MT", "NL", "NZ", "NO", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "CH", "TR", "GB", "US", "KR", "AR", "IN"}
GROUP_D1 = {"AM", "AZ", "BY", "MM", "KH", "CN", "GE", "IQ", "KZ", "KP", "KG", "LA", "LY", "MO", "MD", "MN", "RU", "TJ", "TM",
            "UZ", "VE", "VN", "YE"}
GROUP_E1 = {"IR", "KP", "SY"}
GROUP_E2 = {"CU"}

REASON_TEXT = {
    "NS": "National Security (NS1/NS2)", "RS": "Regional Stability", "MT": "Missile Technology",
    "NP": "Nuclear Nonproliferation", "CB": "Chemical & Biological Weapons", "CC": "Crime Control",
    "AT": "Anti-Terrorism", "EI": "Encryption Items", "FC": "Firearms Convention", "SL": "Surreptitious Listening",
    "UN": "United Nations embargo", "SI": "Significant Items", "XP": "Short Supply",
}

# ---- PGA rules: (HTS prefix or None, keywords, agency, rationale) ----------------------------------------
PGA_RULES = [
    (("02", "03", "04", "07", "08", "09", "10", "11", "15", "16", "17", "18", "19", "20", "21", "22", "23", "24"), None, "FDA", "Food, beverages, additives and tobacco are FDA-regulated (prior notice, FSVP, facility registration)."),
    (("3003", "3004", "3005", "3006", "9018", "9019", "9020", "9021", "9022"), None, "FDA", "Drugs, biologics and medical devices require FDA entry review (device listing / establishment registration)."),
    (("33",), None, "FDA", "Cosmetics are FDA-regulated (MoCRA facility registration and product listing)."),
    (("8517", "8518", "8525", "8526", "8527", "8528", "8543", "8471", "8473"), None, "FCC", "Radiofrequency devices/unintentional radiators must have an FCC equipment authorization (47 CFR parts 2/15; FCC Form 740)."),
    (("28", "29", "38", "32"), None, "EPA", "Chemicals and mixtures are subject to TSCA import certification (positive/negative)."),
    (("8407", "8408", "8701", "8702", "8703", "8704", "8711", "8433", "8432"), None, "EPA", "Engines and nonroad/vehicle products require EPA emissions-compliance declarations (Form 3520-1 / 3520-21)."),
    (("61", "62", "63", "95", "9401", "9403", "9404", "9503", "9504", "9505"), None, "CPSC", "Consumer, children's and furnishing products may need CPSIA / flammable-fabric / furniture-stability certification (Children's/General Certificate of Conformity)."),
    (("8507",), ("lithium", "battery"), "DOT", "Lithium batteries are regulated hazardous materials for transport (PHMSA, 49 CFR 173.185)."),
    (("01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12", "44"), None, "USDA", "Plant, animal and wood products may require APHIS permits/inspection (Lacey Act declaration for wood)."),
    (("87",), None, "NHTSA", "Motor vehicles and equipment require DOT HS-7 declaration (FMVSS conformity)."),
    (("93",), None, "ATF", "Firearms, ammunition and explosives require ATF import permits (Form 6)."),
]
PGA_KEYWORDS = [
    (("wireless", "bluetooth", "wifi", "wi-fi", "radio", "transmitter", "cellular"), "FCC", "Contains an intentional radiator (wireless/RF) function: FCC authorization expected."),
    (("lithium", "li-ion"), "DOT", "Lithium cells/batteries are dangerous goods for transport."),
    (("child", "children", "toy", "infant", "baby"), "CPSC", "Children's product indicators: CPSIA testing and Children's Product Certificate expected."),
    (("food", "supplement", "cosmetic", "medical device"), "FDA", "Product wording indicates FDA-regulated goods."),
]


class ExportScreener:
    def __init__(self, repos: Repos, llm: LLM, settings: Settings):
        self.repos, self.llm, self.settings = repos, llm, settings

    # ------------------------------------------------------------------ PGA (deterministic)
    @staticmethod
    def pga_flags(hts_code: Optional[str], text: str) -> List[PGAFlag]:
        flags: Dict[str, PGAFlag] = {}
        digits = normalize_code(hts_code)
        if digits:
            for prefixes, kw, agency, why in PGA_RULES:
                if any(digits.startswith(p) for p in prefixes):
                    if kw and not any(k in text.lower() for k in kw):
                        continue
                    flags.setdefault(agency, PGAFlag(agency=agency, rationale=why, basis=f"HTS {digits[:4]}"))
        low = text.lower()
        for kws, agency, why in PGA_KEYWORDS:
            hit = next((k for k in kws if k in low), None)
            if hit and agency not in flags:
                flags[agency] = PGAFlag(agency=agency, rationale=why, basis=f"keyword '{hit}'")
        return list(flags.values())

    # ------------------------------------------------------------------ license logic (deterministic, simplified)
    @staticmethod
    def license_for_reason(reason: str, dest: Optional[str]) -> tuple[Optional[bool], str]:
        if not dest:
            return None, "No destination supplied; license determination requires a destination country."
        r = reason.upper()
        if dest in GROUP_E1 | GROUP_E2:
            return True, f"{dest} is an embargoed / terrorist-supporting destination (Country Group E): license required."
        if r in ("NS1", "RS1", "MT1", "NP1", "CB1", "CC1", "SL1"):
            return (dest != "CA"), "Applies to all destinations except Canada (simplified Commerce Country Chart)."
        if r in ("NS2", "RS2"):
            return (dest not in GROUP_A1), "Applies outside Country Group A:1 (simplified)."
        if r == "NS":
            return (dest in GROUP_D1 or dest not in GROUP_A1), "NS control: license required outside Country Group A:1 (simplified)."
        if r in ("RS", "MT", "NP", "CB", "CC", "UN"):
            return (dest != "CA"), "Reason-for-control applies broadly; consult the Commerce Country Chart for the exact column."
        if r == "AT":
            return False, "AT controls bite only on Country Group E destinations."
        if r == "EI":
            return (dest in GROUP_D1 or dest not in GROUP_A1), "Encryption (EI): license exceptions ENC/mass-market may apply; D:1 destinations are restricted."
        return None, "Reason not modelled; consult the Commerce Country Chart."

    # ------------------------------------------------------------------ main
    async def screen(self, req: ExportScreenRequest) -> ExportScreenResult:
        p = req.product
        spec_txt = "; ".join(f"{k}: {v}" for k, v in p.technical_specs.items())
        text = " ".join(filter(None, [p.name, p.description, p.function, spec_txt]))
        candidates = await asyncio.to_thread(self.repos.eccn.search, text, 8)
        ear99 = await asyncio.to_thread(self.repos.eccn.get, "EAR99")
        cand_codes = [c["eccn"] for c in candidates if c["eccn"] != "EAR99"]
        warnings = ["Country-chart logic is simplified; Entity List / end-user / end-use screening (Parts 744, 746) is NOT performed.",
                    "Final ECCN self-classification is the exporter's legal responsibility; confirm with BIS (CCATS) if uncertain."]
        pga = self.pga_flags(req.hts_code, text)

        if not candidates:
            return self._build(req, "EAR99", ear99, [], [], 0.4,
                               "No Commerce Control List entry matched the product text; defaulting to EAR99 (subject to the EAR, "
                               "not on the CCL).", cand_codes, pga, warnings)

        cand_txt = "\n".join(
            f"[{c['eccn']}] {c['description']} | control reasons: {c['control_reasons']} | technical parameters: {c['technical_parameters'] or 'n/a'}"
            for c in candidates)
        prompt = (
            "PRODUCT\n" + f"Description: {p.description}\nFunction: {p.function}\nTechnical specs: {spec_txt or 'none provided'}\n"
            f"End use: {req.end_use or 'unspecified'}\n\nCOMMERCE CONTROL LIST CANDIDATES (retrieved)\n{cand_txt}\n\n"
            "TASK: Compare the product's technical parameters against each candidate's control parameters. If the product meets or "
            "exceeds the parameters of exactly one candidate (or its description covers the item), return that ECCN in matched_eccn. "
            "If none are met, return 'EAR99'. List the individual parameter comparisons in parameter_checks (meets_control=null "
            "when the product data is insufficient). Do not invent ECCNs outside the list."
        )
        out = await self.llm.generate(model=self.settings.pro_model, system=SYSTEM_BASE, prompt=prompt, schema=LLMECCNScreen)
        matched = (out.matched_eccn or "EAR99").strip().upper()
        entry = next((c for c in candidates if c["eccn"].upper() == matched), None)
        conf = clamp(out.confidence)
        if matched != "EAR99" and entry is None:
            warnings.append(f"Model proposed ECCN {matched} not present in retrieved CCL candidates; reverted to EAR99 for review.")
            matched, conf = "EAR99", min(conf, 0.3)
        if matched != "EAR99" and any(c.meets_control is None for c in out.parameter_checks):
            warnings.append("Some control parameters could not be evaluated from the supplied specs; provide them to confirm.")
            conf = min(conf, 0.7)
        return self._build(req, matched, entry or ear99, out.parameter_checks, [], conf, out.reasoning, cand_codes, pga, warnings)

    def _build(self, req: ExportScreenRequest, eccn: str, entry: Optional[Dict], checks: List[ParamCheck],
               _unused: list, conf: float, reasoning: str, cands: List[str], pga: List[PGAFlag],
               warnings: List[str]) -> ExportScreenResult:
        is_ear99 = eccn == "EAR99"
        dest = req.destination_country
        reasons: List[ReasonForControl] = []
        license_required: Optional[bool] = False if is_ear99 else None
        exceptions: List[str] = []
        if is_ear99:
            if dest in GROUP_E1 | GROUP_E2:
                license_required = True
                reasons.append(ReasonForControl(reason="EMBARGO", description="Embargoed destination",
                                                license_required_for_destination=True,
                                                note="EAR99 items to Country Group E destinations generally require a license."))
            elif dest is None:
                license_required = None
                warnings.append("EAR99 is NLR to most destinations, but destination, end-use and end-user must still be screened.")
            else:
                reasons.append(ReasonForControl(reason="NLR", description="No license required (EAR99) for this destination absent prohibited end-use/user",
                                                license_required_for_destination=False))
        elif entry:
            raw = [r.strip() for r in re.split(r"[,;/]", entry.get("control_reasons") or "") if r.strip()]
            flags: List[Optional[bool]] = []
            for r in raw:
                needed, note = self.license_for_reason(r, dest)
                flags.append(needed)
                reasons.append(ReasonForControl(reason=r, description=REASON_TEXT.get(re.sub(r"\d", "", r.upper()), r),
                                                license_required_for_destination=needed, note=note))
            if flags and all(f is not None for f in flags):
                license_required = any(flags)
            elif any(f is True for f in flags):
                license_required = True
            exceptions = [e.strip() for e in re.split(r"[,;/]", entry.get("license_exceptions") or "") if e.strip()]
            if dest in GROUP_E1 | GROUP_E2:
                warnings.append("License exceptions are generally unavailable for Country Group E destinations.")
                exceptions = []
        return ExportScreenResult(
            eccn=eccn, is_ear99=is_ear99, eccn_description=entry["description"] if entry else None,
            category=entry.get("category") if entry else None, product_group=entry.get("product_group") if entry else None,
            reasons_for_control=reasons, license_required=license_required, license_exceptions=exceptions,
            parameter_comparison=list(checks), candidates_considered=cands, pga_flags=pga,
            confidence_score=round(conf, 2), reasoning=reasoning, warnings=warnings)
