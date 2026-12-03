"""The reversible audit log is the product's core promise: test it hard."""

from __future__ import annotations

import pytest

from crm_hygiene.audit import AuditedCRM, rollback, start_run
from crm_hygiene.db import one, table_fingerprint
from crm_hygiene.hygiene.nightly import run_nightly


def _contact(crm, **kw):
    base = {"contact_id": "c1", "first_name": "Ada", "last_name": "Lovelace", "email": "ada@acme.com",
            "lead_status": "new", "do_not_contact": False, "is_deleted": False}
    return crm.create("contact", {**base, **kw})


def test_update_is_logged_and_rolled_back(con, crm):
    _contact(crm)
    run = start_run(con, "nightly", "local")
    a = AuditedCRM(crm, con, run)
    assert a.update("contact", "c1", {"email": "ADA@acme.com ", "title": "CTO"}, reason="t") == 2
    assert a.update("contact", "c1", {"title": "CTO"}, reason="t") == 0  # no-op not logged
    assert one(con, "SELECT count(*) n FROM crm_audit_log WHERE run_id = ?", [run])["n"] == 2

    rep = rollback(con, crm, run)
    assert rep.restored == 2 and not rep.conflicts
    rec = crm.get("contact", "c1")
    assert rec["email"] == "ada@acme.com" and rec["title"] is None
    assert one(con, "SELECT status FROM agent_runs WHERE run_id = ?", [run])["status"] == "rolled_back"


def test_conflict_is_not_clobbered_unless_forced(con, crm):
    _contact(crm)
    run = start_run(con, "nightly", "local")
    AuditedCRM(crm, con, run).update("contact", "c1", {"lead_status": "nurture"}, reason="t")
    crm.update("contact", "c1", {"lead_status": "customer"})  # a human edits it afterwards

    rep = rollback(con, crm, run)
    assert rep.restored == 0 and len(rep.conflicts) == 1
    assert crm.get("contact", "c1")["lead_status"] == "customer"

    rep = rollback(con, crm, run, force=True)
    assert rep.restored == 1
    assert crm.get("contact", "c1")["lead_status"] == "new"


def test_same_field_changed_twice_restores_original(con, crm):
    _contact(crm)
    run = start_run(con, "nightly", "local")
    a = AuditedCRM(crm, con, run)
    a.update("contact", "c1", {"title": "VP"}, reason="t")
    a.update("contact", "c1", {"title": "SVP"}, reason="t")
    rollback(con, crm, run)
    assert crm.get("contact", "c1")["title"] is None


def test_created_records_are_removed(con, crm):
    run = start_run(con, "reply", "local")
    cid = AuditedCRM(crm, con, run).create("contact", {"email": "new@x.com", "is_deleted": False}, reason="t")
    assert crm.get("contact", cid)
    assert rollback(con, crm, run).deleted == 1
    assert crm.get("contact", cid) is None


def test_write_that_never_landed_counts_as_already_reverted(con, crm):
    _contact(crm)
    run = start_run(con, "nightly", "local")
    a = AuditedCRM(crm, con, run)
    a.update("contact", "c1", {"title": "CTO"}, reason="t")
    crm.update("contact", "c1", {"title": None})  # simulate: CRM call failed after the log row
    rep = rollback(con, crm, run)
    assert rep.already_reverted == 1 and not rep.conflicts


def test_dry_run_writes_nothing_and_cannot_be_rolled_back(seeded, crm):
    before = table_fingerprint(seeded, "crm_contacts")
    s = run_nightly(seeded, crm, drex=None, dry_run=True)
    assert s["changes"] > 0
    assert table_fingerprint(seeded, "crm_contacts") == before
    with pytest.raises(ValueError):
        rollback(seeded, crm, s["run_id"])


def test_full_nightly_rollback_is_byte_identical(seeded, crm):
    fps = {t: table_fingerprint(seeded, t) for t in ("crm_contacts", "crm_accounts", "crm_tasks")}
    s = run_nightly(seeded, crm, drex=None)
    assert s["stats"]["contacts_merged"] > 0
    assert table_fingerprint(seeded, "crm_contacts") != fps["crm_contacts"]
    rep = rollback(seeded, crm, s["run_id"])
    assert not rep.conflicts and rep.restored == s["changes"]
    assert {t: table_fingerprint(seeded, t) for t in fps} == fps


def test_rollback_dry_run_changes_nothing(seeded, crm):
    s = run_nightly(seeded, crm, drex=None)
    after = table_fingerprint(seeded, "crm_contacts")
    rep = rollback(seeded, crm, s["run_id"], dry_run=True)
    assert rep.restored == s["changes"]
    assert table_fingerprint(seeded, "crm_contacts") == after


def test_failed_local_run_leaves_crm_untouched(seeded, crm, monkeypatch):
    from crm_hygiene.hygiene import nightly

    before = table_fingerprint(seeded, "crm_contacts")
    monkeypatch.setattr(nightly, "step_l2a", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        run_nightly(seeded, crm, drex=None)
    assert table_fingerprint(seeded, "crm_contacts") == before
    assert one(seeded, "SELECT status FROM agent_runs ORDER BY started_at DESC LIMIT 1")["status"] == "failed"
