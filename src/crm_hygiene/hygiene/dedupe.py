"""Contact deduplication: blocking -> fuzzy scoring -> model tie-break -> clusters -> merge plan.

* Blocking keeps it O(n * block) instead of O(n^2): candidate pairs share an
  email identity, a phone, a full name, or (last name | first name) + company.
* Scoring uses rapidfuzz plus a nickname table (Bob == Robert) and hard
  negatives (same name at two different corporate domains is two people).
* Pairs >= auto threshold merge. Gray-zone pairs go to Drex as one batched
  request of Noul questions ("same person?"); unsure ones go to a human queue.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from itertools import combinations
from typing import Any

from rapidfuzz import fuzz

from crm_hygiene.drex import DrexClient, DrexError, noul
from crm_hygiene.hygiene.normalize import email_domain, email_identity, is_free_email, root_domain

NICKNAMES: dict[str, str] = {
    "bob": "robert", "rob": "robert", "bobby": "robert", "robbie": "robert",
    "bill": "william", "will": "william", "billy": "william", "liam": "william",
    "jim": "james", "jimmy": "james", "jamie": "james",
    "mike": "michael", "mikey": "michael", "mick": "michael",
    "dave": "david", "davey": "david",
    "chris": "christopher", "kit": "christopher",
    "tom": "thomas", "tommy": "thomas",
    "dan": "daniel", "danny": "daniel",
    "matt": "matthew", "matty": "matthew",
    "joe": "joseph", "joey": "joseph",
    "tony": "anthony", "ant": "anthony",
    "steve": "steven", "stephen": "steven",
    "nick": "nicholas", "nicky": "nicholas",
    "alex": "alexander", "xander": "alexander", "alexandra": "alexander",
    "sam": "samuel", "sammy": "samuel", "samantha": "samuel",
    "ben": "benjamin", "benji": "benjamin",
    "andy": "andrew", "drew": "andrew",
    "kate": "katherine", "katie": "katherine", "kathy": "katherine", "catherine": "katherine", "cathy": "katherine",
    "liz": "elizabeth", "beth": "elizabeth", "lizzie": "elizabeth", "betsy": "elizabeth",
    "jen": "jennifer", "jenny": "jennifer",
    "sue": "susan", "suzy": "susan",
    "meg": "margaret", "maggie": "margaret", "peggy": "margaret",
    "abby": "abigail", "vicky": "victoria", "tori": "victoria",
    "rich": "richard", "rick": "richard", "dick": "richard",
    "ed": "edward", "eddie": "edward", "ted": "edward",
    "greg": "gregory", "jon": "jonathan", "johnny": "john", "jack": "john",
    "pat": "patricia", "patty": "patricia", "trish": "patricia",
    "raj": "rajesh", "vik": "vikram", "sid": "siddharth", "abhi": "abhishek",
}

_COMPLETENESS_FIELDS = ("first_name", "last_name", "email", "phone", "title", "account_id", "state", "country", "persona")


def canon_first(name: str | None) -> str:
    n = (name or "").strip().lower()
    return NICKNAMES.get(n, n)


def _full(c: dict[str, Any]) -> str:
    return f"{(c.get('first_name') or '').strip()} {(c.get('last_name') or '').strip()}".strip().lower()


def _company(c: dict[str, Any]) -> str | None:
    """Company identity: the account if linked, else a corporate email root domain."""
    if c.get("account_id"):
        return f"acct:{c['account_id']}"
    if c.get("email") and not is_free_email(c["email"]):
        rd = root_domain(email_domain(c["email"]))
        return f"dom:{rd}" if rd else None
    return None


def _corp_root(c: dict[str, Any]) -> str | None:
    if c.get("email") and not is_free_email(c["email"]):
        return root_domain(email_domain(c["email"]))
    return None


@dataclass
class PairScore:
    a: str
    b: str
    score: float
    signals: dict[str, float] = field(default_factory=dict)
    model_prob: float | None = None
    decision: str = ""  # merge | review | distinct


def score_pair(a: dict[str, Any], b: dict[str, Any]) -> PairScore:
    sig: dict[str, float] = {}
    fa, fb = canon_first(a.get("first_name")), canon_first(b.get("first_name"))
    la, lb = (a.get("last_name") or "").strip().lower(), (b.get("last_name") or "").strip().lower()
    first_sim = 100.0 if fa and fa == fb else fuzz.ratio(fa, fb)
    last_sim = fuzz.ratio(la, lb)
    name_sim = 0.4 * first_sim + 0.6 * last_sim
    sig["name"] = round(name_sim, 1)

    ea, eb = email_identity(a.get("email")), email_identity(b.get("email"))
    if ea and ea == eb:
        sig["email_identity"] = 100.0
        # Same mailbox but a clearly different person's name (shared inbox like
        # james@ reused, or a bad import): never auto-merge, send to the gray zone.
        if la and lb and last_sim < 70:
            return PairScore(a["contact_id"], b["contact_id"], 85.0, sig)
        return PairScore(a["contact_id"], b["contact_id"], 100.0, sig)

    ca, cb = _company(a), _company(b)
    ra, rb = _corp_root(a), _corp_root(b)
    if ca and cb and ca == cb:
        company_sim = 100.0
    elif ra and rb and ra == rb:
        company_sim = 100.0
    elif ra and rb and ra.split(".")[0] == rb.split(".")[0]:
        company_sim = 90.0  # acme.com vs acme.co.uk
    elif ca is None or cb is None:
        company_sim = 50.0  # unknown (free email, no account): neither evidence for nor against
    else:
        company_sim = 0.0
    sig["company"] = company_sim

    pa, pb = a.get("phone"), b.get("phone")
    if pa and pb and pa == pb:
        contact_sim = 100.0
    else:
        la_local = (a.get("email") or "").split("@")[0]
        lb_local = (b.get("email") or "").split("@")[0]
        contact_sim = fuzz.ratio(la_local, lb_local) if la_local and lb_local else 50.0
        if pa and pb and pa != pb:
            contact_sim = min(contact_sim, 60.0)
    sig["contact"] = round(contact_sim, 1)

    score = 0.55 * name_sim + 0.25 * company_sim + 0.20 * contact_sim
    # Same (nickname-aware) full name and the same phone number is a person, even
    # when one record is on a personal mailbox and the other on a work one.
    if name_sim >= 95 and pa and pb and pa == pb and company_sim > 0:
        score = max(score, 95.0)
    # Same (nickname-aware) full name at the same company, with no conflicting phone.
    elif name_sim >= 95 and company_sim == 100.0 and not (pa and pb and pa != pb):
        score = max(score, 93.0)
    # Hard negative: two different corporate domains = two different companies.
    if company_sim == 0.0 and not (pa and pb and pa == pb):
        score = min(score, 65.0)
    return PairScore(a["contact_id"], b["contact_id"], round(score, 1), sig)


def candidate_pairs(contacts: list[dict[str, Any]], max_block: int = 50) -> set[tuple[str, str]]:
    blocks: dict[str, list[str]] = defaultdict(list)
    for c in contacts:
        cid = c["contact_id"]
        if (e := email_identity(c.get("email"))):
            blocks[f"e:{e}"].append(cid)
        if c.get("phone"):
            blocks[f"p:{c['phone']}"].append(cid)
        last = (c.get("last_name") or "").strip().lower()
        first = canon_first(c.get("first_name"))
        if first and last:
            blocks[f"n:{first}|{last}"].append(cid)
        comp = _company(c) or ""
        if (rd := _corp_root(c)):
            comp_key = rd.split(".")[0]
        else:
            comp_key = comp
        if last and comp_key:
            blocks[f"lc:{last[:4]}|{comp_key}"].append(cid)
        if first and comp_key:
            blocks[f"fc:{first}|{comp_key}"].append(cid)
    pairs: set[tuple[str, str]] = set()
    for ids in blocks.values():
        if len(ids) < 2 or len(ids) > max_block:
            continue
        for x, y in combinations(sorted(set(ids)), 2):
            pairs.add((x, y))
    return pairs


def _pair_state(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    keep = ("first_name", "last_name", "email", "phone", "title", "state", "country")
    return {"record_a": {k: a.get(k) for k in keep}, "record_b": {k: b.get(k) for k in keep}}


def adjudicate_with_drex(
    gray: list[PairScore], by_id: dict[str, dict[str, Any]], drex: DrexClient, batch_size: int = 10
) -> None:
    """Fill `model_prob` on gray-zone pairs. One request per batch; questions run in parallel."""
    for start in range(0, len(gray), batch_size):
        batch = gray[start : start + batch_size]
        state = {f"pair_{i}": _pair_state(by_id[p.a], by_id[p.b]) for i, p in enumerate(batch)}
        questions = {
            f"q{i}": noul(
                f"Are `pair_{i}.record_a` and `pair_{i}.record_b` the same real person (one is a duplicate CRM "
                "record of the other)? Consider nicknames, typos, personal vs work email, and job changes; two "
                "different people can share a common name.",
                {"true": "Same person, so the records should be merged", "false": "Two different people"},
            )
            for i in range(len(batch))
        }
        try:
            res = drex.evaluate(state, questions)
        except DrexError:
            continue
        for i, p in enumerate(batch):
            ans = res.answers.get(f"q{i}")
            if ans and ans.noul is not None:
                p.model_prob = float(ans.noul)


def find_duplicates(
    contacts: list[dict[str, Any]],
    *,
    auto_score: float = 92.0,
    review_score: float = 70.0,
    drex: DrexClient | None = None,
    drex_merge_prob: float = 0.85,
) -> tuple[list[PairScore], list[PairScore]]:
    """Return (pairs to merge, pairs for human review)."""
    by_id = {c["contact_id"]: c for c in contacts}
    scored = [score_pair(by_id[a], by_id[b]) for a, b in sorted(candidate_pairs(contacts))]
    merges = [p for p in scored if p.score >= auto_score]
    gray = [p for p in scored if review_score <= p.score < auto_score]
    for p in merges:
        p.decision = "merge"
    if drex is not None and gray:
        adjudicate_with_drex(gray, by_id, drex)
    review: list[PairScore] = []
    for p in gray:
        if p.model_prob is not None and p.model_prob >= drex_merge_prob:
            p.decision = "merge"
            merges.append(p)
        elif p.model_prob is not None and p.model_prob <= 1 - drex_merge_prob:
            p.decision = "distinct"
        else:
            p.decision = "review"
            review.append(p)
    return merges, review


def clusters(pairs: list[PairScore]) -> list[list[str]]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p in pairs:
        ra, rb = find(p.a), find(p.b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups: dict[str, list[str]] = defaultdict(list)
    for x in list(parent):
        groups[find(x)].append(x)
    return [sorted(g) for g in groups.values() if len(g) > 1]


def _ts(v: Any) -> float:
    return v.timestamp() if isinstance(v, datetime) else 0.0


def pick_survivor(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Most complete record wins; corporate email and recent activity break ties."""

    def rank(c: dict[str, Any]) -> tuple:
        filled = sum(1 for f in _COMPLETENESS_FIELDS if c.get(f) not in (None, ""))
        corp = 0 if is_free_email(c.get("email")) else 1
        return (filled + corp, _ts(c.get("last_activity_at")), -_ts(c.get("created_at")), c["contact_id"])

    return max(records, key=rank)


MERGE_FILL_FIELDS = ("phone", "title", "persona", "seniority", "account_id", "state", "country", "last_activity_at")


def merge_plan(records: list[dict[str, Any]]) -> tuple[str, dict[str, Any], list[str]]:
    """Return (survivor_id, fields to set on survivor, loser ids).

    Survivor keeps its own values; empty fields are filled from the most
    recently active loser that has one.
    """
    survivor = pick_survivor(records)
    losers = sorted((r for r in records if r is not survivor), key=lambda r: _ts(r.get("last_activity_at")), reverse=True)
    fill: dict[str, Any] = {}
    for f in MERGE_FILL_FIELDS:
        if survivor.get(f) in (None, ""):
            for lo in losers:
                if lo.get(f) not in (None, ""):
                    fill[f] = lo[f]
                    break
    latest = max((r.get("last_activity_at") for r in records if r.get("last_activity_at")), default=None)
    if latest and survivor.get("last_activity_at") != latest:
        fill["last_activity_at"] = latest
    return survivor["contact_id"], fill, [lo["contact_id"] for lo in losers]
