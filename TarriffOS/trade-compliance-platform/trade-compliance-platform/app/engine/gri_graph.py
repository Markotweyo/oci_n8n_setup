"""LangGraph GRI 1-6 classification state machine with CROSS-ruling RAG and clarification interrupts.

Graph::

    extract_and_check_gaps --(clarify)--> request_clarification --> END
            |(continue)
    retrieve_candidates_and_rulings -> evaluate_gri1_gri2 --(1 heading)--> evaluate_gri6 -> finalize -> END
                                              |(>1)                              ^
                                              +--------> evaluate_gri3 -----------+
                                              |(0)  --> finalize (VALIDATION_FAILED)

The "interrupt" is stateless: the graph ends with ``NEEDS_CLARIFICATION`` and the client re-submits the
same request with ``clarification_answers`` (this also makes responses cacheable and horizontally scalable).
Every LLM answer is validated in Python against retrieved data before it is allowed to influence the result.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Dict, List, Optional, Protocol, Type, TypedDict, TypeVar

from google import genai
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.database import Repos, format_hts, section_for_chapter
from app.models.schemas import (
    ClarificationQuestion, ClassificationResult, ClassificationStatus, CitedLegalNote, CitedRuling,
    ClassifyRequest, ExcludedHeading, ExtractedFacts, GRIStep, LLMDrillDown, LLMExtraction, LLMGRI1Output,
    LLMGRI3Output, MaterialShare,
)

log = logging.getLogger("gri_graph")
T = TypeVar("T", bound=BaseModel)


# =========================================================================== LLM client
class LLMUnavailableError(RuntimeError):
    """GEMINI_API_KEY is not configured."""


class LLMCallError(RuntimeError):
    """The model call failed after all retries."""


class LLM(Protocol):
    async def generate(self, *, model: str, system: str, prompt: str, schema: Type[T]) -> T: ...


class GeminiClient:
    """Thin async wrapper over google-genai using strict Pydantic structured outputs."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Optional[genai.Client] = None

    @property
    def configured(self) -> bool:
        return bool(self.settings.gemini_api_key)

    def _get(self) -> genai.Client:
        if not self.settings.gemini_api_key:
            raise LLMUnavailableError("GEMINI_API_KEY is not configured")
        if self._client is None:
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    async def generate(self, *, model: str, system: str, prompt: str, schema: Type[T]) -> T:
        client = self._get()
        last: Optional[Exception] = None
        for attempt in range(max(1, self.settings.llm_max_retries)):
            try:
                resp = await asyncio.wait_for(
                    client.aio.interactions.create(
                        model=model,
                        input=prompt,
                        system_instruction=system,
                        response_format={
                            "type": "text",
                            "mime_type": "application/json",
                            "schema": schema.model_json_schema(),
                        },
                        generation_config={"temperature": 0.0},
                        store=False,
                    ),
                    timeout=self.settings.llm_timeout_seconds)
                output_text = resp.output_text
                if not isinstance(output_text, str) or not output_text.strip():
                    raise ValueError("Gemini returned no text output")
                return schema.model_validate_json(output_text)
            except LLMUnavailableError:
                raise
            except (ValidationError, json.JSONDecodeError, TypeError, ValueError) as exc:
                last = exc
                log.warning("LLM output invalid (attempt %s, %s): %s", attempt + 1, model, exc)
            except Exception as exc:  # network, quota, timeout
                last = exc
                log.warning("LLM call failed (attempt %s, %s): %r", attempt + 1, model, exc)
            await asyncio.sleep(min(2 ** attempt, 8))
        raise LLMCallError(f"{model} failed after {self.settings.llm_max_retries} attempts: {last!r}")


def clamp(x: Any, lo: float = 0.0, hi: float = 1.0) -> float:
    try:
        return max(lo, min(hi, float(x)))
    except (TypeError, ValueError):
        return lo


# =========================================================================== prompts
SYSTEM_BASE = (
    "You are a licensed U.S. Customs broker and classification specialist applying the General Rules of "
    "Interpretation (GRI) of the Harmonized Tariff Schedule strictly and in order (GRI 1 -> 2 -> 3 -> 6). "
    "Legal text supplied in the prompt (headings, notes, rulings) is the ONLY authority you may cite. Cite legal "
    "notes and rulings only by the exact identifiers given; never invent notes, headings, rulings or codes. "
    "Be conservative: when facts are insufficient, say so in your reasoning and lower your confidence."
)

SYSTEM_EXTRACT = (
    "You extract structured trade facts from a product description and identify the facts that would CHANGE the "
    "classification outcome but are missing. Do not guess missing values. Mark a gap HIGH only if its answer would "
    "plausibly move the product to a different heading or subheading (e.g. fibre content % by weight of textiles, "
    "knitted vs woven, alloy/steel content, voltage / power rating, whether goods are a retail set, principal function, "
    "assembled vs unassembled). Questions must be short, specific and answerable by a merchant. "
    "In `search_keywords` give 6-14 tariff-style noun phrases (product type, material, function, synonyms) useful for "
    "full-text search of HTS descriptions."
)


def _fmt_product(product: Dict[str, Any], answers: Dict[str, str]) -> str:
    lines = [f"Description: {product.get('description')}"]
    for k in ("name", "function", "assembly_state", "unit_value_usd"):
        if product.get(k) is not None:
            lines.append(f"{k}: {product[k]}")
    if product.get("materials"):
        lines.append("Materials: " + json.dumps(product["materials"]))
    if product.get("technical_specs"):
        lines.append("Technical specs: " + json.dumps(product["technical_specs"]))
    if answers:
        lines.append("Merchant clarification answers (authoritative):")
        lines += [f"  Q: {q}\n  A: {a}" for q, a in answers.items()]
    return "\n".join(lines)


def _fmt_notes(notes: List[Dict[str, Any]]) -> str:
    if not notes:
        return "(no legal notes available in the dataset for these headings)"
    return "\n".join(f"[{n['note_ref']}]{' (EXCLUSION)' if n['is_exclusion'] else ''} {n['text']}" for n in notes)


def _fmt_rulings(rulings: List[Dict[str, Any]]) -> str:
    if not rulings:
        return "(no analogous rulings retrieved)"
    return "\n".join(f"[{r['ruling_number']}] HTS {r['hts_code'] or 'n/a'} | {r['title']} | {r['summary']}" for r in rulings)


# =========================================================================== state
class GRIState(TypedDict, total=False):
    request: Dict[str, Any]
    needs_clarification: bool
    questions: List[Dict[str, str]]
    facts: Dict[str, Any]
    unresolved_gaps: List[str]
    query_text: str
    candidates: List[Dict[str, Any]]
    notes: List[Dict[str, Any]]
    rulings: List[Dict[str, Any]]
    valid_headings: List[str]
    excluded: List[Dict[str, Any]]
    locked_heading: Optional[str]
    trail: List[Dict[str, Any]]
    confidences: List[float]
    penalties: List[str]
    cited_notes: List[str]
    cited_rulings: List[str]
    final_code: Optional[str]
    failure: Optional[str]
    result: Dict[str, Any]


class GRIEngine:
    def __init__(self, repos: Repos, llm: LLM, settings: Settings):
        self.repos, self.llm, self.settings = repos, llm, settings
        self.graph = self._build()

    # ------------------------------------------------------------------ graph wiring
    def _build(self):
        g = StateGraph(GRIState)
        g.add_node("extract_and_check_gaps", self.extract_and_check_gaps)
        g.add_node("request_clarification", self.request_clarification)
        g.add_node("retrieve_candidates_and_rulings", self.retrieve_candidates_and_rulings)
        g.add_node("evaluate_gri1_gri2", self.evaluate_gri1_gri2)
        g.add_node("evaluate_gri3", self.evaluate_gri3)
        g.add_node("evaluate_gri6", self.evaluate_gri6)
        g.add_node("finalize", self.finalize)
        g.add_edge(START, "extract_and_check_gaps")
        g.add_conditional_edges("extract_and_check_gaps", self.check_clarification_needed,
                                {"clarify": "request_clarification", "continue": "retrieve_candidates_and_rulings"})
        g.add_edge("request_clarification", END)
        g.add_conditional_edges("retrieve_candidates_and_rulings", lambda s: "fail" if s.get("failure") else "ok",
                                {"fail": "finalize", "ok": "evaluate_gri1_gri2"})
        g.add_conditional_edges("evaluate_gri1_gri2", self.route_after_gri1,
                                {"gri6": "evaluate_gri6", "gri3": "evaluate_gri3", "fail": "finalize"})
        g.add_edge("evaluate_gri3", "evaluate_gri6")
        g.add_edge("evaluate_gri6", "finalize")
        g.add_edge("finalize", END)
        return g.compile()

    async def run(self, req: ClassifyRequest) -> ClassificationResult:
        state: GRIState = {
            "request": req.model_dump(mode="json"), "trail": [], "confidences": [], "penalties": [],
            "cited_notes": [], "cited_rulings": [], "excluded": [], "valid_headings": [],
        }
        out = await self.graph.ainvoke(state)
        return ClassificationResult.model_validate(out["result"])

    # ------------------------------------------------------------------ node 1
    async def extract_and_check_gaps(self, state: GRIState) -> Dict[str, Any]:
        req = state["request"]
        answers = req.get("clarification_answers") or {}
        prompt = (
            "PRODUCT INFORMATION\n" + _fmt_product(req["product"], answers) +
            "\n\nExtract the facts and list missing critical facts (max 5, most impactful first). If merchant "
            "answers are provided, treat them as facts and do not report those gaps again."
        )
        out = await self.llm.generate(model=self.settings.flash_model, system=SYSTEM_EXTRACT, prompt=prompt,
                                      schema=LLMExtraction)
        high = [m for m in out.missing_critical_facts if m.impact == "HIGH"]
        needs = bool(req.get("strict_clarification", True)) and not answers and bool(high)
        questions = [
            {"id": f"q{i}", "question": m.question.strip(), "why_it_matters": m.why_it_matters.strip()}
            for i, m in enumerate(high[:3], start=1)
        ]
        facts = ExtractedFacts(
            item_name=out.item_name, function=out.function,
            materials=[MaterialShare(material=m.material,
                                     percent_weight=_pct(m.percent_weight), percent_value=_pct(m.percent_value))
                       for m in out.materials],
            assembly_state=out.assembly_state, technical_specs={kv.key: kv.value for kv in out.technical_specs},
            is_retail_set=out.is_retail_set, search_keywords=[k for k in out.search_keywords if k.strip()],
            unresolved_gaps=[m.question for m in high])
        penalties = list(state.get("penalties", []))
        if high and not needs:
            penalties.append(f"{len(high)} high-impact fact(s) unresolved; classification proceeded on stated assumptions")
        return {"facts": facts.model_dump(), "needs_clarification": needs, "questions": questions,
                "unresolved_gaps": [m.question for m in high], "penalties": penalties,
                "confidences": [clamp(out.extraction_confidence)]}

    def check_clarification_needed(self, state: GRIState) -> str:
        return "clarify" if state.get("needs_clarification") else "continue"

    async def request_clarification(self, state: GRIState) -> Dict[str, Any]:
        qs = state["questions"]
        res = ClassificationResult(
            status=ClassificationStatus.NEEDS_CLARIFICATION, sku=state["request"].get("sku"),
            extracted_facts=ExtractedFacts.model_validate(state["facts"]),
            clarification_questions=[ClarificationQuestion(**q) for q in qs],
            answer_template={q["question"]: "" for q in qs},
            audit_summary="Classification paused: critical facts are missing. Answer the questions and resubmit the "
                          "same request with `clarification_answers` (or set strict_clarification=false to proceed on assumptions).")
        return {"result": res.model_dump(mode="json")}

    # ------------------------------------------------------------------ node 2 (deterministic)
    async def retrieve_candidates_and_rulings(self, state: GRIState) -> Dict[str, Any]:
        facts, product = state["facts"], state["request"]["product"]
        parts = list(facts.get("search_keywords") or [])
        parts += [facts.get("item_name") or "", facts.get("function") or ""]
        parts += [m["material"] for m in facts.get("materials", [])]
        if not any(p.strip() for p in parts):
            parts.append(product["description"])
        query = " ".join(parts) + " " + (product.get("description") or "")[:300]
        cands = await asyncio.to_thread(self.repos.hts.candidate_headings, query, 12)
        if not cands:
            return {"failure": "No candidate HTS headings were found for this product in the ingested tariff data.",
                    "query_text": query}
        chapters = sorted({c["chapter"] for c in cands})
        sections = sorted({s for s in (section_for_chapter(int(c)) for c in chapters) if s})
        notes = await asyncio.to_thread(self.repos.notes.for_scopes, chapters, sections)
        rulings = await asyncio.to_thread(self.repos.rulings.search, query, 5)
        for c in cands:
            c["samples"] = await asyncio.to_thread(self.repos.hts.sample_children, c["heading"], query, 5)
        return {"candidates": cands, "notes": notes, "rulings": rulings, "query_text": query}

    # ------------------------------------------------------------------ node 3 (Pro)
    async def evaluate_gri1_gri2(self, state: GRIState) -> Dict[str, Any]:
        req, facts = state["request"], state["facts"]
        cands, notes = state["candidates"], state["notes"]
        cand_txt = "\n".join(
            f"- {c['heading']}: {c['description']}\n    e.g. " + "; ".join(s["description"] for s in c["samples"][:4])
            for c in cands)
        prompt = (
            "PRODUCT\n" + _fmt_product(req["product"], req.get("clarification_answers") or {}) +
            "\n\nEXTRACTED FACTS\n" + json.dumps(facts) +
            "\n\nCANDIDATE 4-DIGIT HEADINGS (retrieved)\n" + cand_txt +
            "\n\nLEGAL NOTES (the only citable notes; cite by the bracketed note_ref)\n" + _fmt_notes(notes) +
            "\n\nANALOGOUS CROSS RULINGS (context only)\n" + _fmt_rulings(state["rulings"]) +
            "\n\nTASK (GRI 1, then GRI 2(a)):\n"
            "1. For EVERY candidate heading return one assessment. Apply the terms of the heading and the Section/Chapter "
            "notes FIRST. If a note excludes this product from the heading's Section/Chapter, set applies=false and cite "
            "that exclusion note in cited_note_refs. Also set applies=false if the heading's terms clearly do not describe "
            "the product.\n2. Set applies=true for each heading whose terms (read with the notes) describe the product, "
            "including headings that cover it only as incomplete/unfinished/unassembled (GRI 2(a)); cite the notes relied "
            "upon. Set gri2a_applied accordingly and explain.\n3. Do not pick a winner among applicable headings here; "
            "that is GRI 3."
        )
        out = await self.llm.generate(model=self.settings.pro_model, system=SYSTEM_BASE, prompt=prompt,
                                      schema=LLMGRI1Output)
        note_index = {n["note_ref"]: n for n in notes}
        desc = {c["heading"]: c["description"] for c in cands}
        valid: List[str] = []
        excluded: List[Dict[str, Any]] = []
        cited: List[str] = list(state.get("cited_notes", []))
        penalties = list(state.get("penalties", []))
        trail = list(state.get("trail", []))
        seen = set()
        for a in out.assessments:
            h = re.sub(r"\D", "", a.heading)[:4]
            if h not in desc or h in seen:
                continue  # hallucinated or duplicate heading
            seen.add(h)
            refs = [r for r in a.cited_note_refs if r in note_index]
            dropped = [r for r in a.cited_note_refs if r not in note_index]
            if dropped:
                penalties.append(f"Discarded {len(dropped)} unverifiable note citation(s) for heading {h}")
            cited += [r for r in refs if r not in cited]
            if a.applies:
                valid.append(h)
            else:
                excluded.append({"heading": h, "description": desc[h], "reason": a.reasoning, "cited_notes": refs})
        valid = sorted(valid)
        trail.append(GRIStep(
            gri_rule="GRI_1", model_used=self.settings.pro_model,
            outcome=f"{len(valid)} heading(s) survive: {', '.join(valid) or 'none'}",
            reasoning=out.summary, cited_notes=sorted({r for e in excluded for r in e["cited_notes"]} | set(cited))
        ).model_dump())
        if out.gri2a_applied:
            trail.append(GRIStep(gri_rule="GRI_2A", model_used=self.settings.pro_model,
                                 outcome="Incomplete/unassembled article treated as the complete article",
                                 reasoning=out.gri2a_reasoning or "").model_dump())
        update: Dict[str, Any] = {
            "valid_headings": valid, "excluded": excluded, "trail": trail, "cited_notes": cited,
            "penalties": penalties, "confidences": state["confidences"] + [clamp(out.confidence)]}
        if len(valid) == 1:
            update["locked_heading"] = valid[0]
        if not valid:
            update["failure"] = "No candidate heading survived GRI 1 legal-note exclusions and heading-term analysis."
        return update

    def route_after_gri1(self, state: GRIState) -> str:
        n = len(state.get("valid_headings", []))
        return "fail" if n == 0 else "gri6" if n == 1 else "gri3"

    # ------------------------------------------------------------------ node 4 (Pro + guardrail)
    async def evaluate_gri3(self, state: GRIState) -> Dict[str, Any]:
        req, valid = state["request"], state["valid_headings"]
        desc = {c["heading"]: c["description"] for c in state["candidates"]}
        prompt = (
            "PRODUCT\n" + _fmt_product(req["product"], req.get("clarification_answers") or {}) +
            "\n\nEXTRACTED FACTS\n" + json.dumps(state["facts"]) +
            "\n\nHEADINGS THAT PASSED GRI 1 (choose among these only)\n" +
            "\n".join(f"- {h}: {desc.get(h, '')}" for h in valid) +
            "\n\nRELEVANT LEGAL NOTES\n" + _fmt_notes(state["notes"]) +
            "\n\nANALOGOUS CROSS RULINGS (cite by ruling number if relied upon)\n" + _fmt_rulings(state["rulings"]) +
            "\n\nTASK: Apply GRI 3 in order. GRI_3A: choose the heading giving the most specific description over "
            "more general ones (unless each refers to only part of the materials/items, or to part of the items of a retail set). "
            "GRI_3B: for mixtures, composite goods or sets put up for retail sale, classify by the material or component "
            "giving the ESSENTIAL CHARACTER (consider bulk, quantity, weight, value, or role in relation to use) and fill "
            "factor_analysis with key=factor, value=finding. GRI_3C: only if 3(a) and 3(b) cannot decide, the heading that "
            "occurs last in numerical order among those equally meriting consideration. Return the rule that actually decided "
            "the question and selected_heading (null only for GRI_3C)."
        )
        out = await self.llm.generate(model=self.settings.pro_model, system=SYSTEM_BASE, prompt=prompt,
                                      schema=LLMGRI3Output)
        rule, selected, guardrail = out.rule, re.sub(r"\D", "", out.selected_heading or "")[:4], None
        conf = clamp(out.confidence)
        penalties = list(state.get("penalties", []))
        if rule == "GRI_3C":
            selected = max(valid)  # hard guardrail: last in numerical order
            guardrail = "GRI 3(c) enforced in Python: max(valid_headings)"
            penalties.append("Decided by GRI 3(c) (last in numerical order); inherently low-confidence")
            conf = min(conf, 0.6)
        elif selected not in valid:
            selected = max(valid)
            rule = "GRI_3C"
            guardrail = f"Model selected a heading outside valid_headings; fell back to GRI 3(c) max(valid_headings)={selected}"
            penalties.append("Model GRI 3 selection failed validation; GRI 3(c) fallback used")
            conf = min(conf, 0.5)
        rulings_idx = {r["ruling_number"] for r in state["rulings"]}
        cited_r = list(state.get("cited_rulings", []))
        cited_r += [n for n in out.cited_ruling_numbers if n in rulings_idx and n not in cited_r]
        reasoning = out.reasoning
        if out.essential_character_basis:
            reasoning += f" Essential character basis: {out.essential_character_basis}."
        if out.factor_analysis:
            reasoning += " Factors: " + "; ".join(f"{kv.key}: {kv.value}" for kv in out.factor_analysis) + "."
        trail = list(state["trail"]) + [GRIStep(
            gri_rule=rule, model_used=self.settings.pro_model,
            outcome=f"Heading {selected} selected over {', '.join(h for h in valid if h != selected)}",
            reasoning=reasoning, guardrail=guardrail).model_dump()]
        return {"locked_heading": selected, "trail": trail, "penalties": penalties, "cited_rulings": cited_r,
                "confidences": state["confidences"] + [conf]}

    # ------------------------------------------------------------------ node 5 (Flash drill-down, Pro escalation, tree validator)
    async def evaluate_gri6(self, state: GRIState) -> Dict[str, Any]:
        req, heading = state["request"], state["locked_heading"]
        facts_txt = _fmt_product(req["product"], req.get("clarification_answers") or {}) + "\nFACTS: " + json.dumps(state["facts"])
        trail = list(state["trail"])
        confs = list(state["confidences"])
        penalties = list(state.get("penalties", []))
        cited_r = list(state.get("cited_rulings", []))
        rulings_idx = {r["ruling_number"] for r in state["rulings"]}
        parent, depth, path_desc = heading, 0, []
        while depth < 10:
            children = await asyncio.to_thread(self.repos.hts.children, parent)
            if not children:
                break
            depth += 1
            if len(children) == 1:
                chosen = children[0]
                trail.append(GRIStep(gri_rule="GRI_6", outcome=f"Only one subheading level option: {format_hts(chosen['code']) if not chosen['is_group'] else chosen['description']}",
                                     reasoning="Single option at this tree level; no comparison required.").model_dump())
            else:
                chosen, step, conf, cited = await self._drill(facts_txt, heading, parent, children, state)
                trail.append(step)
                confs.append(conf)
                cited_r += [n for n in cited if n in rulings_idx and n not in cited_r]
                if chosen is None:
                    return {"failure": f"GRI 6 drill-down could not select a valid subheading under {parent}.",
                            "trail": trail, "confidences": confs, "penalties": penalties, "cited_rulings": cited_r}
            path_desc.append(chosen["description"])
            parent = chosen["code"]
        node = await asyncio.to_thread(self.repos.hts.exists_leaf, parent)
        if node is None:  # hard Python tree validator
            return {"failure": f"Tree validation failed: '{parent}' is not a real leaf tariff line in hts_nodes.",
                    "trail": trail, "confidences": confs, "penalties": penalties, "cited_rulings": cited_r}
        return {"final_code": node["code"], "trail": trail, "confidences": confs, "penalties": penalties,
                "cited_rulings": cited_r, "locked_heading": heading}

    async def _drill(self, facts_txt: str, heading: str, parent: str, children: List[Dict[str, Any]],
                     state: GRIState):
        options = "\n".join(
            f"{i}. {format_hts(c['code']) if not c['is_group'] else '(group)'} | {c['description']}"
            f"{' | general rate: ' + c['general_rate'] if c.get('general_rate') else ''}"
            for i, c in enumerate(children, start=1))
        lineage = await asyncio.to_thread(self.repos.hts.lineage, parent)
        ctx = " > ".join(n["description"].rstrip(":") for n in lineage + [await asyncio.to_thread(self.repos.hts.get, parent) or {"description": heading}])
        prompt = (
            "PRODUCT\n" + facts_txt + f"\n\nLOCKED HEADING: {heading}\nCURRENT TREE POSITION: {ctx}\n\n"
            "OPTIONS AT THIS LEVEL (same indent level; compare only these)\n" + options +
            "\n\nRELEVANT LEGAL NOTES\n" + _fmt_notes(state["notes"]) +
            "\n\nANALOGOUS CROSS RULINGS\n" + _fmt_rulings(state["rulings"]) +
            "\n\nTASK (GRI 6): choose the ONE option that applies. Compare only options of the same level; choose "
            "'Other' only if no specific option describes the product; if an option is a group heading, choosing it means "
            "you will continue inside it. Return option_number (1-based)."
        )
        escalation = self.settings.gri6_escalation_confidence
        for model in (self.settings.flash_model, self.settings.pro_model):
            out = await self.llm.generate(model=model, system=SYSTEM_BASE, prompt=prompt, schema=LLMDrillDown)
            valid_choice = 1 <= out.option_number <= len(children)
            conf = clamp(out.confidence)
            if valid_choice and (conf >= escalation or model == self.settings.pro_model):
                chosen = children[out.option_number - 1]
                label = format_hts(chosen["code"]) if not chosen["is_group"] else chosen["description"]
                step = GRIStep(gri_rule="GRI_6", model_used=model, outcome=f"Selected {label}: {chosen['description']}",
                               reasoning=out.reasoning,
                               guardrail=None if model == self.settings.flash_model else
                               "Escalated from Flash to Pro (low confidence or invalid option)").model_dump()
                return chosen, step, conf, out.cited_ruling_numbers
        return None, {}, 0.0, []

    # ------------------------------------------------------------------ node 6 (deterministic assembly)
    async def finalize(self, state: GRIState) -> Dict[str, Any]:
        req = state["request"]
        facts = ExtractedFacts.model_validate(state["facts"]) if state.get("facts") else None
        notes_idx = {n["note_ref"]: n for n in state.get("notes", [])}
        cited_notes = [
            CitedLegalNote(note_ref=r, scope=notes_idx[r]["scope"], ref=notes_idx[r]["ref"],
                           note_number=notes_idx[r]["note_number"], text_excerpt=notes_idx[r]["text"][:600],
                           is_exclusion=bool(notes_idx[r]["is_exclusion"]))
            for r in dict.fromkeys(state.get("cited_notes", [])) if r in notes_idx]
        excluded = [ExcludedHeading(**e) for e in state.get("excluded", [])]
        trail = [GRIStep.model_validate(s) for s in state.get("trail", [])]
        penalties = list(state.get("penalties", []))
        warnings = list(penalties)
        final = state.get("final_code")
        if state.get("failure") or not final:
            return {"result": ClassificationResult(
                status=ClassificationStatus.VALIDATION_FAILED, sku=req.get("sku"), extracted_facts=facts,
                valid_headings=state.get("valid_headings", []), locked_heading=state.get("locked_heading"),
                applied_gri_path=trail, cited_legal_notes=cited_notes, excluded_headings=excluded,
                audit_summary=state.get("failure") or "Classification failed validation.", warnings=warnings
            ).model_dump(mode="json")}
        node = await asyncio.to_thread(self.repos.hts.get, final)
        # rulings: those cited by the model + retrieved rulings whose HTS matches the final code
        rulings_idx = {r["ruling_number"]: r for r in state.get("rulings", [])}
        cited_rulings: List[CitedRuling] = []
        used = set()
        for num in state.get("cited_rulings", []):
            r = rulings_idx.get(num)
            if r and num not in used:
                used.add(num)
                cited_rulings.append(CitedRuling(ruling_number=num, hts_code=r["hts_code"], title=r["title"],
                                                 relevance="Relied upon by the model in the GRI analysis"))
        boost = 0.0
        for num, r in rulings_idx.items():
            code = re.sub(r"\D", "", r.get("hts_code") or "")
            if code and (final.startswith(code[:6]) or code.startswith(final[:6])) and num not in used:
                used.add(num)
                cited_rulings.append(CitedRuling(ruling_number=num, hts_code=r["hts_code"], title=r["title"],
                                                 relevance="Retrieved precedent whose HTS code agrees with the final classification"))
        if any(c.relevance.startswith("Retrieved") or c.relevance.startswith("Relied") for c in cited_rulings) and any(
                re.sub(r"\D", "", c.hts_code or "")[:6] == final[:6] for c in cited_rulings):
            boost = 0.05
        confs = state.get("confidences") or [0.5]
        base = sum(confs) / len(confs)
        pen = 0.0
        for p in penalties:
            pen += 0.10 if ("unresolved" in p or "3(c)" in p or "failed validation" in p) else 0.03
        confidence = round(max(0.05, min(0.99, base - min(pen, 0.3) + boost)), 2)
        gri_names = [s.gri_rule for s in trail]
        summary = (
            f"Classified under HTS {format_hts(final)} ({node['full_path'] if node else ''}). Path: "
            f"{' -> '.join(dict.fromkeys(gri_names))}. Headings considered: {', '.join(c['heading'] for c in state['candidates'])}. "
            f"Excluded at GRI 1: {', '.join(e.heading for e in excluded) or 'none'}. "
            f"{len(cited_notes)} legal note(s) and {len(cited_rulings)} ruling(s) cited. "
            + ("Warnings: " + "; ".join(warnings) + "." if warnings else ""))
        return {"result": ClassificationResult(
            status=ClassificationStatus.COMPLETED, sku=req.get("sku"), final_hts_code=final,
            final_hts_code_formatted=format_hts(final), hts_description=node["full_path"] if node else None,
            locked_heading=state.get("locked_heading"), valid_headings=state.get("valid_headings", []),
            applied_gri_path=trail, cited_legal_notes=cited_notes, cited_rulings=cited_rulings,
            excluded_headings=excluded, confidence_score=confidence, audit_summary=summary.strip(),
            extracted_facts=facts, warnings=warnings).model_dump(mode="json")}


def _pct(v: Optional[float]) -> Optional[float]:
    return None if v is None else clamp(v, 0.0, 100.0)


class ClassificationService:
    """Facade used by the API layer."""

    def __init__(self, repos: Repos, llm: LLM, settings: Settings):
        self.engine = GRIEngine(repos, llm, settings)
        self.llm = llm

    async def classify(self, req: ClassifyRequest) -> ClassificationResult:
        return await self.engine.run(req)
