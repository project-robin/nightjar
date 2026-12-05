"""HubSpot CRM adapter (CRM v3 objects API).

Maps the sandbox field names onto HubSpot properties. Agent-owned state lives
in custom `nightjar_*` properties (created by `ensure_properties`), so a merge
is a property write + association move that rollback can undo. HubSpot's
native merge endpoint is never called: it cannot be reversed.

Auth: a Private App token (`pat-...`) is used as-is; a developer Personal
Access Key is exchanged for a short-lived token. Required scopes:
crm.objects.contacts.read/write, crm.objects.companies.read/write,
crm.schemas.contacts.write (for ensure_properties), and tasks access.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from typing import Any

import httpx

from nightjar.config import Settings, get_settings
from nightjar.crm.base import ObjectType

API = "https://api.hubapi.com"

CONTACT_MAP = {
    "first_name": "firstname", "last_name": "lastname", "email": "email", "phone": "phone", "title": "jobtitle",
    "state": "state", "country": "country", "lifecycle_stage": "lifecyclestage",
    "persona": "nightjar_persona", "seniority": "nightjar_seniority", "lead_status": "nightjar_reply_status",
    "do_not_contact": "nightjar_do_not_contact", "referred_by": "nightjar_referred_by",
    "merged_into": "nightjar_merged_into", "is_deleted": "nightjar_is_deleted", "source": "nightjar_source",
    "last_activity_at": "nightjar_last_activity_at",
}
ACCOUNT_MAP = {
    "name": "name", "domain": "domain", "employee_count": "numberofemployees", "country": "country",
    "merged_into": "nightjar_merged_into", "is_deleted": "nightjar_is_deleted",
}
TASK_MAP = {"subject": "hs_task_subject", "body": "hs_task_body", "due_date": "hs_timestamp", "status": "hs_task_status"}
LIFECYCLE = {"lead": "lead", "mql": "marketingqualifiedlead", "sql": "salesqualifiedlead", "customer": "customer"}
TASK_STATUS = {"open": "NOT_STARTED", "done": "COMPLETED", "cancelled": "DEFERRED"}
OBJECT_PATH = {"contact": "contacts", "account": "companies", "task": "tasks"}
FIELD_MAPS = {"contact": CONTACT_MAP, "account": ACCOUNT_MAP, "task": TASK_MAP}
PK = {"contact": "contact_id", "account": "account_id", "task": "task_id"}

# HubSpot-defined association type ids
ASSOC_CONTACT_TO_COMPANY = 1
ASSOC_TASK_TO_CONTACT = 204

CUSTOM_CONTACT_PROPS = [
    ("nightjar_persona", "Persona (nightjar)", "string"), ("nightjar_seniority", "Seniority (nightjar)", "string"),
    ("nightjar_reply_status", "Reply status (nightjar)", "string"), ("nightjar_do_not_contact", "Do not contact (nightjar)", "bool"),
    ("nightjar_referred_by", "Referred by contact id (nightjar)", "string"), ("nightjar_merged_into", "Merged into (nightjar)", "string"),
    ("nightjar_is_deleted", "Soft-deleted (nightjar)", "bool"), ("nightjar_source", "Source (nightjar)", "string"),
    ("nightjar_last_activity_at", "Last reply at (nightjar)", "datetime"),
]
CUSTOM_COMPANY_PROPS = [
    ("nightjar_merged_into", "Merged into (nightjar)", "string"), ("nightjar_is_deleted", "Soft-deleted (nightjar)", "bool"),
]


def _to_hs(field: str, value: Any) -> Any:
    if value is None:
        return ""
    if field == "lifecycle_stage":
        return LIFECYCLE.get(value, value)
    if field == "status":
        return TASK_STATUS.get(value, value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, 9, tzinfo=UTC).isoformat().replace("+00:00", "Z")
    return value


def _from_hs(field: str, value: Any) -> Any:
    if value in (None, ""):
        return False if field in ("is_deleted", "do_not_contact") else None
    if field == "lifecycle_stage":
        return {v: k for k, v in LIFECYCLE.items()}.get(value, value)
    if field == "status":
        return {v: k for k, v in TASK_STATUS.items()}.get(value, value)
    if field in ("is_deleted", "do_not_contact"):
        return str(value).lower() == "true"
    if field == "employee_count":
        return int(float(value))
    if field == "due_date":
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    if field == "last_activity_at":
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    return value


class HubSpotCRM:
    provider = "hubspot"

    def __init__(self, settings: Settings | None = None, transport: httpx.BaseTransport | None = None,
                 min_interval_s: float = 0.11) -> None:
        self.settings = settings or get_settings()
        self._http = httpx.Client(base_url=API, timeout=20, transport=transport)
        self._token: str | None = None
        self._token_exp = 0.0
        self._last_call = 0.0
        self._min_interval = min_interval_s  # private apps: 100 requests / 10 s

    # -- auth + transport -----------------------------------------------------------
    def _bearer(self) -> str:
        raw = self.settings.hubspot_access_token.strip()
        if not raw:
            raise RuntimeError("HUBSPOT_ACCESS_TOKEN is not set")
        if raw.startswith("pat-"):
            return raw
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        r = self._http.post("/localdevauth/v1/auth/refresh", json={"encodedOAuthRefreshToken": raw})
        r.raise_for_status()
        data = r.json()
        self._token = data["oauthAccessToken"]
        self._token_exp = int(data.get("expiresAtMillis", 0)) / 1000 or time.time() + 900
        return self._token

    def _req(self, method: str, path: str, **kw: Any) -> httpx.Response:
        for attempt in range(5):
            wait = self._min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()
            r = self._http.request(method, path, headers={"Authorization": f"Bearer {self._bearer()}"}, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After", 0)) or min(8.0, 0.5 * 2**attempt))
                continue
            return r
        return r

    # -- mapping ----------------------------------------------------------------------
    def _props(self, object_type: ObjectType) -> list[str]:
        return list(FIELD_MAPS[object_type].values())

    def _record(self, object_type: ObjectType, obj: dict[str, Any]) -> dict[str, Any]:
        fmap = FIELD_MAPS[object_type]
        props = obj.get("properties") or {}
        rec: dict[str, Any] = {PK[object_type]: obj["id"]}
        for field, prop in fmap.items():
            rec[field] = _from_hs(field, props.get(prop))
        assoc = obj.get("associations") or {}
        if object_type == "contact":
            comps = (assoc.get("companies") or {}).get("results") or []
            rec["account_id"] = comps[0]["id"] if comps else None
        if object_type == "task":
            cons = (assoc.get("contacts") or {}).get("results") or []
            rec["contact_id"] = cons[0]["id"] if cons else None
        return rec

    def _assoc_params(self, object_type: ObjectType) -> dict[str, str]:
        return {"contact": {"associations": "companies"}, "task": {"associations": "contacts"}}.get(object_type, {})

    # -- CRM protocol ------------------------------------------------------------------
    def get(self, object_type: ObjectType, object_id: str) -> dict[str, Any] | None:
        r = self._req("GET", f"/crm/v3/objects/{OBJECT_PATH[object_type]}/{object_id}",
                      params={"properties": ",".join(self._props(object_type)), **self._assoc_params(object_type)})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return self._record(object_type, r.json())

    def _set_association(self, object_type: ObjectType, object_id: str, new_target: str | None) -> None:
        if object_type == "contact":
            to_type, type_id = "companies", ASSOC_CONTACT_TO_COMPANY
        else:
            to_type, type_id = "contacts", ASSOC_TASK_TO_CONTACT
        current = self.get(object_type, object_id) or {}
        old_target = current.get("account_id" if object_type == "contact" else "contact_id")
        base = f"/crm/v4/objects/{OBJECT_PATH[object_type]}/{object_id}/associations/{to_type}"
        if old_target and old_target != new_target:
            self._req("DELETE", f"{base}/{old_target}").raise_for_status()
        if new_target and new_target != old_target:
            self._req("PUT", f"{base}/{new_target}",
                      json=[{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": type_id}]).raise_for_status()

    def update(self, object_type: ObjectType, object_id: str, fields: dict[str, Any]) -> None:
        fmap = FIELD_MAPS[object_type]
        assoc_field = {"contact": "account_id", "task": "contact_id"}.get(object_type)
        props = {fmap[k]: _to_hs(k, v) for k, v in fields.items() if k in fmap}
        unknown = set(fields) - set(fmap) - {assoc_field}
        if unknown:
            raise ValueError(f"fields not mapped to HubSpot: {sorted(unknown)}")
        if props:
            self._req("PATCH", f"/crm/v3/objects/{OBJECT_PATH[object_type]}/{object_id}",
                      json={"properties": props}).raise_for_status()
        if assoc_field and assoc_field in fields:
            self._set_association(object_type, object_id, fields[assoc_field])

    def create(self, object_type: ObjectType, fields: dict[str, Any]) -> str:
        fmap = FIELD_MAPS[object_type]
        props = {fmap[k]: _to_hs(k, v) for k, v in fields.items() if k in fmap and v is not None}
        associations = []
        if object_type == "contact" and fields.get("account_id"):
            associations.append({"to": {"id": fields["account_id"]},
                                 "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": ASSOC_CONTACT_TO_COMPANY}]})
        if object_type == "task":
            props.setdefault("hs_timestamp", _to_hs("due_date", datetime.now(UTC)))
            if fields.get("contact_id"):
                associations.append({"to": {"id": fields["contact_id"]},
                                     "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": ASSOC_TASK_TO_CONTACT}]})
        body: dict[str, Any] = {"properties": props}
        if associations:
            body["associations"] = associations
        r = self._req("POST", f"/crm/v3/objects/{OBJECT_PATH[object_type]}", json=body)
        r.raise_for_status()
        return str(r.json()["id"])

    def delete_created(self, object_type: ObjectType, object_id: str) -> None:
        r = self._req("DELETE", f"/crm/v3/objects/{OBJECT_PATH[object_type]}/{object_id}")
        if r.status_code not in (204, 404):
            r.raise_for_status()

    def list_objects(self, object_type: ObjectType) -> list[dict[str, Any]]:
        out, after = [], None
        while True:
            params = {"limit": 100, "properties": ",".join(self._props(object_type)), **self._assoc_params(object_type)}
            if after:
                params["after"] = after
            r = self._req("GET", f"/crm/v3/objects/{OBJECT_PATH[object_type]}", params=params)
            r.raise_for_status()
            data = r.json()
            for obj in data.get("results", []):
                rec = self._record(object_type, obj)
                if not rec.get("merged_into") and not rec.get("is_deleted"):
                    out.append(rec)
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return out

    def find_contact_by_email(self, email: str) -> dict[str, Any] | None:
        r = self._req("POST", "/crm/v3/objects/contacts/search", json={
            "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email.strip().lower()}]}],
            "properties": self._props("contact"), "limit": 5,
        })
        r.raise_for_status()
        for obj in r.json().get("results", []):
            rec = self.get("contact", obj["id"])  # search results omit associations
            if rec and not rec.get("merged_into") and not rec.get("is_deleted"):
                return rec
        return None

    # -- setup --------------------------------------------------------------------------
    def ensure_properties(self) -> list[str]:
        """Create the nightjar property group and custom properties if missing."""
        created = []
        for obj, props in (("contacts", CUSTOM_CONTACT_PROPS), ("companies", CUSTOM_COMPANY_PROPS)):
            self._req("POST", f"/crm/v3/properties/{obj}/groups", json={"name": "nightjar", "label": "Nightjar"})
            existing = {p["name"] for p in self._req("GET", f"/crm/v3/properties/{obj}").json().get("results", [])}
            for name, label, kind in props:
                if name in existing:
                    continue
                spec = {"name": name, "label": label, "groupName": "nightjar"}
                if kind == "bool":
                    spec |= {"type": "enumeration", "fieldType": "booleancheckbox",
                             "options": [{"label": "Yes", "value": "true"}, {"label": "No", "value": "false"}]}
                elif kind == "datetime":
                    spec |= {"type": "datetime", "fieldType": "date"}
                else:
                    spec |= {"type": "string", "fieldType": "text"}
                r = self._req("POST", f"/crm/v3/properties/{obj}", json=spec)
                r.raise_for_status()
                created.append(f"{obj}.{name}")
        return created


def mirror_to_warehouse(crm: HubSpotCRM, con) -> dict[str, int]:
    """Snapshot live HubSpot records into the crm_* tables so the SQL (L2A, health) can run on them."""
    counts = {}
    for object_type, table in (("account", "crm_accounts"), ("contact", "crm_contacts"), ("task", "crm_tasks")):
        recs = crm.list_objects(object_type)
        con.execute(f"DELETE FROM {table}")
        cols = {r[0] for r in con.execute(f"DESCRIBE {table}").fetchall()}
        for rec in recs:
            row = {k: v for k, v in rec.items() if k in cols}
            con.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", list(row.values()))
        counts[table] = len(recs)
    return counts
