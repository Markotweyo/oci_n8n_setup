"""Deterministic stacked-duty engine. No LLM arithmetic anywhere in this module."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Sequence

from app.config import Settings
from app.database import Repos, normalize_code
from app.models.schemas import (
    DeMinimisResult, DutyComponent, DutyStackResponse, OriginDutyResult, ParsedRate,
    PreferenceApplied, SpecialRateEntry, SpecificComponent,
)

COLUMN_2_COUNTRIES = {"CU", "KP", "RU", "BY"}  # no NTR/MFN status -> HTSUS Column 2 ("other") rates

_UNIT_MAP = {
    "kg": "kg", "kg.": "kg", "no": "unit", "no.": "unit", "number": "unit", "each": "unit", "unit": "unit",
    "pc": "unit", "pcs": "unit", "doz": "dozen", "doz.": "dozen", "dozen": "dozen", "pr": "pair",
    "pr.": "pair", "pair": "pair", "l": "liter", "liter": "liter", "liters": "liter", "m2": "m2",
    "m²": "m2", "m": "m", "t": "ton", "ton": "ton", "gross": "gross",
}
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_CENTS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:¢|cents?)\s*/\s*([A-Za-z0-9²\.]+)", re.I)
_USD_RE = re.compile(r"\$\s*(\d+(?:\.\d+)?)\s*/\s*([A-Za-z0-9²\.]+)", re.I)


# --------------------------------------------------------------------------- rate parsing
def parse_rate(text: Optional[str]) -> ParsedRate:
    raw = (text or "").strip()
    if not raw:
        return ParsedRate(raw="", kind="unknown", requires_review=False)
    low = raw.lower()
    if low.startswith("free") and "+" not in low:
        return ParsedRate(raw=raw, kind="free")
    ad_val = 0.0
    specific: List[SpecificComponent] = []
    review = False
    matched_any = False
    for part in raw.split("+"):
        part = part.strip()
        if not part:
            continue
        m_cents, m_usd, m_pct = _CENTS_RE.search(part), _USD_RE.search(part), _PCT_RE.search(part)
        if m_cents:
            matched_any = True
            unit = _UNIT_MAP.get(m_cents.group(2).lower().rstrip("."), None)
            if unit is None:
                review = True
                unit = m_cents.group(2).lower()
            specific.append(SpecificComponent(amount_usd=round(float(m_cents.group(1)) / 100.0, 6), per=unit))
        elif m_usd:
            matched_any = True
            unit = _UNIT_MAP.get(m_usd.group(2).lower().rstrip("."), None)
            if unit is None:
                review = True
                unit = m_usd.group(2).lower()
            specific.append(SpecificComponent(amount_usd=float(m_usd.group(1)), per=unit))
        elif m_pct:
            matched_any = True
            ad_val += float(m_pct.group(1))
        elif part.lower().startswith("free"):
            matched_any = True
        else:
            review = True
        if re.search(r"\bon\b|\bsee\b|\bapplicable\b|\bthe rate\b", part, re.I):
            review = True
    if not matched_any:
        return ParsedRate(raw=raw, kind="unknown", requires_review=True)
    if specific and ad_val:
        kind = "compound"
    elif specific:
        kind = "specific"
    elif ad_val:
        kind = "ad_valorem"
    else:
        kind = "free"
    return ParsedRate(raw=raw, kind=kind, ad_valorem_pct=ad_val, specific=specific, requires_review=review)


_SPECIAL_RE = re.compile(r"([^()]*?\S)\s*\(([A-Z][A-Z0-9+*,\s]*)\)")


def parse_special_rate(text: Optional[str]) -> List[SpecialRateEntry]:
    """Parse e.g. 'Free (A+,AU,KR) 4.5% (CO)' into [(Free, [A+,AU,KR]), (4.5%, [CO])]."""
    out: List[SpecialRateEntry] = []
    for m in _SPECIAL_RE.finditer(text or ""):
        rate_txt = m.group(1).strip()
        programs = [p.strip() for p in m.group(2).split(",") if p.strip()]
        if rate_txt and programs:
            out.append(SpecialRateEntry(rate=parse_rate(rate_txt), programs=programs))
    return out


# --------------------------------------------------------------------------- amounts
def compute_amount(rate: ParsedRate, customs_value: float, quantity: Optional[float],
                   weight_kg: Optional[float]) -> tuple[float, str, List[str]]:
    """Return (amount_usd, human description, warnings)."""
    warnings: List[str] = []
    parts: List[str] = []
    total = 0.0
    if rate.kind == "free":
        return 0.0, "Free", warnings
    if rate.kind == "unknown":
        return 0.0, rate.raw or "rate not available", ["Duty rate could not be parsed; manual review required."]
    if rate.ad_valorem_pct:
        total += customs_value * rate.ad_valorem_pct / 100.0
        parts.append(f"{rate.ad_valorem_pct:g}% ad valorem")
    for comp in rate.specific:
        base: Optional[float]
        if comp.per == "kg":
            base = weight_kg
        elif comp.per in ("unit", "pair"):
            base = quantity
        elif comp.per == "dozen":
            base = quantity / 12.0 if quantity else None
        elif comp.per == "gross":
            base = quantity / 144.0 if quantity else None
        else:
            base = None
        label = f"${comp.amount_usd:.4f}/{comp.per}"
        if base is None:
            warnings.append(f"Specific duty {label} needs {'weight_kg' if comp.per == 'kg' else 'quantity'}; component omitted.")
            parts.append(f"{label} (not computed)")
        else:
            total += comp.amount_usd * base
            parts.append(label)
    if rate.requires_review:
        warnings.append(f"Rate text '{rate.raw}' contains qualifiers; verify manually.")
    return round(total, 2), " + ".join(parts) or rate.raw, warnings


@dataclass
class PreferenceClaim:
    program: str
    program_name: str
    rate: ParsedRate


def _measure_amount(m: Dict, value: float, qty: Optional[float], weight: Optional[float]) -> tuple[float, str, List[str]]:
    rate = ParsedRate(raw="", kind="unknown")
    specific: List[SpecificComponent] = []
    if m.get("specific_amount"):
        specific.append(SpecificComponent(amount_usd=float(m["specific_amount"]),
                                          per=_UNIT_MAP.get((m.get("specific_unit") or "kg").lower(), "kg")))
    pct = float(m.get("ad_valorem_pct") or 0)
    kind = "compound" if (specific and pct) else "specific" if specific else "ad_valorem" if pct else "free"
    rate = ParsedRate(raw="", kind=kind, ad_valorem_pct=pct, specific=specific)
    return compute_amount(rate, value, qty, weight)


# --------------------------------------------------------------------------- stacker
class TariffStacker:
    def __init__(self, repos: Repos, settings: Settings):
        self.repos = repos
        self.settings = settings

    def stack(self, *, hts_code: str, origin: str, destination: str, customs_value: float,
              quantity: Optional[float] = None, weight_kg: Optional[float] = None,
              entry_date: Optional[date] = None, preference: Optional[PreferenceClaim] = None,
              potential_preference: Optional[PreferenceClaim] = None) -> OriginDutyResult:
        digits = normalize_code(hts_code)
        origin, destination = origin.upper(), destination.upper()
        node = self.repos.hts.resolve_rates(digits) if destination == "US" else None
        if destination == "US" and node is None:
            raise LookupError(f"HTS code {hts_code} not found in the ingested tariff schedule")
        warnings: List[str] = []
        components: List[DutyComponent] = []

        # 1) base duty (MFN / Column 2 / preference)
        mfn_amount = 0.0
        pref_applied: Optional[PreferenceApplied] = None
        if node is not None:
            use_col2 = origin in COLUMN_2_COUNTRIES
            general = parse_rate(node["other_rate"] if use_col2 else node["general_rate"])
            if not (node["general_rate"] or "").strip():
                warnings.append("No duty rate found on this HTS line or its ancestors; base duty assumed 0.")
            mfn_amount, mfn_desc, w = compute_amount(general, customs_value, quantity, weight_kg)
            warnings += w
            base_amount, base_desc, base_rate = mfn_amount, mfn_desc, general
            if preference is not None and not use_col2:
                base_amount, base_desc, w2 = compute_amount(preference.rate, customs_value, quantity, weight_kg)
                warnings += w2
                base_rate = preference.rate
                pref_applied = PreferenceApplied(program=preference.program, program_name=preference.program_name,
                                                 rate_description=base_desc)
            ctype = "PREFERENTIAL" if pref_applied else ("COLUMN_2" if use_col2 else "MFN")
            label = (f"{pref_applied.program_name} preferential duty" if pref_applied
                     else "Column 2 (non-NTR) duty" if use_col2 else "MFN / General duty")
            components.append(DutyComponent(
                label=label, component_type=ctype, basis=base_desc,
                rate_pct=base_rate.ad_valorem_pct or None, amount_usd=round(base_amount, 2),
                notes=f"Rate inherited from HTS {node['rate_source_code']}" if node.get("rate_source_code") and node["rate_source_code"] != node["code"] else None))
        else:
            warnings.append(f"Base MFN duty is only computed for US destination; destination is {destination}.")

        # 2) Chapter 99 overlays
        measures = self.repos.ch99.applicable(digits, origin, destination, entry_date)
        if self.repos.ch99.count() == 0:
            warnings.append(
                "No Chapter 99 overlay data is loaded; this result includes only the base tariff and applicable fees."
            )
        superseded_types = {s.strip().upper() for m in measures for s in (m["supersedes"] or "").split(",") if s.strip()}
        superseded: List[str] = []
        active: List[Dict] = []
        for m in measures:
            if m["measure_type"].upper() in superseded_types:
                superseded.append(f"{m['ch99_code']} ({m['measure_type']}) not stacked: displaced by another applicable measure")
            else:
                active.append(m)
        for m in active:
            amt, desc, w = _measure_amount(m, customs_value, quantity, weight_kg)
            warnings += w
            components.append(DutyComponent(
                label=m["description"], component_type=m["measure_type"], ch99_code=m["ch99_code"], basis=desc,
                rate_pct=float(m["ad_valorem_pct"] or 0) or None, amount_usd=amt, notes=m.get("notes")))

        total = round(sum(c.amount_usd for c in components), 2)

        # 3) de minimis
        dm = self._de_minimis(customs_value, origin, destination, active)
        payable = 0.0 if dm.eligible else total

        # 4) MPF (formal entries to the US only)
        mpf = 0.0
        if destination == "US" and not dm.eligible:
            mpf = round(min(max(customs_value * self.settings.mpf_rate, self.settings.mpf_min_usd),
                            self.settings.mpf_max_usd), 2)
            components.append(DutyComponent(
                label="Merchandise Processing Fee (formal entry)", component_type="MPF",
                basis=f"{self.settings.mpf_rate * 100:.4f}% (min ${self.settings.mpf_min_usd}, max ${self.settings.mpf_max_usd})",
                rate_pct=round(self.settings.mpf_rate * 100, 4), amount_usd=mpf,
                notes="Fee, not duty; excluded from total_duty_usd. Ocean freight adds HMF (0.125%), not modelled."))
            # keep fee out of statutory duty total
        landed = round(customs_value + payable + mpf, 2)

        # 5) potential preference savings
        savings: Optional[float] = None
        if preference is None and potential_preference is not None and node is not None and origin not in COLUMN_2_COUNTRIES:
            alt, _, _ = compute_amount(potential_preference.rate, customs_value, quantity, weight_kg)
            savings = round(max(mfn_amount - alt, 0.0), 2)

        return OriginDutyResult(
            origin_country=origin, destination_country=destination, hts_code=digits,
            customs_value_usd=round(customs_value, 2), components=components,
            total_duty_usd=total, payable_duty_usd=round(payable, 2),
            merchandise_processing_fee_usd=mpf,
            effective_duty_rate_pct=round(payable / customs_value * 100, 3), landed_cost_usd=landed,
            de_minimis=dm, preference=pref_applied, potential_preference_savings_usd=savings,
            superseded_measures=superseded, warnings=sorted(set(warnings)))

    def _de_minimis(self, value: float, origin: str, destination: str, active: Sequence[Dict]) -> DeMinimisResult:
        s = self.settings
        reasons: List[str] = []
        if destination != "US":
            return DeMinimisResult(eligible=False, threshold_usd=s.de_minimis_threshold_usd,
                                   reasons=["De minimis rules modelled for US destination only."])
        if value > s.de_minimis_threshold_usd:
            reasons.append(f"Shipment value ${value:,.2f} exceeds the ${s.de_minimis_threshold_usd:,.0f} threshold.")
        if s.de_minimis_global_suspension:
            reasons.append("Section 321 de minimis treatment is configured as globally suspended (DE_MINIMIS_GLOBAL_SUSPENSION).")
        if origin in s.suspended_origin_set:
            reasons.append(f"De minimis is configured as suspended for origin {origin}.")
        blockers = [m["ch99_code"] for m in active if m["blocks_de_minimis"]]
        if blockers:
            reasons.append("Section 301/232-type measures that exclude de minimis apply: " + ", ".join(blockers) + ".")
        if not reasons:
            reasons.append(f"Value is within ${s.de_minimis_threshold_usd:,.0f} and no exclusion applies: duties not collected.")
        return DeMinimisResult(eligible=not any(not r.startswith("Value is within") for r in reasons),
                               threshold_usd=s.de_minimis_threshold_usd, reasons=reasons)

    def compare(self, *, hts_code: str, origins: Sequence[str], destination: str, customs_value: float,
                quantity: Optional[float], weight_kg: Optional[float], entry_date: Optional[date],
                preferences: Optional[Dict[str, PreferenceClaim]] = None,
                potential: Optional[Dict[str, PreferenceClaim]] = None) -> DutyStackResponse:
        preferences, potential = preferences or {}, potential or {}
        results: List[OriginDutyResult] = []
        for o in dict.fromkeys(x.upper() for x in origins):
            results.append(self.stack(
                hts_code=hts_code, origin=o, destination=destination, customs_value=customs_value,
                quantity=quantity, weight_kg=weight_kg, entry_date=entry_date,
                preference=preferences.get(o), potential_preference=potential.get(o)))
        results.sort(key=lambda r: r.landed_cost_usd)
        node = self.repos.hts.get(normalize_code(hts_code))
        return DutyStackResponse(
            hts_code=normalize_code(hts_code), hts_description=node["full_path"] if node else None, results=results,
            cheapest_origin=results[0].origin_country if results else None,
            most_expensive_origin=results[-1].origin_country if results else None,
            max_savings_usd=round(results[-1].landed_cost_usd - results[0].landed_cost_usd, 2) if results else 0.0)
