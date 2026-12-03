"""The nightly hygiene job.

Order matters: normalize first (so matching sees clean values), then map
personas, merge duplicate accounts, attach orphans to accounts (L2A), and
only then dedupe contacts, so company signals and survivor fills are as
good as they can be. Every write goes through `AuditedCRM`, so the whole
run can be undone with `crmops rollback <run_id>`.
"""

from __future__ import annotations

import logging
import time
from collections import Counter, defaultdict
from typing import Any

import duckdb

from crm_hygiene.audit import AuditedCRM, finish_run, start_run
from crm_hygiene.config import Settings, get_settings
from crm_hygiene.crm.base import CRM
from crm_hygiene.db import one, rows
from crm_hygiene.drex import DrexClient
from crm_hygiene.hygiene import normalize as N
from crm_hygiene.hygiene.dedupe import clusters, find_duplicates, merge_plan
from crm_hygiene.hygiene.persona import map_title_rules, map_titles_with_drex

log = logging.getLogger(__name__)


def health(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    return one(con, "SELECT * FROM v_crm_health") or {}


# -- steps ----------------------------------------------------------------------
def step_normalize(acrm: AuditedCRM) -> Counter:
    stats: Counter = Counter()
    for c in acrm.list_objects("contact"):
        country = N.normalize_country(c.get("country"))
        region = country if country and len(country) == 2 else "US"
        target = {
            "email": N.normalize_email(c.get("email")),
            "phone": N.normalize_phone(c.get("phone"), default_region=region),
            "first_name": N.normalize_name(c.get("first_name")),
            "last_name": N.normalize_name(c.get("last_name")),
            "title": N.normalize_title(c.get("title")),
            "state": N.normalize_state(c.get("state")),
            "country": N.normalize_country(c.get("country")),
        }
        changed = acrm.update("contact", c["contact_id"], target, reason="normalize")
        if changed:
            stats["contacts_normalized"] += 1
            stats["contact_fields_normalized"] += changed
    for a in acrm.list_objects("account"):
        changed = acrm.update(
            "account", a["account_id"],
            {"domain": N.normalize_domain(a.get("domain")), "country": N.normalize_country(a.get("country"))},
            reason="normalize",
        )
        stats["accounts_normalized"] += 1 if changed else 0
    return stats


def step_persona(acrm: AuditedCRM, drex: DrexClient | None) -> Counter:
    stats: Counter = Counter()
    pending: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in acrm.list_objects("contact"):
        if c.get("persona") and c.get("seniority"):
            continue
        res = map_title_rules(c.get("title"))
        if c.get("persona"):
            if res.seniority:
                acrm.update("contact", c["contact_id"], {"seniority": res.seniority}, reason="persona:seniority")
            continue
        if res.persona:
            acrm.update("contact", c["contact_id"], {"persona": res.persona, "seniority": res.seniority}, reason="persona:rules")
            stats["persona_rules"] += 1
        elif c.get("title"):
            pending[c["title"]].append(c)
    if pending and drex is not None:
        mapped = map_titles_with_drex(list(pending), drex)
        for title, contacts in pending.items():
            r = mapped.get(title)
            for c in contacts:
                if r and r.persona:
                    acrm.update("contact", c["contact_id"], {"persona": r.persona, "seniority": r.seniority}, reason="persona:drex")
                    stats["persona_drex"] += 1
                else:
                    stats["persona_unmapped"] += 1
    else:
        stats["persona_unmapped"] += sum(len(v) for v in pending.values())
    return stats


def step_account_dedupe(acrm: AuditedCRM) -> Counter:
    """Merge accounts that share a root domain or a normalized company name."""
    stats: Counter = Counter()
    accounts = acrm.list_objects("account")
    contacts = acrm.list_objects("contact")
    n_contacts = Counter(c.get("account_id") for c in contacts)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    parent: dict[str, str] = {a["account_id"]: a["account_id"] for a in accounts}

    def find(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    keyed: dict[str, str] = {}
    for a in accounts:
        for key in (f"d:{N.root_domain(a.get('domain'))}" if a.get("domain") else None, f"n:{N.company_key(a.get('name'))}"):
            if not key or key.endswith(":None"):
                continue
            if key in keyed:
                ra, rb = find(keyed[key]), find(a["account_id"])
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
            else:
                keyed[key] = a["account_id"]
    for a in accounts:
        groups[find(a["account_id"])].append(a)

    for members in groups.values():
        if len(members) < 2:
            continue
        survivor = max(members, key=lambda a: (n_contacts[a["account_id"]], bool(a.get("domain")), bool(a.get("industry")), -len(a["account_id"])))
        for lo in members:
            if lo is survivor:
                continue
            fill = {f: lo[f] for f in ("domain", "industry", "employee_count") if not survivor.get(f) and lo.get(f)}
            if fill:
                acrm.update("account", survivor["account_id"], fill, reason="account_dedupe:fill")
                survivor.update(fill)
            acrm.update("account", lo["account_id"], {"merged_into": survivor["account_id"]}, reason="account_dedupe:merge")
            stats["accounts_merged"] += 1
            for c in contacts:
                if c.get("account_id") == lo["account_id"]:
                    acrm.update("contact", c["contact_id"], {"account_id": survivor["account_id"]}, reason="account_dedupe:repoint")
                    stats["contacts_repointed"] += 1
    return stats


def step_l2a(acrm: AuditedCRM, con: duckdb.DuckDBPyConnection) -> Counter:
    stats: Counter = Counter()
    for r in rows(con, "SELECT * FROM v_l2a_candidates"):
        stats[f"l2a_{r['match_type']}"] += 1
        if r["matched_account_id"]:
            cur = acrm.get("contact", r["contact_id"])
            if cur and not cur.get("account_id"):
                acrm.update("contact", r["contact_id"], {"account_id": r["matched_account_id"]}, reason=f"l2a:{r['match_type']}")
                stats["l2a_attached"] += 1
    return stats


def step_contact_dedupe(
    acrm: AuditedCRM, con: duckdb.DuckDBPyConnection, settings: Settings, drex: DrexClient | None
) -> Counter:
    stats: Counter = Counter()
    contacts = acrm.list_objects("contact")
    by_id = {c["contact_id"]: c for c in contacts}
    merges, review = find_duplicates(
        contacts,
        auto_score=settings.dedupe_auto_merge_score,
        review_score=settings.dedupe_review_score,
        drex=drex,
        drex_merge_prob=settings.dedupe_drex_merge_prob,
    )
    stats["dupe_pairs_auto"] = sum(1 for p in merges if p.model_prob is None)
    stats["dupe_pairs_drex"] = sum(1 for p in merges if p.model_prob is not None)
    stats["dupe_pairs_review"] = len(review)

    tasks_by_contact: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in acrm.list_objects("task"):
        if t.get("status") == "open":
            tasks_by_contact[t["contact_id"]].append(t)

    for group in clusters(merges):
        survivor_id, fill, losers = merge_plan([by_id[g] for g in group])
        if fill:
            acrm.update("contact", survivor_id, fill, reason="dedupe:fill")
        for lo in losers:
            acrm.update("contact", lo, {"merged_into": survivor_id}, reason="dedupe:merge")
            stats["contacts_merged"] += 1
            for t in tasks_by_contact.get(lo, []):
                acrm.update("task", t["task_id"], {"contact_id": survivor_id}, reason="dedupe:repoint_task")
                stats["tasks_repointed"] += 1
        stats["dupe_clusters"] += 1

    if not acrm.dry_run:
        for p in review:
            con.execute(
                "INSERT INTO merge_review_queue VALUES (?, ?, ?, ?, ?, ?, now())",
                [acrm.run_id, p.a, p.b, p.score, p.model_prob, f"signals={p.signals}"],
            )
    return stats


# -- orchestration --------------------------------------------------------------
def run_nightly(
    con: duckdb.DuckDBPyConnection,
    crm: CRM,
    *,
    drex: DrexClient | None = None,
    dry_run: bool = False,
    settings: Settings | None = None,
) -> dict[str, Any]:
    settings = settings or get_settings()
    t0 = time.perf_counter()
    run_id = start_run(con, "nightly", crm.provider, dry_run=dry_run)
    acrm = AuditedCRM(crm, con, run_id, dry_run=dry_run)
    if crm.provider != "local":
        # A live CRM is snapshotted into the warehouse so the SQL (L2A, health) can read it.
        from crm_hygiene.crm.hubspot import mirror_to_warehouse

        mirror_to_warehouse(crm, con)
    before = health(con)
    stats: Counter = Counter()
    # Local sandbox: one transaction, so a crash leaves the CRM untouched. A remote
    # CRM cannot join it, so there the audit rows commit as they are written.
    atomic = crm.provider == "local"
    if atomic:
        con.begin()
    try:
        for name, fn in (
            ("normalize", lambda: step_normalize(acrm)),
            ("persona", lambda: step_persona(acrm, drex)),
            ("account_dedupe", lambda: step_account_dedupe(acrm)),
            ("l2a", lambda: step_l2a(acrm, con)),
            ("contact_dedupe", lambda: step_contact_dedupe(acrm, con, settings, drex)),
        ):
            ts = time.perf_counter()
            stats.update(fn())
            stats[f"ms_{name}"] = round((time.perf_counter() - ts) * 1000)
        if atomic:
            con.commit()
    except Exception as exc:
        if atomic:
            con.rollback()
        finish_run(con, run_id, {"stats": dict(stats), "changes": acrm.change_count}, status="failed", error=repr(exc))
        raise
    if crm.provider != "local" and not dry_run:
        from crm_hygiene.crm.hubspot import mirror_to_warehouse

        mirror_to_warehouse(crm, con)
    after = health(con)
    summary = {
        "run_id": run_id,
        "dry_run": dry_run,
        "provider": crm.provider,
        "changes": acrm.change_count,
        "stats": dict(stats),
        "health_before": before,
        "health_after": after,
        "duration_s": round(time.perf_counter() - t0, 2),
        "drex": drex is not None and drex.available,
    }
    finish_run(con, run_id, summary)
    return summary
