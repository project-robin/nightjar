"""Normalize inbound reply webhooks from different senders into one shape.

Payload shapes are modeled on the public docs of each tool (simplified);
anything else falls through to the generic shape.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import Any

from pydantic import BaseModel


class InboundReply(BaseModel):
    source: str
    from_email: str
    from_name: str | None = None
    subject: str = ""
    body: str
    received_at: datetime
    thread_id: str | None = None
    event_id: str


def _html_to_text(html: str) -> str:
    t = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", html)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _ts(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, int | float):
        return datetime.fromtimestamp(v / (1000 if v > 1e11 else 1), UTC).replace(tzinfo=None)
    if isinstance(v, str) and v:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)
    return datetime.now(UTC).replace(tzinfo=None)


def _event_id(source: str, email: str, body: str, ts: datetime) -> str:
    return hashlib.sha256(f"{source}|{email.lower()}|{ts.isoformat()}|{body[:500]}".encode()).hexdigest()[:20]


def normalize_payload(payload: dict[str, Any], source_hint: str | None = None) -> InboundReply:
    src = (source_hint or "").lower()
    if src == "smartlead" or payload.get("event_type") == "EMAIL_REPLY":
        msg = payload.get("reply_message") or {}
        body = msg.get("text") or _html_to_text(msg.get("html") or "")
        email = payload.get("sl_lead_email") or payload.get("to_email") or ""
        name = payload.get("to_name")
        subject = payload.get("subject") or ""
        ts = _ts(msg.get("time") or payload.get("event_timestamp"))
        source = "smartlead"
        thread = str(payload.get("campaign_id") or "") or None
    elif src == "instantly" or payload.get("event_type") == "reply_received":
        body = payload.get("reply_text") or _html_to_text(payload.get("reply_html") or "")
        email = payload.get("lead_email") or payload.get("email") or ""
        name = " ".join(x for x in (payload.get("firstName"), payload.get("lastName")) if x) or None
        subject = payload.get("reply_subject") or ""
        ts = _ts(payload.get("timestamp"))
        source = "instantly"
        thread = payload.get("campaign_id")
    elif src == "gmail" or "payload" in payload and "headers" in (payload.get("payload") or {}):
        headers = {h["name"].lower(): h["value"] for h in payload["payload"]["headers"]}
        name, email = parseaddr(headers.get("from", ""))
        subject = headers.get("subject", "")
        body = payload.get("snippet_full") or payload.get("snippet") or ""
        ts = _ts(int(payload["internalDate"]) if payload.get("internalDate") else None)
        source = "gmail"
        thread = payload.get("threadId")
    else:
        raw_from = payload.get("from") or payload.get("from_email") or ""
        name, email = parseaddr(raw_from) if "<" in raw_from else (payload.get("from_name"), raw_from)
        subject = payload.get("subject") or ""
        body = payload.get("body") or payload.get("text") or _html_to_text(payload.get("html") or "")
        ts = _ts(payload.get("received_at"))
        source = payload.get("source") or "generic"
        thread = payload.get("thread_id")
    email = (email or "").strip().lower()
    if not email or not body:
        raise ValueError("reply payload needs a sender email and a body")
    return InboundReply(
        source=source, from_email=email, from_name=name or None, subject=subject, body=body,
        received_at=ts, thread_id=thread, event_id=_event_id(source, email, body, ts),
    )
