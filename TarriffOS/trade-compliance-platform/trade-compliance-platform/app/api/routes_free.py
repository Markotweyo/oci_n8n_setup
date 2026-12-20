"""Free lead-gen tools: fully deterministic, zero LLM cost, no API key required."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from app.database import Repos, normalize_code, section_for_chapter
from app.engine.fta_origin import FTAEngine
from app.engine.tariff_stacker import TariffStacker
from app.models.schemas import (
    Ch99Flag, CitedLegalNote, CslSearchResponse, DutyStackRequest, DutyStackResponse, FTAResult, HTSDetailResponse,
    HTSNodeOut, HTSSearchResponse, ParsedRate,
)

router = APIRouter(prefix="/v1/free", tags=["free tools (no LLM)"])


def node_out(row: Dict[str, Any], score: Optional[float] = None) -> HTSNodeOut:
    parsed = None
    if row.get("general_parsed"):
        try:
            parsed = ParsedRate.model_validate(json.loads(row["general_parsed"]))
        except (ValueError, TypeError):
            parsed = None
    return HTSNodeOut(
        code=row["code"], htsno=row["htsno"] or "", description=row["description"], indent_level=row["indent_level"],
        parent_code=row.get("parent_code"), is_leaf=bool(row["is_leaf"]), path=row.get("full_path"),
        units=row.get("units"), general_rate=row.get("general_rate") or None, special_rate=row.get("special_rate") or None,
        other_rate=row.get("other_rate") or None, rate_source_code=row.get("rate_source_code"),
        general_rate_parsed=parsed, score=round(score, 4) if score is not None else row.get("score"))


def _rate_text(m: Dict[str, Any]) -> str:
    parts = []
    if m["ad_valorem_pct"]:
        parts.append(f"{m['ad_valorem_pct']:g}%")
    if m.get("specific_amount"):
        parts.append(f"${m['specific_amount']:g}/{m.get('specific_unit') or 'kg'}")
    return " + ".join(parts) or "0%"


@router.get("/hts/search", response_model=HTSSearchResponse, summary="Full-text tariff search (FTS5)")
async def search_hts(request: Request,
                     q: str = Query(..., min_length=2, max_length=200, description="Words or an HTS prefix such as 6109.10"),
                     limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                     chapter: Optional[str] = Query(None, pattern=r"^\d{1,2}$"), leaf_only: bool = False) -> HTSSearchResponse:
    repos: Repos = request.app.state.repos
    ch = f"{int(chapter):02d}" if chapter else None
    rows = await asyncio.to_thread(repos.hts.search, q, limit, offset, ch, leaf_only)
    items = []
    for r in rows:
        resolved = await asyncio.to_thread(repos.hts.resolve_rates, r["code"])
        merged = {**r, **{k: resolved[k] for k in ("general_rate", "special_rate", "other_rate", "general_parsed", "rate_source_code")}} if resolved else r
        items.append(node_out(merged, r.get("score")))
    return HTSSearchResponse(query=q, count=len(items), items=items)


@router.get("/csl/search", response_model=CslSearchResponse, summary="Search Trade.gov Consolidated Screening List")
async def search_csl(request: Request, q: str = Query(..., min_length=2, max_length=200),
                     limit: int = Query(20, ge=1, le=100)) -> CslSearchResponse:
    rows = await asyncio.to_thread(request.app.state.repos.csl.search, q, limit)
    return CslSearchResponse(query=q, count=len(rows), items=rows)


@router.get("/hts/{code}", response_model=HTSDetailResponse, summary="Tariff node lineage, legal notes and Chapter 99 flags")
async def get_hts(request: Request, code: str, origin: Optional[str] = Query(None, min_length=2, max_length=2)) -> HTSDetailResponse:
    repos: Repos = request.app.state.repos
    digits = normalize_code(code)
    node = await asyncio.to_thread(repos.hts.resolve_rates, digits)
    if node is None:
        raise HTTPException(404, f"HTS code {code} not found")
    lineage = await asyncio.to_thread(repos.hts.lineage, digits)
    children = await asyncio.to_thread(repos.hts.children, digits)
    chapter = (node.get("chapter") or digits[:2])
    section = section_for_chapter(int(chapter)) if chapter and chapter.isdigit() else None
    notes = await asyncio.to_thread(repos.notes.for_scopes, [chapter] if chapter else [], [section] if section else [])
    flags = await asyncio.to_thread(repos.ch99.applicable, digits, origin.upper() if origin else None, "US", date.today())
    return HTSDetailResponse(
        node=node_out(node), lineage=[node_out(n) for n in lineage], children=[node_out(c) for c in children[:100]],
        legal_notes=[CitedLegalNote(note_ref=n["note_ref"], scope=n["scope"], ref=n["ref"], note_number=n["note_number"],
                                    text_excerpt=n["text"], is_exclusion=bool(n["is_exclusion"])) for n in notes],
        chapter_99_flags=[Ch99Flag(measure_type=m["measure_type"], ch99_code=m["ch99_code"], description=m["description"],
                                   hts_prefix=m["hts_prefix"] or "*", origin_countries=m["origin_countries"] +
                                   (f" (excl. {m['exclude_origins']})" if m["exclude_origins"] else ""),
                                   rate=_rate_text(m), effective_date=m["effective_date"], expiry_date=m["expiry_date"])
                          for m in flags])


@router.post("/duty-stacker", response_model=DutyStackResponse, summary="Deterministic stacked duty calculator")
async def duty_stacker(request: Request, body: DutyStackRequest) -> DutyStackResponse:
    if body.destination_country != "US":
        raise HTTPException(503, {"error": "data_gap", "jurisdiction": body.destination_country,
                                  "message": f"No tariff data loaded for {body.destination_country}."})
    stacker: TariffStacker = request.app.state.stacker
    origins: List[str] = list(dict.fromkeys(([body.origin_country] if body.origin_country else []) + body.candidate_origins))
    if not origins:
        raise HTTPException(422, "Provide origin_country or candidate_origins")
    return await asyncio.to_thread(
        stacker.compare, hts_code=body.hts_code, origins=origins, destination=body.destination_country,
        customs_value=body.customs_value_usd, quantity=body.quantity, weight_kg=body.weight_kg, entry_date=body.entry_date)


@router.get("/fta-check", response_model=FTAResult, summary="FTA eligibility and origin-document checklist")
async def fta_check(request: Request, hts_code: str = Query(..., min_length=4, max_length=16),
                    origin: str = Query(..., min_length=2, max_length=2),
                    destination: str = Query("US", min_length=2, max_length=2),
                    entry_date: Optional[date] = None) -> FTAResult:
    if destination.upper() != "US":
        raise HTTPException(503, {"error": "data_gap", "jurisdiction": destination.upper(),
                                  "message": f"No tariff preference data loaded for {destination.upper()}."})
    fta: FTAEngine = request.app.state.fta
    result, _ = await asyncio.to_thread(fta.check, hts_code=hts_code, origin=origin, destination=destination,
                                        entry_date=entry_date)
    return result
