"""Application settings (Pydantic BaseSettings). All values can be overridden via env / .env."""
from __future__ import annotations

from datetime import date
from functools import lru_cache
from typing import Dict, List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "AI-Powered Global Trade Compliance & Tariff Engineering API"
    app_version: str = "1.0.0"

    database_path: str = "./trade_compliance.db"
    data_dir: str = "./data"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # LLM
    gemini_api_key: str = ""
    flash_model: str = "gemini-3.5-flash-lite"
    pro_model: str = "gemini-helium"
    llm_max_retries: int = 3
    llm_timeout_seconds: int = 120
    gri6_escalation_confidence: float = 0.65

    # Metering / cache
    free_monthly_quota: int = 25
    pro_monthly_quota: int = 2000
    enterprise_monthly_quota: int = 50000
    batch_max_items: int = 25
    cache_enabled: bool = True
    est_tokens_per_llm_request: int = 18000
    free_tools_rate_limit_per_minute: int = 60

    # Trade policy switches
    de_minimis_threshold_usd: float = 800.0
    de_minimis_global_suspension: bool = True
    de_minimis_suspended_origins: str = "CN,HK"
    fta_sunsets: str = "GSP=2020-12-31"
    mpf_rate: float = 0.003464
    mpf_min_usd: float = 33.58
    mpf_max_usd: float = 651.50

    # ---- derived helpers -------------------------------------------------
    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()] or ["*"]

    @property
    def suspended_origin_set(self) -> set:
        return {c.strip().upper() for c in self.de_minimis_suspended_origins.split(",") if c.strip()}

    @property
    def fta_sunset_map(self) -> Dict[str, date]:
        out: Dict[str, date] = {}
        for part in self.fta_sunsets.split(","):
            if "=" not in part:
                continue
            name, raw = part.split("=", 1)
            try:
                out[name.strip().upper()] = date.fromisoformat(raw.strip())
            except ValueError:
                continue
        return out

    def quota_for_tier(self, tier: str) -> int:
        return {
            "free": self.free_monthly_quota,
            "pro": self.pro_monthly_quota,
            "enterprise": self.enterprise_monthly_quota,
        }[tier]


@lru_cache
def get_settings() -> Settings:
    return Settings()
