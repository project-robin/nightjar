"""Turn a classified reply into CRM updates, tasks and Slack alerts.

Each reply is its own audited run (kind="reply"), so any reply's effects,
including a referred contact the agent created, can be undone with
`crmops rollback <run_id>`.
"""

from __future__ import annotations

import json
import time
from datetime import date, timedelta
from typing import Any

import duckdb

from crm_hygiene import slack
from crm_hygiene.audit import AuditedCRM, finish_run, start_run
from crm_hygiene.config import Settings, get_settings
from crm_hygiene.crm.base import CRM
from crm_hygiene.db import one
from crm_hygiene.drex import DrexClient
from crm_hygiene.hygiene.normalize import email_domain, is_free_email, normalize_name, root_domain
from crm_hygiene.hygiene.persona import map_title_rules
from crm_hygiene.replies.candidates import next_business_day
from crm_hygiene.replies.classify import HOT_BUCKETS, ReplyDecision, classify_reply
from crm_hygiene.replies.webhooks import InboundReply

NURTURE_DAYS = 90
OOO_DEFAULT_DAYS = 7


def _match_account(con: duckdb.DuckDBPyConnection, email: str) -> str | None:
    if is_free_email(email):
        return None
    rd = root_domain(email_domain(email))
    hit = one(
        con,
        "SELECT account_id FROM crm_accounts WHERE NOT is_deleted AND merged_into IS NULL AND root_domain(domain) = ? "
        "ORDER BY account_id LIMIT 1",
        [rd],
    )
    return hit["account_id"] if hit else None


def _ensure_sender(acrm: AuditedCRM, con: duckdb.DuckDBPyConnection, reply: InboundReply, actions: list[dict]) -> dict[str, Any]:
    found = acrm.find_contact_by_email(reply.from_email)
    if found:
        return found
    first, _, last = (reply.from_name or "").partition(" ")
    cid = acrm.create(
        "contact",
        {
            "first_name": normalize_name(first) if first else None,
            "last_name": normalize_name(last) if last else None,
            "email": reply.from_email,
            "account_id": _match_account(con, reply.from_email),
            "lead_status": "new",
            "lifecycle_stage": "lead",
            "source": f"reply_unknown_sender:{reply.source}",
            "do_not_contact": False,
            "is_deleted": False,
        },
        reason="reply:create_sender",
    )
    actions.append({"action": "create_contact", "contact_id": cid, "why": "sender not in CRM"})
    return acrm.get("contact", cid) or {"contact_id": cid, "email": reply.from_email}


def _task(acrm: AuditedCRM, contact_id: str, subject: str, due: date, body: str, reason: str, actions: list[dict]) -> str:
    tid = acrm.create(
        "task",
        {"contact_id": contact_id, "subject": subject, "body": body, "due_date": due, "status": "open",
         "created_by": "crm-hygiene-agent", "is_deleted": False},
        reason=reason,
    )
    actions.append({"action": "create_task", "task_id": tid, "contact_id": contact_id, "subject": subject, "due": due.isoformat()})
    return tid


def _referral(
    acrm: AuditedCRM, con: duckdb.DuckDBPyConnection, sender: dict[str, Any], d: ReplyDecision, today: date,
    actions: list[dict], urgent: bool,
) -> str | None:
    """Create (or reuse) the referred person at the sender's account and queue outreach."""
    sender_name = f"{sender.get('first_name') or ''} {sender.get('last_name') or ''}".strip() or sender.get("email")
    due = today if urgent else next_business_day(today)
    if not d.referral_email:
        if d.referral_name:
            _task(acrm, sender["contact_id"], f"Find email for {d.referral_name} (referred by {sender_name})", due,
                  "The reply named a person but gave no email address.", "reply:referral_task", actions)
        return None
    existing = acrm.find_contact_by_email(d.referral_email)
    if existing:
        ref_id = existing["contact_id"]
        actions.append({"action": "referral_exists", "contact_id": ref_id})
    else:
        first, _, last = (d.referral_name or "").partition(" ")
        account_id = sender.get("account_id") or _match_account(con, d.referral_email)
        ref_id = acrm.create(
            "contact",
            {
                "first_name": first or None, "last_name": last or None, "email": d.referral_email,
                "account_id": account_id, "lead_status": "new", "lifecycle_stage": "lead",
                "referred_by": sender["contact_id"], "source": "reply_referral", "do_not_contact": False,
                "is_deleted": False,
            },
            reason="reply:create_referral",
        )
        actions.append({"action": "create_referral_contact", "contact_id": ref_id, "email": d.referral_email,
                        "name": d.referral_name, "account_id": account_id})
    _task(acrm, ref_id, f"Reach out to {d.referral_name or d.referral_email} (referred by {sender_name})", due,
          f"{sender_name} pointed us to this person. Mention the referral in the first line.", "reply:referral_task", actions)
    return ref_id


def apply_decision(
    acrm: AuditedCRM, con: duckdb.DuckDBPyConnection, reply: InboundReply, d: ReplyDecision, settings: Settings
) -> tuple[dict[str, Any], list[dict], bool]:
    actions: list[dict] = []
    today = reply.received_at.date()
    sender = _ensure_sender(acrm, con, reply, actions)
    cid = sender["contact_id"]
    needs_human = d.bucket == "unclear" or d.confidence < settings.reply_min_confidence

    def set_status(fields: dict[str, Any], why: str) -> None:
        if acrm.update("contact", cid, fields, reason=f"reply:{d.bucket}"):
            actions.append({"action": "update_contact", "contact_id": cid, "fields": fields, "why": why})

    if needs_human:
        _task(acrm, cid, f"Triage reply from {reply.from_email}", today,
              f"Agent was unsure (bucket={d.bucket}, confidence={d.confidence:.2f}). Read and route by hand.",
              "reply:needs_human", actions)
        return sender, actions, True

    if d.bucket == "interested":
        set_status({"lead_status": "interested", "lifecycle_stage": "sql"}, "positive reply")
        _task(acrm, cid, "Reply to interested lead within 1 hour", today, reply.body[:500], "reply:hot_task", actions)
    elif d.bucket == "meeting_requested":
        set_status({"lead_status": "meeting_requested", "lifecycle_stage": "sql"}, "asked for a meeting")
        _task(acrm, cid, "Book the meeting they asked for", today, reply.body[:500], "reply:hot_task", actions)
    elif d.bucket == "referral":
        set_status({"lead_status": "referred"}, "pointed us to someone else")
        _referral(acrm, con, sender, d, today, actions, urgent=False)
    elif d.bucket == "not_now":
        due = d.return_date if d.return_date and d.return_date > today else today + timedelta(days=NURTURE_DAYS)
        set_status({"lead_status": "nurture"}, "bad timing")
        _task(acrm, cid, "Check back in (they asked us to wait)", due,
              f"Follow-up date from reply: {d.return_span or f'default +{NURTURE_DAYS} days'}", "reply:nurture_task", actions)
    elif d.bucket == "ooo":
        if d.return_date and d.return_date >= today:
            due = next_business_day(d.return_date)
            note = f"Back {d.return_date.isoformat()} (from '{d.return_span}'); follow up next business day."
        else:
            due = today + timedelta(days=OOO_DEFAULT_DAYS)
            note = f"No return date found; default +{OOO_DEFAULT_DAYS} days."
        if d.shared_inbox:
            note += f" Urgent fallback named in the reply: {d.shared_inbox} (shared inbox, not added as a contact)."
        set_status({"lead_status": "ooo"}, "out of office")
        _task(acrm, cid, "Follow up after out-of-office", due, note, "reply:ooo_task", actions)
        if d.referral_email or d.referral_name:
            _referral(acrm, con, sender, d, today, actions, urgent=True)
    elif d.bucket == "unsubscribe":
        set_status({"lead_status": "unsubscribed", "do_not_contact": True}, "opt-out")
        open_tasks = [t for t in acrm.list_objects("task") if t.get("contact_id") == cid and t.get("status") == "open"]
        for t in open_tasks:
            if acrm.update("task", t["task_id"], {"status": "cancelled"}, reason="reply:unsubscribe"):
                actions.append({"action": "cancel_task", "task_id": t["task_id"]})

    if acrm.update("contact", cid, {"last_activity_at": reply.received_at}, reason="reply:activity"):
        pass
    if not sender.get("persona") and sender.get("title"):
        r = map_title_rules(sender["title"])
        if r.persona:
            acrm.update("contact", cid, {"persona": r.persona, "seniority": r.seniority}, reason="persona:rules")
    return sender, actions, False


def process_reply(
    con: duckdb.DuckDBPyConnection,
    crm: CRM,
    reply: InboundReply,
    *,
    drex: DrexClient | None,
    settings: Settings | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    settings = settings or get_settings()
    prior = one(con, "SELECT event_id, run_id, bucket FROM reply_events WHERE event_id = ?", [reply.event_id])
    if prior:  # webhook retries must not double-apply
        return {"duplicate": True, **prior}

    t0 = time.perf_counter()
    run_id = start_run(con, "reply", crm.provider)
    acrm = AuditedCRM(crm, con, run_id)
    try:
        d = classify_reply(body=reply.body, subject=reply.subject, sender_email=reply.from_email,
                           sender_name=reply.from_name, received_at=reply.received_at, drex=drex)
        sender, actions, needs_human = apply_decision(acrm, con, reply, d, settings)
    except Exception as exc:
        finish_run(con, run_id, {}, status="failed", error=repr(exc))
        raise
    slack_sent = False
    if notify and not needs_human and d.bucket in HOT_BUCKETS:
        account = crm.get("account", sender["account_id"]) if sender.get("account_id") else None
        text, blocks = slack.hot_reply_blocks(bucket=d.bucket, contact=sender, account=account, reply_text=reply.body,
                                              confidence=d.confidence, run_id=run_id)
        slack_sent = slack.post(text, blocks, settings)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)
    con.execute(
        """INSERT INTO reply_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, now())""",
        [reply.event_id, run_id, reply.source, reply.from_email, sender["contact_id"], reply.received_at, reply.subject,
         reply.body, d.bucket, d.confidence, json.dumps(d.probabilities), d.return_date, d.referral_email,
         d.referral_name, json.dumps(actions, default=str), needs_human, d.classifier, total_ms],
    )
    result = {
        "event_id": reply.event_id, "run_id": run_id, "contact_id": sender["contact_id"], "decision": d.as_dict(),
        "actions": actions, "needs_human": needs_human, "slack_sent": slack_sent, "total_ms": total_ms,
        "changes": acrm.change_count,
    }
    finish_run(con, run_id, {k: v for k, v in result.items() if k != "decision"} | {"bucket": d.bucket})
    return result
