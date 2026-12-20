"""Offline end-to-end tests (no Gemini key needed): a scripted fake LLM drives the real LangGraph engine.

Run:  python -m pytest -q
"""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import create_api_key
from app.config import Settings
from app.database import Database, Repos
from app.ingestion.ingest import ingest
from app.main import create_app
from app.models.schemas import (
    LLMDrillDown, LLMECCNScreen, LLMExtraction, LLMGRI1Output, LLMGRI3Output, LLMHeadingAssessment,
    LLMMaterial, LLMMissingFact, ParamCheck, Tier,
)

Q = "What is the percentage by weight of cotton vs. polyester?"


class FakeLLM:
    configured = True

    async def generate(self, *, model, system, prompt, schema):
        if schema is LLMExtraction:
            answered = "100% cotton" in prompt
            gaps = [] if answered else [LLMMissingFact(question=Q, why_it_matters="Fibre predominance", impact="HIGH")]
            return LLMExtraction(item_name="knit t-shirt", function="apparel", materials=[LLMMaterial(material="cotton", percent_weight=None, percent_value=None)],
                                 assembly_state=None, technical_specs=[], is_retail_set=False,
                                 search_keywords=["t-shirt", "knitted", "cotton"], missing_critical_facts=gaps, extraction_confidence=0.9)
        if schema is LLMGRI1Output:
            heads = re.findall(r"^- (\d{4}):", prompt, re.M)
            return LLMGRI1Output(assessments=[LLMHeadingAssessment(heading=h, applies=(h == "6109"), reasoning="terms", cited_note_refs=["Chapter 61 Note 1", "Made Up Note 9"]) for h in heads],
                                 gri2a_applied=False, gri2a_reasoning=None, summary="6109 describes the goods", confidence=0.9)
        if schema is LLMDrillDown:
            return LLMDrillDown(option_number=1, reasoning="first", cited_ruling_numbers=["SAMPLE-N000001"], confidence=0.9)
        if schema is LLMGRI3Output:
            return LLMGRI3Output(rule="GRI_3C", selected_heading=None, reasoning="tie", essential_character_basis=None, factor_analysis=[], cited_ruling_numbers=[], confidence=0.8)
        if schema is LLMECCNScreen:
            return LLMECCNScreen(matched_eccn="5A992", parameter_checks=[ParamCheck(parameter="crypto", product_value="secondary", control_threshold="primary", meets_control=False)], reasoning="mass market", confidence=0.8)
        raise AssertionError(schema)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    d = tmp_path_factory.mktemp("tc")
    db = str(d / "t.db")
    ingest(d / "empty", db, seed_sample=True)
    app = create_app(Settings(database_path=db, _env_file=None), llm=FakeLLM())
    key = create_api_key(Repos.create(Database(db)), "test", Tier.PRO)
    return TestClient(app), {"X-API-Key": key}


def test_free_tools(ctx):
    c, _ = ctx
    assert c.get("/health").json()["records"]["hts_nodes"] > 50
    items = c.get("/v1/free/hts/search", params={"q": "lithium battery"}).json()["items"]
    assert items and items[0]["htsno"].startswith("8507")
    d = c.get("/v1/free/hts/6109.10.00.04").json()
    assert d["node"]["general_rate"] == "16.5%" and d["node"]["rate_source_code"] == "61091000"
    r = c.post("/v1/free/duty-stacker", json={"hts_code": "7326.90.86.88", "candidate_origins": ["CN", "VN", "GB"], "customs_value_usd": 10000, "weight_kg": 100}).json()
    cn = next(x for x in r["results"] if x["origin_country"] == "CN")
    assert any(k["component_type"] == "SECTION_232" for k in cn["components"])
    assert not any(k["component_type"] == "RECIPROCAL" for k in cn["components"])  # displaced by 232
    assert c.get("/v1/free/fta-check", params={"hts_code": "6109.10.00.04", "origin": "KE"}).json()["selected_program"] == "AGOA"


def test_auth_required(ctx):
    c, _ = ctx
    assert c.post("/v1/classify", json={"product": {"description": "cotton tee"}}).status_code == 401


def test_clarification_classify_cache_usage(ctx):
    c, h = ctx
    body = {"product": {"description": "Men's knitted crew-neck t-shirt"}}
    j = c.post("/v1/classify", json=body, headers=h).json()
    assert j["status"] == "NEEDS_CLARIFICATION" and Q in j["answer_template"]
    body["clarification_answers"] = {Q: "100% cotton"}
    j = c.post("/v1/classify", json=body, headers=h).json()
    assert j["status"] == "COMPLETED" and j["final_hts_code"].startswith("610910")
    assert [n["note_ref"] for n in j["cited_legal_notes"]] == ["Chapter 61 Note 1"]  # fabricated note discarded
    assert c.post("/v1/classify", json=body, headers=h).json()["cache_hit"] is True
    u = c.get("/v1/usage", headers=h).json()
    assert u["requests_consumed"] == 2 and u["cache_hits"] == 1


def test_batch_classify_returns_item_indices_and_enforces_request_limit(ctx):
    c, h = ctx
    response = c.post("/v1/classify/batch", headers=h, json={
        "items": [
            {"product": {"description": "plain cotton towel"}},
            {"product": {"description": "ceramic coffee mug"}},
        ],
    })
    assert response.status_code == 200
    result = response.json()
    assert result["total"] == 2
    assert [item["index"] for item in result["results"]] == [0, 1]
    assert all(item["result"] is not None for item in result["results"])

    oversized = c.post("/v1/classify/batch", headers=h, json={
        "items": [{"product": {"description": "plain cotton towel"}}] * 26,
    })
    assert oversized.status_code == 422


def test_engineer_and_export(ctx):
    c, h = ctx
    te = {"product": {"description": "knit tee"}, "hts_code_override": "6109.10.00.04", "candidate_origins": ["CN", "KE"], "customs_value_usd": 5000, "quantity": 100,
          "origin_documents": {"KE": {"certificate_of_origin": "X1", "program": "AGOA", "issue_date": "2026-01-01", "expiry_date": "2027-12-31", "regional_value_content_pct": 50}}}
    j = c.post("/v1/tariff-engineer", json=te, headers=h).json()
    ke = next(x for x in j["duty_comparison"]["results"] if x["origin_country"] == "KE")
    assert ke["preference"]["program"] == "AGOA" and j["fta_by_origin"]["KE"]["documentation_status"] == "COMPLIANT"
    e = c.post("/v1/export-screen", json={"product": {"description": "Bluetooth speaker with AES encryption for pairing"}, "destination_country": "DE", "hts_code": "8518.30.20"}, headers=h).json()
    # ECCNs the model proposes that were not retrieved from the CCL must be rejected (guardrail)
    assert c.post("/v1/export-screen", json={"product": {"description": "plain cotton towel"}, "destination_country": "DE"}, headers=h).json()["eccn"] == "EAR99"
    assert e["eccn"] == "5A992" and e["license_required"] is False and any(p["agency"] == "FCC" for p in e["pga_flags"])
