"""Public metadata adapters and API-key scoped workspace resources."""
from __future__ import annotations

import asyncio
import re
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.api.routes_free import get_hts, node_out, search_hts
from app.auth import AuthContext, authenticate
from app.database import Repos, normalize_code
from app.models.schemas import (
    DatasetStatusResponse,
    DutyStackRequest,
    DutyStackResponse,
    HSCodeValidationRequest,
    HSCodeValidationResponse,
    HTSDetailResponse,
    HTSSearchResponse,
    TariffChangeFeedResponse,
    WatchlistEntry,
    WatchlistEntryRequest,
    WebhookSubscription,
    WebhookSubscriptionRequest,
)

router = APIRouter(prefix="/v1", tags=["workspace and dataset adapters"])


@router.get("/status", response_model=DatasetStatusResponse, summary="Dataset revision and jurisdiction coverage")
async def dataset_status(request: Request) -> DatasetStatusResponse:
    repos: Repos = request.app.state.repos
    records = await asyncio.to_thread(repos.meta.counts)
    loaded = {"US": records["hts_nodes"] > 0, "UK": False, "EU": False}
    gaps = []
    if not loaded["US"]:
        gaps.append("No US HTS dataset is loaded.")
    if records["ch99_measures"] == 0:
        gaps.append("No Chapter 99 measures are loaded.")
    if records["legal_notes"] == 0:
        gaps.append("No legal notes are loaded.")
    if records["rulings"] == 0:
        gaps.append("No usable CROSS/EBTI ruling records are loaded.")
    gaps.extend(["No UK tariff snapshot is loaded.", "No EU TARIC snapshot is loaded.",
                 "No historical tariff snapshots are loaded; change detection is unavailable.",
                 "Webhook subscriptions are stored, but no tariff-change event source is loaded."])
    return DatasetStatusResponse(
        status="ok" if loaded["US"] else "no_data",
        dataset_revision=await asyncio.to_thread(repos.meta.get, "dataset_version"),
        sync_timestamp=await asyncio.to_thread(repos.meta.get, "dataset_synced_at"),
        loaded_jurisdictions=loaded, records=records, data_gaps=gaps)


@router.get("/hs-codes/search", response_model=HTSSearchResponse, summary="Search loaded US HTS data")
async def hs_code_search(request: Request, q: str = Query(..., min_length=2, max_length=200),
                         limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                         chapter: Optional[str] = Query(None, pattern=r"^\d{1,2}$"),
                         leaf_only: bool = False) -> HTSSearchResponse:
    return await search_hts(request, q, limit, offset, chapter, leaf_only)


@router.get("/hs-codes/{code}", response_model=HTSDetailResponse, summary="Read a loaded US HTS node")
async def hs_code_detail(request: Request, code: str,
                         origin: Optional[str] = Query(None, min_length=2, max_length=2)) -> HTSDetailResponse:
    return await get_hts(request, code, origin)


@router.post("/validate", response_model=HSCodeValidationResponse, summary="Validate an HTS code against loaded data")
async def validate_hts(request: Request, body: HSCodeValidationRequest) -> HSCodeValidationResponse:
    digits = normalize_code(body.code)
    valid_format = bool(re.fullmatch(r"[\d.\s]+", body.code.strip())) and len(digits) in (4, 6, 8, 10)
    node = await asyncio.to_thread(request.app.state.repos.hts.resolve_rates, digits) if valid_format else None
    if not valid_format:
        message = "Code must contain 4, 6, 8 or 10 digits, with optional dots or spaces."
    elif node is None:
        message = "Code format is valid, but the code is not present in the loaded US HTS dataset."
    elif node["is_leaf"]:
        message = "Code exists in the loaded US HTS dataset and is a tariff leaf."
    else:
        message = "Code exists in the loaded US HTS dataset but is not a tariff leaf."
    return HSCodeValidationResponse(
        code=digits, valid_format=valid_format, exists=node is not None,
        is_leaf=bool(node and node["is_leaf"]), message=message,
        node=node_out(node) if node is not None else None)


@router.post("/duty/estimate", response_model=DutyStackResponse, summary="Estimate US stacked duties from loaded HTS data")
async def duty_estimate(request: Request, body: DutyStackRequest) -> DutyStackResponse:
    from app.api.routes_free import duty_stacker

    return await duty_stacker(request, body)


@router.get("/tariff/changes", response_model=TariffChangeFeedResponse,
            summary="Tariff change feed (empty until historical snapshots are ingested)")
async def tariff_changes(jurisdiction: str = Query("US", min_length=2, max_length=2)) -> TariffChangeFeedResponse:
    code = jurisdiction.upper()
    if code not in {"US", "UK", "EU"}:
        raise HTTPException(422, {"error": "unsupported_jurisdiction", "message": "Supported jurisdictions: US, UK, EU."})
    message = (
        f"No historical {code} tariff snapshots are loaded; no change events can be reported."
        if code == "US" else f"No {code} tariff snapshot or historical change data is loaded."
    )
    return TariffChangeFeedResponse(jurisdiction=code, items=[], data_gap=True, message=message)


@router.get("/watchlist", response_model=List[WatchlistEntry], summary="List saved watchlist items")
async def get_watchlist(request: Request, ctx: AuthContext = Depends(authenticate)) -> List[WatchlistEntry]:
    rows = await asyncio.to_thread(request.app.state.repos.watchlist.list_for_key, ctx.key_id)
    return [WatchlistEntry(**row) for row in rows]


@router.post("/watchlist", response_model=WatchlistEntry, summary="Save a classified product to the watchlist")
async def save_watchlist(request: Request, body: WatchlistEntryRequest,
                         ctx: AuthContext = Depends(authenticate)) -> WatchlistEntry:
    entry = await asyncio.to_thread(request.app.state.repos.watchlist.save, ctx.key_id,
                                    body.model_dump(mode="json"))
    return WatchlistEntry(**entry)


@router.delete("/watchlist/{sku}", status_code=204, summary="Remove a watchlist item")
async def delete_watchlist_item(request: Request, sku: str, ctx: AuthContext = Depends(authenticate)) -> Response:
    deleted = await asyncio.to_thread(request.app.state.repos.watchlist.delete, ctx.key_id, sku)
    if not deleted:
        raise HTTPException(404, {"error": "not_found", "message": f"Watchlist SKU {sku} not found."})
    return Response(status_code=204)


@router.get("/webhooks", response_model=List[WebhookSubscription], summary="List saved webhook subscriptions")
async def get_webhooks(request: Request, ctx: AuthContext = Depends(authenticate)) -> List[WebhookSubscription]:
    rows = await asyncio.to_thread(request.app.state.repos.webhooks.list_for_key, ctx.key_id)
    return [WebhookSubscription(**row) for row in rows]


@router.post("/webhooks/subscribe", response_model=WebhookSubscription,
            summary="Store a webhook subscription for this API key")
async def subscribe_webhook(request: Request, body: WebhookSubscriptionRequest,
                            ctx: AuthContext = Depends(authenticate)) -> WebhookSubscription:
    subscription = await asyncio.to_thread(
        request.app.state.repos.webhooks.create, ctx.key_id, uuid.uuid4().hex, body.url, body.events)
    return WebhookSubscription(**subscription)
