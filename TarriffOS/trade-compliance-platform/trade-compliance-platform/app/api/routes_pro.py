"""Pro / Enterprise metered endpoints (X-API-Key). Cache hits are free; LLM-backed misses consume 1 unit."""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Dict, List, Optional, Type, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import AuthContext, QuotaService, authenticate, cache_key
from app.config import Settings
from app.database import Repos, normalize_code
from app.engine.export_control import ExportScreener
from app.engine.fta_origin import FTAEngine
from app.engine.gri_graph import ClassificationService
from app.engine.tariff_stacker import PreferenceClaim, TariffStacker
from app.models.schemas import (
    BatchClassifyRequest, BatchClassifyResponse, BatchItemResult, ClassificationResult, ClassificationStatus,
    ClassifyRequest, ExportScreenRequest, ExportScreenResult, FTAResult, TariffEngineerRequest,
    TariffEngineerResponse, UsageResponse,
)

router = APIRouter(prefix="/v1", tags=["pro (metered)"])
M = TypeVar("M", bound=BaseModel)


# --------------------------------------------------------------------------- shared helpers
def _state(request: Request):
    s = request.app.state
    return s.repos, s.settings, s.quota, s.classifier


def _require_llm(request: Request) -> None:
    if not getattr(request.app.state.llm, "configured", True):
        raise HTTPException(503, "GEMINI_API_KEY is not configured on the server; LLM-backed endpoints are unavailable.")


async def _dataset_version(repos: Repos) -> Optional[str]:
    return await asyncio.to_thread(repos.meta.get, "dataset_version")


def classification_payload(req: ClassifyRequest) -> Dict[str, Any]:
    return req.model_dump(mode="json", exclude={"sku"})


async def _cache_lookup(repos: Repos, settings: Settings, model_cls: Type[M], key: str) -> Optional[M]:
    if not settings.cache_enabled:
        return None
    raw = await asyncio.to_thread(repos.cache.get, key)
    return model_cls.model_validate_json(raw) if raw else None


async def _cache_store(repos: Repos, settings: Settings, endpoint: str, key: str, obj: BaseModel) -> None:
    if settings.cache_enabled:
        await asyncio.to_thread(repos.cache.put, key, endpoint, obj.model_dump_json())


async def classify_cached(request: Request, ctx: AuthContext, req: ClassifyRequest) -> ClassificationResult:
    repos, settings, quota, classifier = _state(request)
    version = await _dataset_version(repos)
    key = cache_key("classify", classification_payload(req), version)
    hit = await _cache_lookup(repos, settings, ClassificationResult, key)
    if hit:
        await quota.record_cache_hits(ctx, 1)
        return hit.model_copy(update={"cache_hit": True, "cache_key": key, "sku": req.sku})
    _require_llm(request)
    await quota.reserve(ctx, 1)
    try:
        result = await classifier.classify(req)
    except BaseException:
        await quota.refund(ctx, 1)
        raise
    result = result.model_copy(update={"cache_key": key, "cache_hit": False, "dataset_version": version})
    if result.status in (ClassificationStatus.COMPLETED, ClassificationStatus.NEEDS_CLARIFICATION):
        await _cache_store(repos, settings, "classify", key, result)
    return result


# --------------------------------------------------------------------------- endpoints
@router.post("/classify", response_model=ClassificationResult, summary="GRI 1-6 classification with audit trail")
async def classify(request: Request, body: ClassifyRequest, ctx: AuthContext = Depends(authenticate)) -> ClassificationResult:
    return await classify_cached(request, ctx, body)


@router.post("/classify/batch", response_model=BatchClassifyResponse, summary="Bulk classification (max 25 SKUs)")
async def classify_batch(request: Request, body: BatchClassifyRequest,
                         ctx: AuthContext = Depends(authenticate)) -> BatchClassifyResponse:
    repos, settings, quota, classifier = _state(request)
    if len(body.items) > settings.batch_max_items:
        raise HTTPException(422, f"At most {settings.batch_max_items} items per batch")
    version = await _dataset_version(repos)
    keys = [cache_key("classify", classification_payload(it), version) for it in body.items]
    results: Dict[int, ClassificationResult] = {}
    errors: Dict[int, str] = {}
    cache_hits = 0
    groups: Dict[str, List[int]] = {}
    for i, key in enumerate(keys):
        hit = await _cache_lookup(repos, settings, ClassificationResult, key)
        if hit:
            results[i] = hit.model_copy(update={"cache_hit": True, "cache_key": key, "sku": body.items[i].sku})
            cache_hits += 1
        else:
            groups.setdefault(key, []).append(i)
    unique = list(groups.items())
    if unique:
        _require_llm(request)
        await quota.reserve(ctx, len(unique))
        sem = asyncio.Semaphore(5)

        async def work(key: str, idxs: List[int]):
            async with sem:
                try:
                    res = await classifier.classify(body.items[idxs[0]])
                    return key, idxs, res.model_copy(update={"cache_key": key, "dataset_version": version}), None
                except Exception as exc:  # noqa: BLE001 - per-item isolation
                    return key, idxs, None, f"{type(exc).__name__}: {exc}"

        outcomes = await asyncio.gather(*(work(k, ix) for k, ix in unique))
        failed_units = 0
        for key, idxs, res, err in outcomes:
            if res is None:
                failed_units += 1
                for i in idxs:
                    errors[i] = err or "unknown error"
                continue
            if res.status in (ClassificationStatus.COMPLETED, ClassificationStatus.NEEDS_CLARIFICATION):
                await _cache_store(repos, settings, "classify", key, res)
            for n, i in enumerate(idxs):
                results[i] = res.model_copy(update={"sku": body.items[i].sku, "cache_hit": n > 0})
                if n > 0:
                    cache_hits += 1
        await quota.refund(ctx, failed_units)
        units = len(unique) - failed_units
    else:
        units = 0
    await quota.record_cache_hits(ctx, cache_hits)
    items = [BatchItemResult(index=i, sku=body.items[i].sku, result=results.get(i), error=errors.get(i))
             for i in range(len(body.items))]
    return BatchClassifyResponse(
        results=items, total=len(items), completed=sum(1 for r in results.values() if r.status == ClassificationStatus.COMPLETED),
        needs_clarification=sum(1 for r in results.values() if r.status == ClassificationStatus.NEEDS_CLARIFICATION),
        failed=len(errors) + sum(1 for r in results.values() if r.status == ClassificationStatus.VALIDATION_FAILED),
        cache_hits=cache_hits, units_consumed=units)


@router.post("/tariff-engineer", response_model=TariffEngineerResponse,
             summary="Classify -> compare stacked duties across origins -> FTA & origin-document validity")
async def tariff_engineer(request: Request, body: TariffEngineerRequest,
                          ctx: AuthContext = Depends(authenticate)) -> TariffEngineerResponse:
    repos, settings, quota, _ = _state(request)
    stacker: TariffStacker = request.app.state.stacker
    fta: FTAEngine = request.app.state.fta

    classification: Optional[ClassificationResult] = None
    if body.hts_code_override:
        hts = normalize_code(body.hts_code_override)
        if await asyncio.to_thread(repos.hts.exists_leaf, hts) is None:
            raise HTTPException(422, f"hts_code_override {body.hts_code_override} is not a leaf tariff line in the dataset")
    else:
        classification = await classify_cached(request, ctx, ClassifyRequest(
            sku=body.sku, product=body.product, strict_clarification=body.strict_clarification,
            clarification_answers=body.clarification_answers))
        if classification.status != ClassificationStatus.COMPLETED or not classification.final_hts_code:
            return TariffEngineerResponse(status=classification.status, classification=classification,
                                          recommendations=["Resolve the classification (see clarification_questions / audit_summary) before duty comparison."])
        hts = classification.final_hts_code

    origins = list(dict.fromkeys(o.upper() for o in body.candidate_origins))
    preferences: Dict[str, PreferenceClaim] = {}
    potential: Dict[str, PreferenceClaim] = {}
    ftas: Dict[str, FTAResult] = {}
    for o in origins:
        res, claim = await asyncio.to_thread(
            fta.check, hts_code=hts, origin=o, destination=body.destination_country,
            document=body.origin_documents.get(o), entry_date=body.entry_date, evaluate_documents=True)
        ftas[o] = res
        if claim:
            preferences[o] = claim
        elif res.selected_program:
            _, claims, _, _ = await asyncio.to_thread(fta.eligible_programs, hts, o, body.destination_country, body.entry_date)
            if res.selected_program in claims:
                potential[o] = claims[res.selected_program]
    comparison = await asyncio.to_thread(
        stacker.compare, hts_code=hts, origins=origins, destination=body.destination_country,
        customs_value=body.customs_value_usd, quantity=body.quantity, weight_kg=body.weight_kg,
        entry_date=body.entry_date, preferences=preferences, potential=potential)
    return TariffEngineerResponse(
        status=ClassificationStatus.COMPLETED, hts_code=hts, classification=classification, duty_comparison=comparison,
        fta_by_origin=ftas, recommendations=_recommendations(comparison, ftas, classification))


def _recommendations(comparison, ftas: Dict[str, FTAResult], classification: Optional[ClassificationResult]) -> List[str]:
    recs: List[str] = []
    res = comparison.results
    if len(res) > 1:
        c, w = res[0], res[-1]
        recs.append(f"Lowest landed cost: {c.origin_country} at ${c.landed_cost_usd:,.2f} "
                    f"({c.effective_duty_rate_pct:g}% effective duty); highest: {w.origin_country} at ${w.landed_cost_usd:,.2f}. "
                    f"Sourcing difference: ${comparison.max_savings_usd:,.2f} on this shipment.")
    for r in res:
        extra = [x for x in r.components if x.component_type in ("SECTION_301", "SECTION_232", "RECIPROCAL", "IEEPA_OTHER")]
        if extra:
            total = sum(x.amount_usd for x in extra)
            recs.append(f"{r.origin_country}: ${total:,.2f} of additional Chapter 99 duties "
                        f"({', '.join(sorted({x.component_type for x in extra}))}) stack on top of base duty.")
        if r.superseded_measures:
            recs.append(f"{r.origin_country}: " + "; ".join(r.superseded_measures))
        if r.de_minimis.eligible:
            recs.append(f"{r.origin_country}: de minimis relief applies; duties are not collected on this shipment value.")
        f = ftas.get(r.origin_country)
        if f and f.eligible and not r.preference:
            errs = [x.message for x in f.findings if x.severity in ("ERROR", "WARNING")]
            sav = f" Potential duty saving ${r.potential_preference_savings_usd:,.2f}." if r.potential_preference_savings_usd else ""
            recs.append(f"{r.origin_country}: eligible for {f.selected_program} but the preference was NOT applied "
                        f"(documentation {f.documentation_status}).{sav} " + " ".join(errs[:2]))
        elif r.preference:
            recs.append(f"{r.origin_country}: {r.preference.program} preference applied ({r.preference.rate_description}); keep origin records for 5 years.")
    if classification and classification.confidence_score < 0.7:
        recs.append(f"Classification confidence is {classification.confidence_score:.2f}; consider a CBP binding ruling before committing to this sourcing decision.")
    return recs


@router.post("/export-screen", response_model=ExportScreenResult, summary="EAR / ECCN screening and PGA flags")
async def export_screen(request: Request, body: ExportScreenRequest,
                        ctx: AuthContext = Depends(authenticate)) -> ExportScreenResult:
    repos, settings, quota, _ = _state(request)
    screener: ExportScreener = request.app.state.screener
    version = await _dataset_version(repos)
    key = cache_key("export-screen", body.model_dump(mode="json"), version)
    hit = await _cache_lookup(repos, settings, ExportScreenResult, key)
    if hit:
        await quota.record_cache_hits(ctx, 1)
        return hit.model_copy(update={"cache_hit": True, "cache_key": key})
    _require_llm(request)
    await quota.reserve(ctx, 1)
    try:
        result = await screener.screen(body)
    except BaseException:
        await quota.refund(ctx, 1)
        raise
    result = result.model_copy(update={"cache_key": key, "cache_hit": False})
    await _cache_store(repos, settings, "export-screen", key, result)
    return result


@router.get("/usage", response_model=UsageResponse, summary="Monthly quota, consumption and cache savings")
async def usage(request: Request, ctx: AuthContext = Depends(authenticate)) -> UsageResponse:
    quota: QuotaService = request.app.state.quota
    return await quota.usage(ctx)
