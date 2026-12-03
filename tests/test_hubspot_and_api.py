from __future__ import annotations

import json
from datetime import date

import httpx
from fastapi.testclient import TestClient

from crm_hygiene.config import Settings
from crm_hygiene.crm.hubspot import HubSpotCRM


def _hs(handler) -> HubSpotCRM:
    s = Settings(HUBSPOT_ACCESS_TOKEN="pat-test")
    return HubSpotCRM(s, transport=httpx.MockTransport(handler), min_interval_s=0)


def test_hubspot_update_maps_fields_to_properties():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content or b"{}")))
        return httpx.Response(200, json={"id": "1", "properties": {}})

    _hs(handler).update("contact", "1", {"title": "CTO", "lifecycle_stage": "sql", "do_not_contact": True, "merged_into": None})
    method, path, body = seen[0]
    assert (method, path) == ("PATCH", "/crm/v3/objects/contacts/1")
    assert body["properties"] == {"jobtitle": "CTO", "lifecyclestage": "salesqualifiedlead",
                                  "crmops_do_not_contact": "true", "crmops_merged_into": ""}
    assert seen[0] and all(r[0] != "POST" or "merge" not in r[1] for r in seen)  # never the native merge


def test_hubspot_task_create_associates_contact_and_maps_status():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(201, json={"id": "99"})

    tid = _hs(handler).create("task", {"contact_id": "7", "subject": "Follow up", "due_date": date(2026, 12, 21), "status": "cancelled"})
    body = seen[0]
    assert tid == "99"
    assert body["properties"]["hs_task_status"] == "DEFERRED"
    assert body["properties"]["hs_timestamp"].startswith("2026-12-21")
    assert body["associations"][0]["to"]["id"] == "7"


def test_hubspot_get_round_trips_values():
    def handler(req):
        return httpx.Response(200, json={"id": "5", "properties": {
            "firstname": "Ada", "lifecyclestage": "marketingqualifiedlead", "crmops_do_not_contact": "false"},
            "associations": {"companies": {"results": [{"id": "c9"}]}}})

    rec = _hs(handler).get("contact", "5")
    assert rec["first_name"] == "Ada" and rec["lifecycle_stage"] == "mql"
    assert rec["do_not_contact"] is False and rec["account_id"] == "c9" and rec["merged_into"] is None


def test_hubspot_retries_on_429():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(404)

    assert _hs(handler).get("contact", "1") is None and calls["n"] == 2


def test_api_webhook_health_and_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("DUCKDB_PATH", str(tmp_path / "t.duckdb"))
    monkeypatch.setenv("NACE_API_KEY", "")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "")
    from crm_hygiene import api, config

    config.get_settings.cache_clear()
    client = TestClient(api.app)
    payload = {"event_type": "EMAIL_REPLY", "sl_lead_email": "ann@acme.com", "to_name": "Ann Lee", "subject": "Re: hi",
               "reply_message": {"text": "Please remove me from your list.", "time": "2026-12-03T10:00:00Z"}}
    r = client.post("/webhooks/reply/smartlead", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"]["bucket"] == "unsubscribe" and body["decision"]["classifier"] == "rules"
    assert client.get("/health").status_code == 200
    audit = client.get(f"/runs/{body['run_id']}/audit").json()
    assert any(a["field"] == "do_not_contact" or a["action"] == "create" for a in audit)
    rb = client.post(f"/runs/{body['run_id']}/rollback").json()
    assert rb["deleted"] >= 1 and not rb["conflicts"]
    assert client.post("/webhooks/reply/generic", json={"from": "", "body": ""}).status_code == 422
    config.get_settings.cache_clear()
