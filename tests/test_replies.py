from __future__ import annotations

from datetime import date, datetime

import pytest

from crm_hygiene.audit import rollback
from crm_hygiene.db import one, rows
from crm_hygiene.replies.candidates import find_dates, find_emails, find_names, next_business_day, resolve_date
from crm_hygiene.replies.classify import classify_with_drex, classify_with_rules
from crm_hygiene.replies.router import process_reply
from crm_hygiene.replies.webhooks import InboundReply, normalize_payload
from tests.conftest import FakeDrex

THU = datetime(2026, 12, 3, 10)


@pytest.mark.parametrize("span,want", [
    ("Dec 18", date(2026, 12, 18)),
    ("Monday, Dec 14", date(2026, 12, 14)),
    ("January 5th, 2027", date(2027, 1, 5)),
    ("the 15th of December", date(2026, 12, 15)),
    ("12/14", date(2026, 12, 14)),
    ("2026-12-21", date(2026, 12, 21)),
    ("Monday", date(2026, 12, 7)),
    ("next week", date(2026, 12, 7)),
    ("tomorrow", date(2026, 12, 4)),
    ("after the holidays", date(2027, 1, 4)),
    ("Q2", date(2027, 4, 1)),
    ("next quarter", date(2027, 1, 1)),
    ("mid-June", date(2027, 6, 15)),
    ("in March", date(2027, 3, 1)),
    ("after January", date(2027, 2, 1)),
    ("Jan 4", date(2027, 1, 4)),  # no year, already past -> next year
])
def test_resolve_date(span, want):
    assert span.lower() in " ".join(find_dates(f"I'll be back {span}.")).lower() or span in ("Monday, Dec 14",)
    assert resolve_date(span, THU) == want


def test_next_business_day_skips_weekend():
    assert next_business_day(date(2026, 12, 18)) == date(2026, 12, 21)  # Fri -> Mon


def test_candidate_finders():
    text = "Out until Dec 18. Contact Sarah Chen (sarah.chen@acme.com) or support@acme.com."
    assert find_emails(text, exclude={"tom@acme.com"}) == ["sarah.chen@acme.com", "support@acme.com"]
    assert "Sarah Chen" in find_names(text, ["sarah.chen@acme.com"])


def test_model_can_only_pick_found_spans():
    drex = FakeDrex({"bucket": "ooo", "return_date": "first", "referral_email": "first", "referral_name": "first"})
    d = classify_with_drex(body="OOO until Dec 18, ping Sarah at sarah.chen@acme.com", subject="OOO",
                           sender_email="tom@acme.com", sender_name="Tom", received_at=THU, drex=drex)
    q = drex.calls[0]["questions"]
    assert set(q["return_date"]["criteria"]) == {"Dec 18", "none"}
    assert d.return_date == date(2026, 12, 18) and d.referral_email == "sarah.chen@acme.com"
    assert d.referral_name == "Sarah Chen"  # first name picked, completed from the email


def test_shared_inbox_is_never_a_referral():
    drex = FakeDrex({"bucket": "ooo", "referral_email": "first"})
    d = classify_with_drex(body="Away until Monday. Urgent: support@acme.com", subject="OOO", sender_email="tom@acme.com",
                           sender_name="Tom", received_at=THU, drex=drex)
    assert d.referral_email is None and d.shared_inbox == "support@acme.com"


def test_rules_fallback_shape():
    d = classify_with_rules(body="Please remove me from your list", subject="Re:", sender_email="x@y.com", received_at=THU)
    assert d.bucket == "unsubscribe" and d.classifier == "rules"


# -- webhooks ---------------------------------------------------------------------------------
def test_normalize_smartlead_instantly_gmail():
    sl = normalize_payload({"event_type": "EMAIL_REPLY", "sl_lead_email": "A@x.com", "subject": "Re: hi",
                            "reply_message": {"text": "yes", "time": "2026-12-03T10:00:00Z"}})
    assert (sl.source, sl.from_email, sl.body) == ("smartlead", "a@x.com", "yes")
    it = normalize_payload({"event_type": "reply_received", "lead_email": "b@x.com", "reply_html": "<p>sure</p>",
                            "timestamp": "2026-12-03T10:00:00Z", "firstName": "B"})
    assert (it.source, it.body, it.from_name) == ("instantly", "sure", "B")
    gm = normalize_payload({"payload": {"headers": [{"name": "From", "value": "Cee <c@x.com>"},
                                                    {"name": "Subject", "value": "Re"}]},
                            "snippet": "ok", "internalDate": "1764756000000", "threadId": "t1"})
    assert (gm.source, gm.from_email, gm.from_name) == ("gmail", "c@x.com", "Cee")
    with pytest.raises(ValueError):
        normalize_payload({"from": "", "body": ""})


# -- router (end to end on the sandbox) ----------------------------------------------------
def _setup(crm):
    crm.create("account", {"account_id": "acme", "name": "Acme", "domain": "acme.com", "is_deleted": False})
    crm.create("contact", {"contact_id": "tom", "first_name": "Tom", "last_name": "Baker", "email": "tom@acme.com",
                           "account_id": "acme", "lead_status": "contacted", "is_deleted": False, "do_not_contact": False})
    crm.create("task", {"task_id": "t_old", "contact_id": "tom", "subject": "Follow up", "status": "open", "is_deleted": False})


def _reply(body, eid="e1", sender="tom@acme.com"):
    return InboundReply(source="test", from_email=sender, from_name="Tom Baker", subject="Re:", body=body,
                        received_at=THU, event_id=eid)


def test_ooo_with_referral_creates_contact_and_schedules_followup(con, crm):
    _setup(crm)
    drex = FakeDrex({"bucket": "ooo", "return_date": "first", "referral_email": "first", "referral_name": "first"})
    res = process_reply(con, crm, _reply("Out until Dec 18. Urgent: Sarah Chen, sarah.chen@acme.com"), drex=drex, notify=False)
    sarah = crm.find_contact_by_email("sarah.chen@acme.com")
    assert sarah["account_id"] == "acme" and sarah["referred_by"] == "tom" and sarah["first_name"] == "Sarah"
    fu = one(con, "SELECT due_date FROM crm_tasks WHERE contact_id = 'tom' AND subject LIKE 'Follow up after%'")
    assert fu["due_date"] == date(2026, 12, 21)  # Dec 18 is a Friday -> Monday
    assert one(con, "SELECT due_date FROM crm_tasks WHERE contact_id = ?", [sarah["contact_id"]])["due_date"] == THU.date()
    assert crm.get("contact", "tom")["lead_status"] == "ooo"

    rep = rollback(con, crm, res["run_id"])  # undo the whole reply
    assert not rep.conflicts
    assert crm.find_contact_by_email("sarah.chen@acme.com") is None
    assert crm.get("contact", "tom")["lead_status"] == "contacted"


def test_unsubscribe_sets_dnc_and_cancels_tasks(con, crm):
    _setup(crm)
    process_reply(con, crm, _reply("stop emailing me"), drex=FakeDrex({"bucket": "unsubscribe"}), notify=False)
    tom = crm.get("contact", "tom")
    assert tom["do_not_contact"] is True and tom["lead_status"] == "unsubscribed"
    assert crm.get("task", "t_old")["status"] == "cancelled"


def test_low_confidence_goes_to_human_without_status_change(con, crm):
    _setup(crm)
    res = process_reply(con, crm, _reply("hmm"), drex=FakeDrex({"bucket": "interested"}, confidence=0.3), notify=False)
    assert res["needs_human"] is True
    assert crm.get("contact", "tom")["lead_status"] == "contacted"
    assert one(con, "SELECT subject FROM crm_tasks WHERE subject LIKE 'Triage%'")


def test_webhook_retry_is_idempotent(con, crm):
    _setup(crm)
    drex = FakeDrex({"bucket": "interested"})
    process_reply(con, crm, _reply("tell me more"), drex=drex, notify=False)
    again = process_reply(con, crm, _reply("tell me more"), drex=drex, notify=False)
    assert again["duplicate"] is True
    assert one(con, "SELECT count(*) n FROM crm_tasks WHERE subject LIKE 'Reply to interested%'")["n"] == 1


def test_unknown_sender_is_created_on_matching_account(con, crm):
    _setup(crm)
    process_reply(con, crm, _reply("pricing?", sender="new.person@mail.acme.com"), drex=FakeDrex({"bucket": "interested"}), notify=False)
    new = crm.find_contact_by_email("new.person@mail.acme.com")
    assert new["account_id"] == "acme" and new["lead_status"] == "interested"


def test_reply_events_are_recorded(con, crm):
    _setup(crm)
    process_reply(con, crm, _reply("let's meet Tuesday"), drex=FakeDrex({"bucket": "meeting_requested"}), notify=False)
    ev = rows(con, "SELECT bucket, classifier, needs_human FROM reply_events")[0]
    assert ev == {"bucket": "meeting_requested", "classifier": "drex", "needs_human": False}
