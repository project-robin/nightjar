"""Reply classification + OOO-date / referral extraction in one Drex request.

One request carries every question, answered in parallel:
  bucket          Choice over the six buckets (+ `unclear` escape hatch)
  return_date     Choice over the date spans code found (+ none)
  referral_email  Choice over the email spans code found (+ none)
  referral_name   Choice over the name spans code found (+ none)
The pick questions are speculative: code only uses them when the bucket
needs them. No key / API down -> a keyword-rules fallback with the same
output shape, marked `classifier="rules"` and always routed to a human
when it is unsure.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

from crm_hygiene.drex import NONE_OPTION, DrexClient, DrexError, choice
from crm_hygiene.replies.candidates import find_dates, find_emails, find_names, name_from_email, resolve_date

BUCKETS: dict[str, str] = {
    "interested": "Positive interest: wants to learn more, asks about pricing, features, or a trial, but has not asked for a meeting time",
    "meeting_requested": "Explicitly asks for, accepts, or proposes a call, demo, or meeting time, or shares a calendar link",
    "referral": "Says they are the wrong person and points to someone else who should be contacted instead",
    "not_now": "Not interested right now but open later: bad timing, no budget this quarter, already locked into a contract, check back later",
    "ooo": "Automatic or manual out-of-office / vacation / leave notice saying the person is away",
    "unsubscribe": "Asks to be removed or to stop emailing, says not interested at all, or is hostile, rude, or threatens to report spam",
    "unclear": "None of the above: a question unrelated to the offer, a bounce, a blank message, or too ambiguous to act on",
}
HOT_BUCKETS = {"interested", "meeting_requested"}
# Shared inboxes are never created as people in the CRM.
ROLE_LOCALPARTS = {
    "support", "help", "helpdesk", "info", "hello", "hi", "contact", "sales", "team", "admin", "office",
    "noreply", "no-reply", "donotreply", "billing", "accounts", "careers", "jobs", "hr", "marketing", "ops",
    "security", "legal", "press", "service", "customerservice", "success",
}


def is_role_address(email: str) -> bool:
    return email.split("@", 1)[0].split("+", 1)[0].lower() in ROLE_LOCALPARTS


@dataclass
class ReplyDecision:
    bucket: str
    confidence: float
    probabilities: dict[str, float] = field(default_factory=dict)
    return_span: str | None = None
    return_date: date | None = None
    referral_email: str | None = None
    referral_name: str | None = None
    shared_inbox: str | None = None  # e.g. support@ named as a fallback; noted, never created
    classifier: str = "drex"
    latency_ms: float = 0.0
    candidates: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["return_date"] = self.return_date.isoformat() if self.return_date else None
        return d


def _strip_quoted(body: str) -> str:
    """Drop the quoted original message so we classify only what the person wrote."""
    lines = []
    for line in body.splitlines():
        if line.strip().startswith(">"):
            continue
        if re.match(r"^\s*On .+wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line, re.I):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _choose_name(picked: str | None, email: str | None) -> str | None:
    derived = name_from_email(email) if email else None
    if picked and derived and len(picked.split()) == 1 and derived.lower().startswith(picked.lower()):
        return derived
    return picked or derived


def classify_with_drex(
    *, body: str, subject: str, sender_email: str, sender_name: str | None, received_at: datetime, drex: DrexClient
) -> ReplyDecision:
    text = _strip_quoted(body)
    dates = find_dates(text)
    emails = find_emails(text, exclude={sender_email})
    names = find_names(text, emails, exclude={(sender_name or "").lower()} | {p.lower() for p in (sender_name or "").split()})
    state = {
        "reply": {"from": sender_email, "from_name": sender_name, "subject": subject, "body": text},
        "context": "This is a reply to a cold B2B sales email we sent to the sender.",
    }
    questions: dict[str, Any] = {
        "bucket": choice("Which category best describes the reply in `reply`, from the sales team's point of view?", dict(BUCKETS)),
    }
    if dates:
        questions["return_date"] = choice(
            "Which of these spans from `reply.body` is the date the sender says they will be back at work, or "
            "says to follow up / check back? Pick the return or follow-up date, not the date they left.",
            {**{d: None for d in dates}, NONE_OPTION: "None of these is a return or follow-up date"},
        )
    if emails:
        questions["referral_email"] = choice(
            "Which email address in `reply.body` belongs to the other person the sender says we should contact "
            "instead of (or while away from) them?",
            {**{e: None for e in emails}, NONE_OPTION: "The reply does not point us to anyone else's email"},
        )
    if names:
        questions["referral_name"] = choice(
            "Which of these is the name of the other person the sender says we should contact instead of them? "
            "Not the sender, and not a company name.",
            {**{n: None for n in names}, NONE_OPTION: "The reply does not name another person to contact"},
        )

    t0 = time.perf_counter()
    res = drex.evaluate(state, questions)
    latency = res.latency_ms or round((time.perf_counter() - t0) * 1000, 1)
    b = res.answers["bucket"]
    out = ReplyDecision(
        bucket=b.choice or "unclear",
        confidence=float(b.confidence or 0.0),
        probabilities={k: round(v, 4) for k, v in b.probabilities.items()},
        classifier="drex",
        latency_ms=latency,
        candidates={"dates": dates, "emails": emails, "names": names},
    )
    if (rd := res.answers.get("return_date")) and rd.choice and rd.choice != NONE_OPTION:
        out.return_span = rd.choice
        out.return_date = resolve_date(rd.choice, received_at)
    picked_email = None
    if (re_ := res.answers.get("referral_email")) and re_.choice and re_.choice != NONE_OPTION:
        picked_email = re_.choice.lower()
    picked_name = None
    if (rn := res.answers.get("referral_name")) and rn.choice and rn.choice != NONE_OPTION:
        picked_name = rn.choice
    if picked_email and is_role_address(picked_email):
        out.shared_inbox, picked_email, picked_name = picked_email, None, None
    out.referral_email = picked_email
    out.referral_name = _choose_name(picked_name, picked_email) if (picked_email or picked_name) else None
    return out


# -- rules fallback -----------------------------------------------------------------
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("unsubscribe", re.compile(r"\b(unsubscribe|remove me|stop (emailing|contacting)|take me off|do not contact|don't contact|not interested|spam|f\*+|leave me alone)\b", re.I)),
    ("ooo", re.compile(r"\b(out of (the )?office|ooo|on (vacation|holiday|leave|pto)|parental leave|away from (my )?(desk|email)|limited access to email|currently traveling)\b", re.I)),
    ("referral", re.compile(r"\b(wrong person|not the right person|better person|reach out to|talk to|contact (my colleague|our)|loop(ing)? in|cc'?ing|handles this|owns this)\b", re.I)),
    ("meeting_requested", re.compile(r"\b(book a (call|time|meeting|demo)|schedule|calendly|let'?s (talk|chat|meet|set up)|free (on|at)|available (on|at)|does .+ work for you|send (me )?(an? )?invite|grab (some )?time|hop on a call)\b", re.I)),
    ("not_now", re.compile(r"\b(not (right )?now|bad timing|next (quarter|year)|no budget|circle back|check back|reach out (again )?in|locked in|under contract|revisit|maybe later|not a priority)\b", re.I)),
    ("interested", re.compile(r"\b(interested|tell me more|sounds (good|great|interesting)|pricing|learn more|curious|send (over )?(more )?(info|details|deck)|how does (it|this) work)\b", re.I)),
]


def classify_with_rules(*, body: str, subject: str, sender_email: str, received_at: datetime, **_: Any) -> ReplyDecision:
    text = _strip_quoted(body)
    hay = f"{subject}\n{text}"
    bucket = next((b for b, rx in _RULES if rx.search(hay)), "unclear")
    dates = find_dates(text)
    emails = find_emails(text, exclude={sender_email})
    out = ReplyDecision(bucket=bucket, confidence=0.5 if bucket != "unclear" else 0.0, classifier="rules",
                        candidates={"dates": dates, "emails": emails})
    for d in dates:
        if (rd := resolve_date(d, received_at)) and rd >= received_at.date():
            out.return_span, out.return_date = d, rd
            break
    people = [e for e in emails if not is_role_address(e)]
    if bucket in ("referral", "ooo"):
        if people:
            out.referral_email = people[0].lower()
            out.referral_name = name_from_email(people[0])
        elif emails:
            out.shared_inbox = emails[0].lower()
    return out


def classify_reply(
    *, body: str, subject: str, sender_email: str, sender_name: str | None, received_at: datetime, drex: DrexClient | None
) -> ReplyDecision:
    if drex is not None:
        try:
            return classify_with_drex(body=body, subject=subject, sender_email=sender_email, sender_name=sender_name,
                                      received_at=received_at, drex=drex)
        except DrexError:
            pass
    return classify_with_rules(body=body, subject=subject, sender_email=sender_email, received_at=received_at)
