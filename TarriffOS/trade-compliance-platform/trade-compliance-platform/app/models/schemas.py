"""Pydantic v2 contracts: API requests/responses, GRI audit trails, stacked duties, FTA, ECCN.

LLM structured-output models (prefix ``LLM``) deliberately avoid defaults, dicts and numeric
constraints because Gemini's ``response_schema`` supports a restricted JSON-Schema subset.
Values are clamped / validated in Python after the call.
"""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

CountryCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2}$", to_upper=True)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- enums
class Tier(str, Enum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class ClassificationStatus(str, Enum):
    COMPLETED = "COMPLETED"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    VALIDATION_FAILED = "VALIDATION_FAILED"


# --------------------------------------------------------------------------- rates
class SpecificComponent(BaseModel):
    amount_usd: float
    per: str  # kg | unit | dozen | pair | liter | m | m2 | ton | gross


class ParsedRate(BaseModel):
    raw: str = ""
    kind: Literal["free", "ad_valorem", "specific", "compound", "unknown"] = "unknown"
    ad_valorem_pct: float = 0.0
    specific: List[SpecificComponent] = Field(default_factory=list)
    requires_review: bool = False


class SpecialRateEntry(BaseModel):
    rate: ParsedRate
    programs: List[str]


# --------------------------------------------------------------------------- product input
class MaterialShare(StrictModel):
    material: str
    percent_weight: Optional[float] = Field(default=None, ge=0, le=100)
    percent_value: Optional[float] = Field(default=None, ge=0, le=100)


class ProductInput(StrictModel):
    description: str = Field(min_length=3, max_length=4000)
    name: Optional[str] = None
    function: Optional[str] = None
    materials: List[MaterialShare] = Field(default_factory=list)
    assembly_state: Optional[str] = None
    technical_specs: Dict[str, str] = Field(default_factory=dict)
    unit_value_usd: Optional[float] = Field(default=None, ge=0)


class ClassifyRequest(StrictModel):
    sku: Optional[str] = None
    product: ProductInput
    strict_clarification: bool = True
    clarification_answers: Dict[str, str] = Field(
        default_factory=dict,
        description="Answers to a previous NEEDS_CLARIFICATION response. Use the question text "
        "(see `answer_template`) as the key.",
    )


class BatchClassifyRequest(StrictModel):
    items: List[ClassifyRequest] = Field(min_length=1, max_length=25)


# --------------------------------------------------------------------------- GRI audit trail
class ClarificationQuestion(BaseModel):
    id: str
    question: str
    why_it_matters: str


class ExtractedFacts(BaseModel):
    item_name: str
    function: Optional[str] = None
    materials: List[MaterialShare] = Field(default_factory=list)
    assembly_state: Optional[str] = None
    technical_specs: Dict[str, str] = Field(default_factory=dict)
    is_retail_set: Optional[bool] = None
    search_keywords: List[str] = Field(default_factory=list)
    unresolved_gaps: List[str] = Field(default_factory=list)


class GRIStep(BaseModel):
    gri_rule: str
    outcome: str
    reasoning: str
    cited_notes: List[str] = Field(default_factory=list)
    model_used: Optional[str] = None
    guardrail: Optional[str] = None


class CitedLegalNote(BaseModel):
    note_ref: str
    scope: str
    ref: str
    note_number: str
    text_excerpt: str
    is_exclusion: bool


class CitedRuling(BaseModel):
    ruling_number: str
    hts_code: Optional[str] = None
    title: Optional[str] = None
    relevance: str


class ExcludedHeading(BaseModel):
    heading: str
    description: Optional[str] = None
    reason: str
    cited_notes: List[str] = Field(default_factory=list)


class ClassificationResult(BaseModel):
    status: ClassificationStatus
    sku: Optional[str] = None
    final_hts_code: Optional[str] = None
    final_hts_code_formatted: Optional[str] = None
    hts_description: Optional[str] = None
    locked_heading: Optional[str] = None
    valid_headings: List[str] = Field(default_factory=list)
    applied_gri_path: List[GRIStep] = Field(default_factory=list)
    cited_legal_notes: List[CitedLegalNote] = Field(default_factory=list)
    cited_rulings: List[CitedRuling] = Field(default_factory=list)
    excluded_headings: List[ExcludedHeading] = Field(default_factory=list)
    confidence_score: float = 0.0
    audit_summary: str = ""
    extracted_facts: Optional[ExtractedFacts] = None
    clarification_questions: List[ClarificationQuestion] = Field(default_factory=list)
    answer_template: Dict[str, str] = Field(default_factory=dict)
    warnings: List[str] = Field(default_factory=list)
    cache_hit: bool = False
    cache_key: Optional[str] = None
    dataset_version: Optional[str] = None


class BatchItemResult(BaseModel):
    index: int
    sku: Optional[str] = None
    result: Optional[ClassificationResult] = None
    error: Optional[str] = None


class BatchClassifyResponse(BaseModel):
    results: List[BatchItemResult]
    total: int
    completed: int
    needs_clarification: int
    failed: int
    cache_hits: int
    units_consumed: int


# --------------------------------------------------------------------------- duties
class DutyStackRequest(StrictModel):
    hts_code: str = Field(min_length=4, max_length=16)
    origin_country: Optional[CountryCode] = None
    candidate_origins: List[CountryCode] = Field(default_factory=list, max_length=25)
    destination_country: CountryCode = "US"
    customs_value_usd: float = Field(gt=0)
    quantity: Optional[float] = Field(default=None, gt=0)
    weight_kg: Optional[float] = Field(default=None, gt=0)
    entry_date: Optional[date] = None

    @field_validator("hts_code")
    @classmethod
    def _digits(cls, v: str) -> str:
        digits = "".join(ch for ch in v if ch.isdigit())
        if len(digits) not in (4, 6, 8, 10):
            raise ValueError("hts_code must contain 4, 6, 8 or 10 digits")
        return digits


class DutyComponent(BaseModel):
    label: str
    component_type: str  # MFN | COLUMN_2 | PREFERENTIAL | SECTION_301 | SECTION_232 | RECIPROCAL | IEEPA_OTHER | OTHER
    ch99_code: Optional[str] = None
    basis: str
    rate_pct: Optional[float] = None
    amount_usd: float
    notes: Optional[str] = None


class DeMinimisResult(BaseModel):
    eligible: bool
    threshold_usd: float
    reasons: List[str] = Field(default_factory=list)


class PreferenceApplied(BaseModel):
    program: str
    program_name: str
    rate_description: str


class OriginDutyResult(BaseModel):
    origin_country: str
    destination_country: str
    hts_code: str
    customs_value_usd: float
    components: List[DutyComponent]
    total_duty_usd: float = Field(description="Statutory stacked duty before any de minimis relief")
    payable_duty_usd: float = Field(description="Duty actually collected after de minimis relief")
    merchandise_processing_fee_usd: float = 0.0
    effective_duty_rate_pct: float
    landed_cost_usd: float
    de_minimis: DeMinimisResult
    preference: Optional[PreferenceApplied] = None
    potential_preference_savings_usd: Optional[float] = None
    superseded_measures: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class DutyStackResponse(BaseModel):
    hts_code: str
    hts_description: Optional[str] = None
    results: List[OriginDutyResult]
    cheapest_origin: Optional[str] = None
    most_expensive_origin: Optional[str] = None
    max_savings_usd: float = 0.0
    disclaimer: str = (
        "Deterministic calculation from the ingested tariff/Chapter 99 data. Verify against the "
        "current HTSUS and CBP guidance before filing an entry."
    )


# --------------------------------------------------------------------------- FTA / origin
class OriginDocument(StrictModel):
    certificate_of_origin: Optional[str] = Field(
        default=None, description="Certificate / certification reference or type"
    )
    program: Optional[str] = Field(default=None, description="Program claimed, e.g. USMCA, AGOA, KORUS")
    issue_date: Optional[date] = None
    expiry_date: Optional[date] = None
    regional_value_content_pct: Optional[float] = Field(default=None, ge=0, le=100)


class ProgramEligibility(BaseModel):
    program: str
    program_name: str
    symbol_matched: str
    preferential_rate: str
    rvc_threshold_pct: Optional[float] = None
    required_documents: List[str] = Field(default_factory=list)
    authorization_status: str = "ACTIVE"
    notes: List[str] = Field(default_factory=list)


class DocumentFinding(BaseModel):
    code: Literal[
        "OK", "MISSING", "EXPIRED", "NOT_YET_VALID", "INSUFFICIENT_RVC", "RVC_NOT_PROVIDED",
        "PROGRAM_MISMATCH", "VALIDITY_UNKNOWN",
    ]
    severity: Literal["INFO", "WARNING", "ERROR"]
    message: str


class FTAResult(BaseModel):
    hts_code: str
    origin_country: str
    destination_country: str
    mfn_rate: str
    eligible: bool
    programs: List[ProgramEligibility] = Field(default_factory=list)
    selected_program: Optional[str] = None
    documentation_status: Optional[Literal["COMPLIANT", "NON_COMPLIANT", "INCOMPLETE", "NOT_EVALUATED"]] = None
    findings: List[DocumentFinding] = Field(default_factory=list)
    document_checklist: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- tariff engineering
class TariffEngineerRequest(StrictModel):
    product: ProductInput
    sku: Optional[str] = None
    hts_code_override: Optional[str] = Field(
        default=None, description="Skip GRI classification and use this (leaf) HTS code."
    )
    candidate_origins: List[CountryCode] = Field(min_length=1, max_length=25)
    destination_country: CountryCode = "US"
    customs_value_usd: float = Field(gt=0)
    quantity: Optional[float] = Field(default=None, gt=0)
    weight_kg: Optional[float] = Field(default=None, gt=0)
    entry_date: Optional[date] = None
    origin_documents: Dict[CountryCode, OriginDocument] = Field(default_factory=dict)
    strict_clarification: bool = True
    clarification_answers: Dict[str, str] = Field(default_factory=dict)


class TariffEngineerResponse(BaseModel):
    status: ClassificationStatus
    hts_code: Optional[str] = None
    classification: Optional[ClassificationResult] = None
    duty_comparison: Optional[DutyStackResponse] = None
    fta_by_origin: Dict[str, FTAResult] = Field(default_factory=dict)
    recommendations: List[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- export controls
class ExportScreenRequest(StrictModel):
    product: ProductInput
    hts_code: Optional[str] = None
    destination_country: Optional[CountryCode] = None
    end_use: Optional[str] = None


class ParamCheck(BaseModel):
    parameter: str
    product_value: Optional[str]
    control_threshold: Optional[str]
    meets_control: Optional[bool]


class PGAFlag(BaseModel):
    agency: str
    rationale: str
    basis: str


class ReasonForControl(BaseModel):
    reason: str
    description: str
    license_required_for_destination: Optional[bool] = None
    note: Optional[str] = None


class ExportScreenResult(BaseModel):
    eccn: str
    is_ear99: bool
    eccn_description: Optional[str] = None
    category: Optional[str] = None
    product_group: Optional[str] = None
    reasons_for_control: List[ReasonForControl] = Field(default_factory=list)
    license_required: Optional[bool] = None
    license_exceptions: List[str] = Field(default_factory=list)
    parameter_comparison: List[ParamCheck] = Field(default_factory=list)
    candidates_considered: List[str] = Field(default_factory=list)
    pga_flags: List[PGAFlag] = Field(default_factory=list)
    confidence_score: float = 0.0
    reasoning: str = ""
    warnings: List[str] = Field(default_factory=list)
    cache_hit: bool = False
    cache_key: Optional[str] = None


# --------------------------------------------------------------------------- usage / free tools
class UsageResponse(BaseModel):
    tier: Tier
    month: str
    monthly_quota: int
    requests_consumed: int
    requests_remaining: int
    cache_hits: int
    estimated_llm_tokens_saved: int
    resets_on: date


class CslEntityOut(BaseModel):
    csl_id: Optional[str] = None
    source: Optional[str] = None
    entity_number: Optional[str] = None
    entity_type: Optional[str] = None
    name: str
    alt_names: Optional[str] = None
    addresses: Optional[str] = None
    programs: Optional[str] = None
    source_list_url: Optional[str] = None


class CslSearchResponse(BaseModel):
    query: str
    count: int
    items: List[CslEntityOut] = Field(default_factory=list)
    screening_disclaimer: str = (
        "Potential name matches only. Verify identity and restrictions against the official source list."
    )


class HTSNodeOut(BaseModel):
    code: str
    htsno: str
    description: str
    indent_level: int
    parent_code: Optional[str] = None
    is_leaf: bool
    path: Optional[str] = None
    units: Optional[str] = None
    general_rate: Optional[str] = None
    special_rate: Optional[str] = None
    other_rate: Optional[str] = None
    rate_source_code: Optional[str] = None
    general_rate_parsed: Optional[ParsedRate] = None
    score: Optional[float] = None


class HTSSearchResponse(BaseModel):
    query: str
    count: int
    items: List[HTSNodeOut]


class Ch99Flag(BaseModel):
    measure_type: str
    ch99_code: str
    description: str
    hts_prefix: str
    origin_countries: str
    rate: str
    effective_date: Optional[str] = None
    expiry_date: Optional[str] = None


class HTSDetailResponse(BaseModel):
    node: HTSNodeOut
    lineage: List[HTSNodeOut]
    children: List[HTSNodeOut]
    legal_notes: List[CitedLegalNote]
    chapter_99_flags: List[Ch99Flag]


class HSCodeValidationRequest(StrictModel):
    code: str = Field(min_length=1, max_length=32)


class HSCodeValidationResponse(BaseModel):
    code: str
    valid_format: bool
    exists: bool
    is_leaf: bool
    message: str
    node: Optional[HTSNodeOut] = None


class DatasetStatusResponse(BaseModel):
    status: str
    dataset_revision: Optional[str] = None
    sync_timestamp: Optional[str] = None
    loaded_jurisdictions: Dict[str, bool]
    records: Dict[str, int]
    data_gaps: List[str] = Field(default_factory=list)


class TariffChangeFeedResponse(BaseModel):
    jurisdiction: str
    items: List[Dict[str, Any]] = Field(default_factory=list)
    data_gap: bool
    message: str


class WatchlistEntryRequest(StrictModel):
    sku: str = Field(min_length=1, max_length=128)
    product_description: str = Field(min_length=1, max_length=4000)
    hts_code: str = Field(min_length=4, max_length=16)
    origin_country: Optional[CountryCode] = None
    destination_country: CountryCode = "US"
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    status: str = Field(default="Saved", min_length=1, max_length=64)

    @field_validator("hts_code")
    @classmethod
    def _normalize_hts_code(cls, value: str) -> str:
        digits = "".join(ch for ch in value if ch.isdigit())
        if len(digits) not in (4, 6, 8, 10):
            raise ValueError("hts_code must contain 4, 6, 8 or 10 digits")
        return digits


class WatchlistEntry(WatchlistEntryRequest):
    saved_at: str


class WebhookSubscriptionRequest(StrictModel):
    url: str = Field(min_length=8, max_length=2048)
    events: List[str] = Field(default_factory=lambda: ["tariff.rate_changed"], min_length=1, max_length=20)

    @field_validator("url")
    @classmethod
    def _require_https_url(cls, value: str) -> str:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("Webhook URL must be an absolute HTTPS URL")
        return value

    @field_validator("events")
    @classmethod
    def _validate_events(cls, values: List[str]) -> List[str]:
        if any(not value.strip() or len(value) > 128 for value in values):
            raise ValueError("Webhook event names must be non-empty and at most 128 characters")
        return list(dict.fromkeys(value.strip() for value in values))


class WebhookSubscription(BaseModel):
    id: str
    url: str
    events: List[str]
    active: bool
    created_at: str


# --------------------------------------------------------------------------- LLM structured outputs
class LLMMaterial(BaseModel):
    material: str
    percent_weight: Optional[float]
    percent_value: Optional[float]


class LLMKeyValue(BaseModel):
    key: str
    value: str


class LLMMissingFact(BaseModel):
    question: str
    why_it_matters: str
    impact: Literal["HIGH", "MEDIUM", "LOW"]


class LLMExtraction(BaseModel):
    item_name: str
    function: Optional[str]
    materials: List[LLMMaterial]
    assembly_state: Optional[str]
    technical_specs: List[LLMKeyValue]
    is_retail_set: Optional[bool]
    search_keywords: List[str]
    missing_critical_facts: List[LLMMissingFact]
    extraction_confidence: float


class LLMHeadingAssessment(BaseModel):
    heading: str
    applies: bool
    reasoning: str
    cited_note_refs: List[str]


class LLMGRI1Output(BaseModel):
    assessments: List[LLMHeadingAssessment]
    gri2a_applied: bool
    gri2a_reasoning: Optional[str]
    summary: str
    confidence: float


class LLMGRI3Output(BaseModel):
    rule: Literal["GRI_3A", "GRI_3B", "GRI_3C"]
    selected_heading: Optional[str]
    reasoning: str
    essential_character_basis: Optional[str]
    factor_analysis: List[LLMKeyValue]
    cited_ruling_numbers: List[str]
    confidence: float


class LLMDrillDown(BaseModel):
    option_number: int
    reasoning: str
    cited_ruling_numbers: List[str]
    confidence: float


class LLMECCNScreen(BaseModel):
    matched_eccn: str
    parameter_checks: List[ParamCheck]
    reasoning: str
    confidence: float
