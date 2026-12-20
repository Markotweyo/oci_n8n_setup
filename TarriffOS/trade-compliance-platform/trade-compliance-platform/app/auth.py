"""API-key generation/validation, tier + monthly quota enforcement, and SHA-256 response caching."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader

from app.config import Settings
from app.database import QuotaExceeded, Repos
from app.models.schemas import Tier, UsageResponse

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
KEY_PREFIX = "tcp_"


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_api_key() -> Tuple[str, str]:
    """Return (plaintext_key, sha256_hash). The plaintext is shown once and never stored."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    return key, hash_key(key)


def create_api_key(repos: Repos, owner: str, tier: Tier, monthly_quota: Optional[int] = None) -> str:
    key, digest = generate_api_key()
    repos.keys.create(digest, key[:10], owner, tier.value, monthly_quota)
    return key


def current_month(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def next_reset(now: Optional[datetime] = None) -> date:
    """First day of the next calendar month (UTC): when monthly quotas reset."""
    n = now or datetime.now(timezone.utc)
    return date(n.year + 1, 1, 1) if n.month == 12 else date(n.year, n.month + 1, 1)


@dataclass(frozen=True)
class AuthContext:
    key_id: int
    owner: str
    tier: Tier
    monthly_quota: int


async def authenticate(request: Request, api_key: Optional[str] = Depends(api_key_header)) -> AuthContext:
    if not api_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing X-API-Key header",
                            headers={"WWW-Authenticate": "ApiKey"})
    repos: Repos = request.app.state.repos
    settings: Settings = request.app.state.settings
    row = await asyncio.to_thread(repos.keys.by_hash, hash_key(api_key.strip()))
    if not row:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or revoked API key",
                            headers={"WWW-Authenticate": "ApiKey"})
    quota = row["monthly_quota"] if row["monthly_quota"] is not None else settings.quota_for_tier(row["tier"])
    return AuthContext(key_id=row["id"], owner=row["owner"], tier=Tier(row["tier"]), monthly_quota=int(quota))


class QuotaService:
    def __init__(self, repos: Repos, settings: Settings):
        self.repos, self.settings = repos, settings

    async def reserve(self, ctx: AuthContext, units: int = 1) -> None:
        if units <= 0:
            return
        try:
            await asyncio.to_thread(self.repos.usage.reserve, ctx.key_id, current_month(), units, ctx.monthly_quota)
        except QuotaExceeded as exc:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                detail={"error": "quota_exceeded", "tier": ctx.tier.value, "monthly_quota": exc.quota,
                        "requests_consumed": exc.used, "requested": exc.requested,
                        "message": "Monthly quota exhausted. Cached responses remain free; upgrade your tier for more."},
                headers={"Retry-After": "86400"})

    async def refund(self, ctx: AuthContext, units: int) -> None:
        await asyncio.to_thread(self.repos.usage.refund, ctx.key_id, current_month(), units)

    async def record_cache_hits(self, ctx: AuthContext, hits: int = 1) -> None:
        if hits > 0:
            await asyncio.to_thread(self.repos.usage.record_cache_hits, ctx.key_id, current_month(), hits,
                                    hits * self.settings.est_tokens_per_llm_request)

    async def usage(self, ctx: AuthContext) -> UsageResponse:
        row = await asyncio.to_thread(self.repos.usage.get, ctx.key_id, current_month())
        used = int(row["requests_used"])
        return UsageResponse(
            tier=ctx.tier, month=current_month(), monthly_quota=ctx.monthly_quota, requests_consumed=used,
            requests_remaining=max(ctx.monthly_quota - used, 0), cache_hits=int(row["cache_hits"]),
            estimated_llm_tokens_saved=int(row["tokens_saved"]), resets_on=next_reset())


# --------------------------------------------------------------------------- caching
def _canon(obj: Any) -> Any:
    if isinstance(obj, str):
        return re.sub(r"\s+", " ", obj.strip().lower())
    if isinstance(obj, dict):
        return {str(k).strip().lower(): _canon(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]).lower())}
    if isinstance(obj, (list, tuple)):
        return [_canon(v) for v in obj]
    return obj


def cache_key(endpoint: str, payload: Dict[str, Any], dataset_version: Optional[str]) -> str:
    blob = json.dumps({"e": endpoint, "p": _canon(payload), "d": dataset_version or "none", "v": 1},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
