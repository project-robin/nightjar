"""Job title -> (persona, seniority).

Rules first: they are free, instant and cover the bulk of real titles.
Titles the rules cannot place ("Revenue Wizard", "Chief Happiness Officer",
"Builder @ stealth") go to Drex in batches, as Choice questions with a
`unknown` escape hatch. A model answer below the confidence floor is left
unmapped instead of guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from crm_hygiene.drex import NONE_OPTION, DrexClient, DrexError, choice

PERSONAS: dict[str, str] = {
    "executive": "Founder, CEO, President, COO, General Manager or owner running the whole business",
    "engineering": "Software, data, ML/AI, infrastructure, DevOps or platform engineering, including CTO",
    "product": "Product management, product design, UX research",
    "sales": "Account executives, SDR/BDR, sales leadership, partnerships and business development, CRO",
    "marketing": "Demand gen, growth marketing, content, brand, product marketing, CMO",
    "revops": "Revenue operations, sales operations, marketing operations, GTM engineering, CRM admin, BizOps",
    "customer_success": "Customer success, account management after the sale, support, onboarding, implementation",
    "finance": "Finance, accounting, FP&A, procurement, CFO",
    "it_security": "IT, security, compliance, CIO, CISO, systems administration",
    "people": "HR, recruiting, talent, people operations, culture",
    "other": "A real job that fits none of the functions above (legal, student, consultant, etc.)",
}

SENIORITIES: dict[str, str] = {
    "c_level": "Chief officer, founder, co-founder, president or owner",
    "vp": "Vice president (VP, SVP, EVP) or head of a whole function",
    "director": "Director or senior director",
    "manager": "Manager, lead, or team lead",
    "ic": "Individual contributor without people-management signal",
}

# (pattern, persona). Order matters: first match wins.
_PERSONA_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(rev\s*ops|revenue operations|sales ops|sales operations|marketing ops|marketing operations|gtm (engineer|ops)|go[- ]to[- ]market (engineer|operations)|crm (admin|manager)|salesforce admin|hubspot admin|biz\s*ops|business operations)\b", re.I), "revops"),
    (re.compile(r"\b(cto|chief technology|engineer(ing)?|developer|devops|sre|software|programmer|data scientist|machine learning|ml |ai engineer|architect|platform|infrastructure|backend|frontend|full[- ]?stack)\b", re.I), "engineering"),
    (re.compile(r"\b(ciso|cio|chief information|security|it manager|it director|information technology|sysadmin|systems administrator|compliance|helpdesk|it\b)", re.I), "it_security"),
    (re.compile(r"\b(cfo|chief financial|finance|financial|accountant|accounting|controller|fp&a|procurement|treasury|bookkeep)", re.I), "finance"),
    (re.compile(r"\b(cmo|chief marketing|marketing|demand gen|growth|content|brand|seo|communications|pr manager|social media|copywriter)\b", re.I), "marketing"),
    (re.compile(r"\b(cro|chief revenue|sales|account executive|\bae\b|sdr|bdr|business development|partnerships?|channel|inside sales|enterprise accounts?)\b", re.I), "sales"),
    (re.compile(r"\b(customer success|csm|account manager|support|onboarding|implementation|customer experience|client services)\b", re.I), "customer_success"),
    (re.compile(r"\b(product manager|product management|head of product|vp product|product owner|cpo|chief product|ux|ui designer|product designer|user research)\b", re.I), "product"),
    (re.compile(r"\b(chro|hr|human resources|recruit(er|ing)|talent|people (ops|operations|partner)|head of people)\b", re.I), "people"),
    (re.compile(r"\b(ceo|chief executive|founder|co-?founder|president|owner|managing director|general manager|coo|chief operating)\b", re.I), "executive"),
    (re.compile(r"\b(lawyer|attorney|counsel|legal|paralegal|consultant|student|intern|professor|teacher)\b", re.I), "other"),
]

_SENIORITY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(chief|ceo|cto|cfo|coo|cmo|cro|cio|ciso|cpo|chro|founder|co-?founder|president|owner)\b", re.I), "c_level"),
    (re.compile(r"\b(vp|v\.p\.|vice president|svp|evp|head of)\b", re.I), "vp"),
    (re.compile(r"\b(director|dir\.)\b", re.I), "director"),
    (re.compile(r"\b(manager|mgr|lead|team lead|supervisor)\b", re.I), "manager"),
]


@dataclass
class PersonaResult:
    persona: str | None
    seniority: str | None
    method: str  # rules | drex | unmapped
    confidence: float = 1.0


def map_title_rules(title: str | None) -> PersonaResult:
    if not title or not title.strip():
        return PersonaResult(None, None, "unmapped", 0.0)
    persona = next((p for rx, p in _PERSONA_RULES if rx.search(title)), None)
    seniority = next((s for rx, s in _SENIORITY_RULES if rx.search(title)), None)
    if persona is None:
        return PersonaResult(None, seniority, "unmapped", 0.0)
    return PersonaResult(persona, seniority or "ic", "rules", 1.0)


def map_titles_with_drex(
    titles: list[str], drex: DrexClient, *, batch_size: int = 15, min_confidence: float = 0.5
) -> dict[str, PersonaResult]:
    """Ask Drex about titles the rules could not place. One request per batch,
    two Choice questions (persona, seniority) per title, all answered in parallel."""
    out: dict[str, PersonaResult] = {}
    persona_opts: dict[str, str | None] = {**PERSONAS, NONE_OPTION: "Not a real job title (gibberish, blank, or a joke with no function)"}
    for start in range(0, len(titles), batch_size):
        batch = titles[start : start + batch_size]
        state = {"job_titles": batch}
        questions = {}
        for i, _ in enumerate(batch):
            questions[f"p{i}"] = choice(
                f"Which business function does the person with the job title at `job_titles[{i}]` most likely work in? "
                "Read playful or inflated titles for their real function.",
                persona_opts,
            )
            questions[f"s{i}"] = choice(
                f"What seniority does the job title at `job_titles[{i}]` signal?", dict(SENIORITIES)
            )
        try:
            res = drex.evaluate(state, questions)
        except DrexError:
            continue
        for i, t in enumerate(batch):
            p, s = res.answers.get(f"p{i}"), res.answers.get(f"s{i}")
            if p is None or p.choice in (None, NONE_OPTION) or (p.confidence or 0) < min_confidence:
                out[t] = PersonaResult(None, None, "unmapped", float((p and p.confidence) or 0))
                continue
            out[t] = PersonaResult(p.choice, s.choice if s else "ic", "drex", float(p.confidence or 0))
    return out
