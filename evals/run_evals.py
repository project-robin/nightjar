"""Evals: hygiene against seeded ground truth, replies against a labeled set.

    uv run python -m evals.run_evals                # replay cached model answers (no key needed)
    uv run python -m evals.run_evals --mode live    # call Drex, refresh the cache

Writes docs/eval_report.md and docs/eval_results.json.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from crm_hygiene.audit import rollback
from crm_hygiene.config import REPO_ROOT, get_settings
from crm_hygiene.crm.local import LocalCRM
from crm_hygiene.db import connect, one, rows, table_fingerprint
from crm_hygiene.drex import DrexClient, ReplayCache
from crm_hygiene.hygiene.nightly import run_nightly
from crm_hygiene.replies.classify import classify_with_drex, classify_with_rules
from crm_hygiene.replies.router import process_reply
from crm_hygiene.replies.webhooks import InboundReply
from crm_hygiene.seed import seed

EVAL_DIR = REPO_ROOT / "evals"
CACHE = EVAL_DIR / "cache" / "drex_cache.json"
RECEIVED = datetime(2026, 12, 3, 10, 0, 0)  # a Thursday; expected dates in replies.jsonl are relative to it


def make_drex(mode: str) -> DrexClient:
    if mode == "live" and CACHE.exists():
        CACHE.unlink()  # rebuild, so the committed cache holds exactly this run's answers
    return DrexClient(cache=ReplayCache(CACHE), replay_only=(mode == "replay"))


# -- hygiene ------------------------------------------------------------------------
def eval_hygiene(drex: DrexClient | None) -> dict:
    con = connect(":memory:")
    seed(con)
    crm = LocalCRM(con)
    true_dupes = one(con, "SELECT count(*) - count(DISTINCT person_key) n FROM seed_truth")["n"]
    persona_before = one(con, "SELECT avg((persona IS NOT NULL)::INT) v FROM crm_contacts")["v"]
    fps = {t: table_fingerprint(con, t) for t in ("crm_contacts", "crm_accounts", "crm_tasks")}

    summary = run_nightly(con, crm, drex=drex)

    merged = one(con, "SELECT count(*) n FROM crm_contacts WHERE merged_into IS NOT NULL")["n"]
    wrong = one(con, """
        SELECT count(*) n FROM crm_contacts c JOIN seed_truth t USING (contact_id)
        JOIN seed_truth s ON s.contact_id = c.merged_into
        WHERE c.merged_into IS NOT NULL AND t.person_key <> s.person_key""")["n"]
    remaining = one(con, """
        SELECT count(*) - count(DISTINCT t.person_key) n FROM crm_contacts c JOIN seed_truth t USING (contact_id)
        WHERE c.merged_into IS NULL""")["n"]
    persona = one(con, """
        SELECT count(*) FILTER (WHERE c.persona IS NOT NULL) mapped,
               count(*) FILTER (WHERE c.persona = t.true_persona) correct,
               count(*) FILTER (WHERE t.true_persona <> 'none') real_titles,
               count(*) n
        FROM crm_contacts c JOIN seed_truth t USING (contact_id) WHERE c.merged_into IS NULL""")
    persona_model = one(con, """
        SELECT count(*) n, count(*) FILTER (WHERE c.persona = t.true_persona) correct
        FROM crm_audit_log a JOIN crm_contacts c ON c.contact_id = a.object_id JOIN seed_truth t USING (contact_id)
        WHERE a.reason = 'persona:drex' AND a.field = 'persona'""")
    l2a = one(con, """
        SELECT count(*) n, count(*) FILTER (WHERE c.account_id = t.true_account_id
                                            OR (SELECT merged_into FROM crm_accounts WHERE account_id = t.true_account_id) = c.account_id) correct
        FROM crm_audit_log a JOIN crm_contacts c ON c.contact_id = a.object_id JOIN seed_truth t USING (contact_id)
        WHERE a.reason LIKE 'l2a:%' AND a.field = 'account_id'""")

    t_rb = datetime.now()
    rb = rollback(con, crm, summary["run_id"])
    rb_s = (datetime.now() - t_rb).total_seconds()
    restored_identical = all(table_fingerprint(con, t) == fps[t] for t in fps)

    return {
        "records": 1000,
        "true_duplicates": true_dupes,
        "duplicate_rate_before": round(true_dupes / 1000, 3),
        "duplicate_rate_after": round(remaining / (1000 - merged), 4),
        "dupes_merged": merged,
        "dupe_recall": round((merged - wrong) / true_dupes, 4),
        "dupe_precision": round((merged - wrong) / merged, 4) if merged else 1.0,
        "wrong_merges": wrong,
        "review_queue": summary["stats"].get("dupe_pairs_review", 0),
        "persona_mapped_before": round(persona_before, 3),
        "persona_mapped_after": round(persona["mapped"] / persona["n"], 3),
        "persona_accuracy": round(persona["correct"] / max(1, persona["mapped"]), 4),
        "persona_model_mapped": persona_model["n"],
        "persona_model_accuracy": round(persona_model["correct"] / max(1, persona_model["n"]), 4),
        "l2a_attached": l2a["n"],
        "l2a_accuracy": round(l2a["correct"] / max(1, l2a["n"]), 4),
        "health_before": summary["health_before"]["health_score"],
        "health_after": summary["health_after"]["health_score"],
        "field_changes": summary["changes"],
        "nightly_seconds": summary["duration_s"],
        "rollback_restored": rb.restored,
        "rollback_conflicts": len(rb.conflicts),
        "rollback_seconds": round(rb_s, 2),
        "rollback_byte_identical": restored_identical,
        "stats": summary["stats"],
    }


# -- replies ---------------------------------------------------------------------------
def load_replies() -> list[dict]:
    return [json.loads(line) for line in (EVAL_DIR / "replies.jsonl").read_text().splitlines() if line.strip()]


def _score(cases: list[dict], preds: list) -> dict:
    n = len(cases)
    correct = sum(p.bucket == c["expected_bucket"] for c, p in zip(cases, preds))
    per = defaultdict(lambda: [0, 0])
    confusion: Counter = Counter()
    for c, p in zip(cases, preds):
        per[c["expected_bucket"]][1] += 1
        per[c["expected_bucket"]][0] += p.bucket == c["expected_bucket"]
        if p.bucket != c["expected_bucket"]:
            confusion[f"{c['expected_bucket']}->{p.bucket}"] += 1
    date_cases = [(c, p) for c, p in zip(cases, preds) if c.get("expected_return_date")]
    date_ok = sum(str(p.return_date) == c["expected_return_date"] for c, p in date_cases)
    ref_cases = [(c, p) for c, p in zip(cases, preds) if c.get("expected_referral_email")]
    ref_ok = sum((p.referral_email or "") == c["expected_referral_email"] for c, p in ref_cases)
    name_ok = sum((p.referral_name or "").lower() == c["expected_referral_name"].lower() for c, p in ref_cases)
    false_ref = sum(1 for c, p in zip(cases, preds) if not c.get("expected_referral_email") and p.referral_email)
    lat = [p.latency_ms for p in preds if p.latency_ms]
    return {
        "n": n,
        "bucket_accuracy": round(correct / n, 4),
        "per_bucket": {k: f"{v[0]}/{v[1]}" for k, v in sorted(per.items())},
        "confusions": dict(confusion.most_common()),
        "return_date_exact": f"{date_ok}/{len(date_cases)}",
        "referral_email_exact": f"{ref_ok}/{len(ref_cases)}",
        "referral_name_exact": f"{name_ok}/{len(ref_cases)}",
        "false_referrals": false_ref,
        "latency_ms_p50": round(statistics.median(lat), 1) if lat else None,
        "latency_ms_p95": round(sorted(lat)[int(0.95 * (len(lat) - 1))], 1) if lat else None,
        "misses": [
            {"id": c["id"], "expected": c["expected_bucket"], "got": p.bucket, "confidence": round(p.confidence, 3),
             "return_date": str(p.return_date) if p.return_date else None, "referral": p.referral_email}
            for c, p in zip(cases, preds)
            if p.bucket != c["expected_bucket"]
            or (c.get("expected_return_date") and str(p.return_date) != c["expected_return_date"])
            or (c.get("expected_referral_email") and p.referral_email != c["expected_referral_email"])
        ],
    }


def eval_replies(drex: DrexClient) -> dict:
    cases = load_replies()
    rules = [classify_with_rules(body=c["body"], subject=c["subject"], sender_email=c["from_email"], received_at=RECEIVED) for c in cases]
    model = [
        classify_with_drex(body=c["body"], subject=c["subject"], sender_email=c["from_email"], sender_name=c["from_name"],
                           received_at=RECEIVED, drex=drex)
        for c in cases
    ]
    return {"drex": _score(cases, model), "rules_baseline": _score(cases, rules)}


def eval_reply_e2e(drex: DrexClient) -> dict:
    """Push every reply through the full router on a seeded CRM and check the side effects."""
    con = connect(":memory:")
    seed(con)
    crm = LocalCRM(con)
    cases = load_replies()
    referral_created = followup_ok = followup_n = 0
    totals, model_ms = [], []
    for c in cases:
        reply = InboundReply(source="eval", from_email=c["from_email"], from_name=c["from_name"], subject=c["subject"],
                             body=c["body"], received_at=RECEIVED, event_id=f"eval-{c['id']}")
        res = process_reply(con, crm, reply, drex=drex, notify=False)
        totals.append(res["total_ms"])
        model_ms.append(res["decision"]["latency_ms"])
        if c.get("expected_referral_email"):
            ref = crm.find_contact_by_email(c["expected_referral_email"])
            sender = crm.find_contact_by_email(c["from_email"])
            if ref and sender and ref.get("referred_by") == sender["contact_id"] and ref.get("account_id") == sender.get("account_id"):
                referral_created += 1
        if c["expected_bucket"] == "ooo" and c.get("expected_return_date"):
            followup_n += 1
            from crm_hygiene.replies.candidates import next_business_day
            want = next_business_day(date.fromisoformat(c["expected_return_date"]))
            task = one(con, "SELECT due_date FROM crm_tasks WHERE contact_id = ? AND subject LIKE 'Follow up after%'", [res["contact_id"]])
            followup_ok += bool(task and task["due_date"] == want)
    # Undo one referral reply end to end.
    rb_case = next(c for c in cases if c["id"] == "r01")
    ev = one(con, "SELECT run_id FROM reply_events WHERE event_id = ?", [f"eval-{rb_case['id']}"])
    rep = rollback(con, crm, ev["run_id"])
    gone = crm.find_contact_by_email(rb_case["expected_referral_email"]) is None
    n_ref = sum(1 for c in cases if c.get("expected_referral_email"))
    return {
        "referral_contacts_created_and_linked": f"{referral_created}/{n_ref}",
        "ooo_followups_on_correct_day": f"{followup_ok}/{followup_n}",
        "router_ms_p50": round(statistics.median(totals), 1),
        "triage_ms_p50": round(statistics.median(t + m for t, m in zip(totals, model_ms)), 1),
        "triage_ms_max": round(max(t + m for t, m in zip(totals, model_ms)), 1),
        "rollback_of_reply_removes_referral_contact": gone and not rep.conflicts,
    }


# -- report ----------------------------------------------------------------------------
def write_report(res: dict) -> None:
    h, r, rb, e = res["hygiene"], res["replies"]["drex"], res["replies"]["rules_baseline"], res["reply_e2e"]
    md = f"""# Eval report

Generated {res['generated_at']} · mode `{res['mode']}` · model `{res['model']}`

## Nightly hygiene (1,000 seeded records, scored against hidden ground truth)

| Metric | Before | After |
|---|---|---|
| Duplicate rate (true) | {h['duplicate_rate_before']:.1%} | {h['duplicate_rate_after']:.1%} |
| Persona-mapped contacts | {h['persona_mapped_before']:.0%} | {h['persona_mapped_after']:.0%} |
| CRM health score | {h['health_before']} | {h['health_after']} |

| Dedupe | |
|---|---|
| Injected duplicates | {h['true_duplicates']} |
| Merged | {h['dupes_merged']} |
| Recall | {h['dupe_recall']:.1%} |
| Precision | {h['dupe_precision']:.1%} ({h['wrong_merges']} wrong merges) |
| Sent to human review | {h['review_queue']} pairs |

| Other | |
|---|---|
| Persona accuracy (all mapped) | {h['persona_accuracy']:.1%} |
| Persona accuracy (model-mapped odd titles) | {h['persona_model_accuracy']:.1%} of {h['persona_model_mapped']} |
| Lead-to-account attach accuracy | {h['l2a_accuracy']:.1%} of {h['l2a_attached']} |
| Field changes written (all audited) | {h['field_changes']} |
| Nightly runtime | {h['nightly_seconds']}s |
| Rollback | {h['rollback_restored']} fields restored in {h['rollback_seconds']}s, {h['rollback_conflicts']} conflicts, byte-identical: **{h['rollback_byte_identical']}** |

## Reply intelligence ({r['n']} labeled replies)

| Metric | Drex (System One) | Keyword rules baseline |
|---|---|---|
| Bucket accuracy | **{r['bucket_accuracy']:.1%}** | {rb['bucket_accuracy']:.1%} |
| OOO / follow-up date exact | {r['return_date_exact']} | {rb['return_date_exact']} |
| Referral email exact | {r['referral_email_exact']} | {rb['referral_email_exact']} |
| Referral name exact | {r['referral_name_exact']} | {rb['referral_name_exact']} |
| False referrals | {r['false_referrals']} | {rb['false_referrals']} |
| Model latency p50 / p95 | {r['latency_ms_p50']} / {r['latency_ms_p95']} ms | – |

Per bucket (Drex): {', '.join(f'{k} {v}' for k, v in r['per_bucket'].items())}

Confusions (Drex): {r['confusions'] or 'none'}

### End to end (webhook payload → CRM writes → tasks)

| Check | Result |
|---|---|
| Referred contact created at the sender's account, linked via `referred_by` | {e['referral_contacts_created_and_linked']} |
| OOO follow-up task due the business day after the return date | {e['ooo_followups_on_correct_day']} |
| Reply triage time, webhook to CRM writes (model + router) p50 / max | {e['triage_ms_p50']} / {e['triage_ms_max']} ms |
| of which router + CRM writes (p50) | {e['router_ms_p50']} ms |
| Rolling back a reply run deletes the referral contact it created | {e['rollback_of_reply_removes_referral_contact']} |
"""
    (REPO_ROOT / "docs").mkdir(exist_ok=True)
    (REPO_ROOT / "docs" / "eval_report.md").write_text(md)
    (REPO_ROOT / "docs" / "eval_results.json").write_text(json.dumps(res, indent=2, default=str))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["replay", "live"], default="replay")
    args = ap.parse_args()
    drex = make_drex(args.mode)
    res = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": args.mode,
        "model": get_settings().drex_model,
        "hygiene": eval_hygiene(drex),
        "replies": eval_replies(drex),
        "reply_e2e": eval_reply_e2e(drex),
    }
    write_report(res)
    print((REPO_ROOT / "docs" / "eval_report.md").read_text())
    if res["replies"]["drex"]["misses"]:
        print("Misses:", json.dumps(res["replies"]["drex"]["misses"], indent=1))


if __name__ == "__main__":
    main()
