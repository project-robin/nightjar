"""Slack: hot-reply alerts and the nightly hygiene digest. Silent no-op when unconfigured."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from nightjar.config import Settings, get_settings

log = logging.getLogger(__name__)


def post(text: str, blocks: list[dict[str, Any]] | None = None, settings: Settings | None = None) -> bool:
    s = settings or get_settings()
    if not s.slack_ready:
        return False
    try:
        r = httpx.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {s.slack_bot_token}"},
            json={"channel": s.slack_channel_id, "text": text, **({"blocks": blocks} if blocks else {})},
            timeout=10,
        )
        ok = r.status_code == 200 and r.json().get("ok", False)
        if not ok:
            log.warning("slack post failed: %s", r.text[:200])
        return ok
    except httpx.HTTPError as exc:
        log.warning("slack post failed: %s", exc)
        return False


def hot_reply_blocks(*, bucket: str, contact: dict[str, Any], account: dict[str, Any] | None, reply_text: str,
                     confidence: float, run_id: str) -> tuple[str, list[dict[str, Any]]]:
    who = f"{contact.get('first_name') or ''} {contact.get('last_name') or ''}".strip() or contact.get("email")
    label = {"interested": "Interested", "meeting_requested": "Meeting requested"}.get(bucket, bucket)
    company = (account or {}).get("name") or "unknown account"
    text = f"Hot reply: {label} from {who} ({company})"
    snippet = reply_text.strip().replace("\n", " ")
    snippet = snippet[:280] + ("…" if len(snippet) > 280 else "")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🔥 {label}: {who}"}},
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Account*\n{company}"},
            {"type": "mrkdwn", "text": f"*Title*\n{contact.get('title') or '—'}"},
            {"type": "mrkdwn", "text": f"*Email*\n{contact.get('email')}"},
            {"type": "mrkdwn", "text": f"*Confidence*\n{confidence:.0%}"},
        ]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f">{snippet}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"run `{run_id}` · undo: `nightjar rollback {run_id}`"}]},
    ]
    return text, blocks


def digest_text(summary: dict[str, Any], reply_counts: dict[str, int] | None = None) -> str:
    st = summary.get("stats", {})
    hb, ha = summary.get("health_before", {}), summary.get("health_after", {})
    parts = [
        f"*Nightly CRM hygiene* · run `{summary.get('run_id')}`{' (dry run)' if summary.get('dry_run') else ''}",
        f"Health score {hb.get('health_score')} → *{ha.get('health_score')}*",
        f"• Merged {st.get('contacts_merged', 0)} duplicate contacts ({st.get('dupe_pairs_review', 0)} pairs sent to review)",
        f"• Merged {st.get('accounts_merged', 0)} duplicate accounts",
        f"• Normalized {st.get('contacts_normalized', 0)} contacts ({st.get('contact_fields_normalized', 0)} fields)",
        f"• Mapped {st.get('persona_rules', 0) + st.get('persona_drex', 0)} personas "
        f"({st.get('persona_drex', 0)} by model, {st.get('persona_unmapped', 0)} left unmapped)",
        f"• Attached {st.get('l2a_attached', 0)} orphaned contacts to accounts",
    ]
    if reply_counts:
        hot = reply_counts.get("interested", 0) + reply_counts.get("meeting_requested", 0)
        parts.append(f"• Replies triaged: {sum(reply_counts.values())} ({hot} hot)")
    if summary.get("dry_run"):
        parts.append(f"{summary.get('changes', 0)} field changes planned; nothing was written")
    else:
        parts.append(f"{summary.get('changes', 0)} field changes, all reversible: `nightjar rollback {summary.get('run_id')}`")
    return "\n".join(parts)
