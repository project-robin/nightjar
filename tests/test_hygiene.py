from __future__ import annotations

from crm_hygiene.db import rows
from crm_hygiene.hygiene import normalize as N
from crm_hygiene.hygiene.dedupe import find_duplicates, merge_plan, score_pair
from crm_hygiene.hygiene.persona import map_title_rules, map_titles_with_drex
from tests.conftest import FakeDrex


# -- normalizers --------------------------------------------------------------------
def test_email_and_identity():
    assert N.normalize_email("  Ada.Lovelace@ACME.com ") == "ada.lovelace@acme.com"
    assert N.email_identity("ada+webinar@acme.com") == "ada@acme.com"
    assert N.email_identity("a.d.a@googlemail.com") == N.email_identity("ada@gmail.com")
    assert N.email_identity("a.da@acme.com") != N.email_identity("ada@acme.com")  # dots only ignored for Gmail


def test_phone_e164_and_never_invent():
    for raw in ("(415) 555-0132", "415.555.0132", "+1 415 555 0132", "14155550132"):
        assert N.normalize_phone(raw) in ("+14155550132",)
    assert N.normalize_phone("ext 12") == "ext 12"  # unparseable: keep, don't guess
    # A US-format number on a German contact must not become +49...
    assert N.normalize_phone("(415) 478-6780", default_region="DE") in ("+14154786780", "(415) 478-6780")
    assert not N.normalize_phone("(415) 478-6780", default_region="DE").startswith("+49")
    assert N.normalize_phone("030 1234567", default_region="DE") == "+49301234567"
    assert N.normalize_phone("020 7946 0958", default_region="GB") == "+442079460958"


def test_names_states_countries():
    assert N.normalize_name("  mcDONALD") == "McDonald"
    assert N.normalize_name("o'brien") == "O'Brien"
    assert N.normalize_name("JEAN-LUC") == "Jean-Luc"
    assert N.normalize_name("van der Berg") == "Van der Berg"
    assert N.normalize_state("Calif.") == "CA" and N.normalize_state("new york") == "NY"
    assert N.normalize_country("U.S.") == "US" and N.normalize_country("United Kingdom") == "GB"


def test_domains():
    assert N.normalize_domain("https://www.Acme.com/about") == "acme.com"
    assert N.root_domain("mail.eu.acme.com") == "acme.com"
    assert N.root_domain("sales.acme.co.uk") == "acme.co.uk"
    assert N.company_key("ACME, Inc.") == N.company_key("Acme LLC") == "acme"


# -- persona ----------------------------------------------------------------------------
def test_persona_rules():
    assert (map_title_rules("VP of Revenue Operations").persona, map_title_rules("VP of Revenue Operations").seniority) == ("revops", "vp")
    assert map_title_rules("Founder & CEO").persona == "executive"
    assert map_title_rules("Senior Software Engineer").seniority == "ic"
    assert map_title_rules("Revenue Wizard").persona is None


def test_persona_model_fallback_respects_escape_hatch():
    drex = FakeDrex({"p0": "sales", "s0": "ic", "p1": "none", "s1": "ic"})
    out = map_titles_with_drex(["Revenue Wizard", "asdf"], drex)
    assert out["Revenue Wizard"].persona == "sales" and out["Revenue Wizard"].method == "drex"
    assert out["asdf"].persona is None


# -- dedupe -------------------------------------------------------------------------------
def c(cid, first, last, email, phone=None, account=None, **kw):
    return {"contact_id": cid, "first_name": first, "last_name": last, "email": email, "phone": phone,
            "account_id": account, **kw}


def test_nickname_same_company_merges():
    assert score_pair(c("1", "Robert", "Weber", "robert@acme.com", account="a"),
                      c("2", "Bob", "Weber", "bob.weber@acme.com", account="a")).score >= 92


def test_same_name_different_companies_never_merges():
    s = score_pair(c("1", "Priya", "Sharma", "priya@acme.com"), c("2", "Priya", "Sharma", "psharma@globex.io"))
    assert s.score < 70


def test_shared_mailbox_with_different_person_goes_to_gray_zone():
    s = score_pair(c("1", "James", "Lopez", "james@lynx.com"), c("2", "James", "Schmidt", "james@lynx.com"))
    assert 70 <= s.score < 92


def test_personal_and_work_email_with_same_phone_merges():
    s = score_pair(c("1", "Karen", "Gupta", "kgupta@granite.com", "+16469898039", "a"),
                   c("2", "Karen", "Gupta", "kgupta80@gmail.com", "+16469898039"))
    assert s.score >= 92


def test_gray_zone_goes_to_model_then_queue():
    contacts = [c("1", "Jen", "Patel", "jpatel16@outlook.com"), c("2", "Jennifer", "Patel", "jenniferp@lumen.com", account="a")]
    merges, review = find_duplicates(contacts, drex=None)
    assert not merges and len(review) == 1
    merges, review = find_duplicates(contacts, drex=FakeDrex({"q0": 0.97}))
    assert len(merges) == 1 and not review
    merges, review = find_duplicates(contacts, drex=FakeDrex({"q0": 0.5}))
    assert not merges and len(review) == 1


def test_merge_plan_fills_survivor_gaps():
    a = c("1", "Ada", "Lovelace", "ada@acme.com", None, "acct", title="CTO", state="CA", country="US", persona="engineering")
    b = c("2", "Ada", "Lovelace", "ada.l@gmail.com", "+14155550132")
    survivor, fill, losers = merge_plan([a, b])
    assert survivor == "1" and losers == ["2"] and fill["phone"] == "+14155550132"


# -- L2A SQL --------------------------------------------------------------------------------
def test_l2a_sql_matches_subdomains_and_sister_tlds(con, crm):
    crm.create("account", {"account_id": "a1", "name": "Acme", "domain": "acme.com", "is_deleted": False})
    crm.create("account", {"account_id": "a2", "name": "Globex", "domain": "globex.io", "is_deleted": False})
    for cid, email in [("c1", "x@mail.acme.com"), ("c2", "y@acme.co.uk"), ("c3", "z@gmail.com"),
                       ("c4", "w@unknown.dev"), ("c5", "v@eu.globex.io")]:
        crm.create("contact", {"contact_id": cid, "email": email, "is_deleted": False})
    got = {r["contact_id"]: (r["match_type"], r["matched_account_id"]) for r in rows(con, "SELECT * FROM v_l2a_candidates")}
    assert got["c1"] == ("exact_root", "a1")
    assert got["c2"] == ("brand_label", "a1")
    assert got["c3"] == ("free_email", None)
    assert got["c4"] == ("no_match", None)
    assert got["c5"] == ("exact_root", "a2")


def test_nightly_improves_health_without_wrong_merges(seeded, crm):
    from crm_hygiene.hygiene.nightly import run_nightly

    s = run_nightly(seeded, crm, drex=None)
    assert s["health_after"]["health_score"] > s["health_before"]["health_score"] + 30
    wrong = rows(seeded, """SELECT count(*) n FROM crm_contacts c JOIN seed_truth t USING (contact_id)
        JOIN seed_truth s ON s.contact_id = c.merged_into WHERE t.person_key <> s.person_key""")[0]["n"]
    assert wrong == 0
