"""crmops: command line for the hygiene agent.

    crmops seed                       # 1,000 messy records into the DuckDB CRM sandbox
    crmops health                     # current CRM health score
    crmops nightly --dry-run          # plan only: what would change, nothing written
    crmops nightly                    # run it (every write audited)
    crmops runs                       # recent runs
    crmops audit <run_id>             # field-level changes of a run
    crmops rollback <run_id> --dry-run
    crmops rollback <run_id>          # undo a run; conflicts are reported, not clobbered
    crmops reply --from a@b.com --text "Out until Dec 18, ask sarah@b.com"
    crmops review                     # gray-zone duplicate pairs waiting for a human
    crmops serve                      # webhook API on :8020
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from typing import Any

from crm_hygiene import slack
from crm_hygiene.audit import rollback
from crm_hygiene.config import get_settings
from crm_hygiene.crm.base import CRM
from crm_hygiene.crm.local import LocalCRM
from crm_hygiene.db import connect, rows
from crm_hygiene.drex import DrexClient


def get_crm(con) -> CRM:
    s = get_settings()
    if s.crm_provider == "hubspot":
        from crm_hygiene.crm.hubspot import HubSpotCRM

        return HubSpotCRM(s)
    return LocalCRM(con)


def get_drex(no_model: bool = False) -> DrexClient | None:
    if no_model:
        return None
    d = DrexClient()
    return d if d.available else None


def _table(data: list[dict[str, Any]], cols: list[str] | None = None) -> str:
    if not data:
        return "(none)"
    cols = cols or list(data[0])
    cells = [[("" if r.get(c) is None else str(r.get(c)))[:60] for c in cols] for r in data]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    line = "  ".join(c.ljust(w) for c, w in zip(cols, widths))
    sep = "  ".join("-" * w for w in widths)
    body = "\n".join("  ".join(v.ljust(w) for v, w in zip(row, widths)) for row in cells)
    return f"{line}\n{sep}\n{body}"


def _print_health(h: dict[str, Any]) -> None:
    print(f"health score      {h.get('health_score')}")
    for k in ("live_contacts", "duplicate_rate", "persona_mapped", "has_account", "email_clean", "phone_e164", "state_clean"):
        print(f"  {k:<16}{h.get(k)}")


def cmd_seed(args) -> None:
    from crm_hygiene.seed import seed

    con = connect()
    print(json.dumps(seed(con, seed=args.seed, n_records=args.records)))
    _print_health(rows(con, "SELECT * FROM v_crm_health")[0])


def cmd_health(args) -> None:
    con = connect()
    _print_health(rows(con, "SELECT * FROM v_crm_health")[0])


def cmd_nightly(args) -> None:
    from crm_hygiene.hygiene.nightly import run_nightly

    con = connect()
    crm = get_crm(con)
    drex = get_drex(args.no_model)
    summary = run_nightly(con, crm, drex=drex, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(summary, indent=2, default=str))
    else:
        print(slack.digest_text(summary).replace("*", "").replace("`", ""))
        print(f"\nmodel: {'drex' if drex else 'off (rules only)'} · {summary['duration_s']}s")
        if args.dry_run:
            print(f"dry run: nothing written. Review the plan with `crmops audit {summary['run_id']}`.")
    if args.slack and not args.dry_run:
        print("slack:", "sent" if slack.post(slack.digest_text(summary)) else "not sent (unconfigured or failed)")


def cmd_runs(args) -> None:
    con = connect()
    data = rows(con, "SELECT run_id, kind, status, dry_run, provider, started_at, "
                     "json_extract(stats, '$.changes') AS changes FROM agent_runs ORDER BY started_at DESC LIMIT ?", [args.limit])
    print(_table(data))


def cmd_audit(args) -> None:
    con = connect()
    data = rows(con, "SELECT seq, object_type, object_id, action, field, old_value, new_value, reason, rolled_back_at "
                     "FROM crm_audit_log WHERE run_id = ? ORDER BY seq LIMIT ?", [args.run_id, args.limit])
    total = rows(con, "SELECT reason, count(*) n FROM crm_audit_log WHERE run_id = ? GROUP BY 1 ORDER BY 2 DESC", [args.run_id])
    print(_table(total))
    print()
    print(_table(data))


def cmd_rollback(args) -> None:
    con = connect()
    crm = get_crm(con)
    rep = rollback(con, crm, args.run_id, force=args.force, dry_run=args.dry_run)
    d = rep.as_dict()
    verb, verb2 = ("would restore", "would remove") if args.dry_run else ("restored", "removed")
    print(f"{verb} {d['restored']} fields, {verb2} {d['deleted']} created records, "
          f"{d['already_reverted']} already reverted, {len(d['conflicts'])} conflicts")
    if d["conflicts"]:
        print("\nConflicts (edited after the run; left as-is, use --force to overwrite):")
        print(_table(d["conflicts"][:20]))
    if d["rollback_run_id"]:
        print(f"rollback run: {d['rollback_run_id']}")


def cmd_reply(args) -> None:
    from crm_hygiene.replies.router import process_reply
    from crm_hygiene.replies.webhooks import normalize_payload

    if args.file:
        payload = json.loads(open(args.file).read())
    else:
        payload = {"from": args.sender, "subject": args.subject or "Re:", "body": args.text,
                   "received_at": datetime.now(UTC).isoformat()}
    reply = normalize_payload(payload, args.source)
    con = connect()
    res = process_reply(con, get_crm(con), reply, drex=get_drex(args.no_model), notify=not args.no_slack)
    print(json.dumps(res, indent=2, default=str))


def cmd_review(args) -> None:
    con = connect()
    data = rows(con, """SELECT q.fuzzy_score, round(q.model_prob, 3) AS model_prob,
                a.first_name || ' ' || a.last_name || ' <' || a.email || '>' AS record_a,
                b.first_name || ' ' || b.last_name || ' <' || b.email || '>' AS record_b
            FROM merge_review_queue q JOIN crm_contacts a ON a.contact_id = q.contact_a
            JOIN crm_contacts b ON b.contact_id = q.contact_b ORDER BY q.created_at DESC LIMIT 50""")
    print(_table(data))


def cmd_hubspot(args) -> None:
    from crm_hygiene.crm.hubspot import HubSpotCRM

    hs = HubSpotCRM(get_settings())
    if args.action == "check":
        r = hs._req("POST", "/crm/v3/objects/contacts/search", json={"limit": 1})
        print(f"contacts search: HTTP {r.status_code}, total={r.json().get('total') if r.status_code == 200 else r.text[:200]}")
        r = hs._req("PATCH", "/crm/v3/objects/contacts/0", json={"properties": {}})
        print("write scope:", "missing (403)" if r.status_code == 403 else f"ok-ish (HTTP {r.status_code})")
    else:
        print("created:", hs.ensure_properties() or "nothing (already present)")


def cmd_serve(args) -> None:
    import uvicorn

    uvicorn.run("crm_hygiene.api:app", host=args.host, port=args.port, reload=False)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="crmops", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("seed", help="seed the sandbox with messy records")
    p.add_argument("--records", type=int, default=1000)
    p.add_argument("--seed", type=int, default=42)
    p.set_defaults(fn=cmd_seed)

    sub.add_parser("health", help="CRM health score").set_defaults(fn=cmd_health)

    p = sub.add_parser("nightly", help="run the hygiene job")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-model", action="store_true", help="rules only, no Drex calls")
    p.add_argument("--slack", action="store_true", help="post the digest to Slack")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_nightly)

    p = sub.add_parser("runs", help="recent runs")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(fn=cmd_runs)

    p = sub.add_parser("audit", help="changes made by a run")
    p.add_argument("run_id")
    p.add_argument("--limit", type=int, default=40)
    p.set_defaults(fn=cmd_audit)

    p = sub.add_parser("rollback", help="undo a run")
    p.add_argument("run_id")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="overwrite fields edited after the run")
    p.set_defaults(fn=cmd_rollback)

    p = sub.add_parser("reply", help="process one inbound reply")
    p.add_argument("--file", help="webhook payload JSON (smartlead / instantly / gmail / generic)")
    p.add_argument("--source", help="payload source hint")
    p.add_argument("--from", dest="sender")
    p.add_argument("--subject")
    p.add_argument("--text")
    p.add_argument("--no-model", action="store_true")
    p.add_argument("--no-slack", action="store_true")
    p.set_defaults(fn=cmd_reply)

    sub.add_parser("review", help="duplicate pairs waiting for a human").set_defaults(fn=cmd_review)

    p = sub.add_parser("hubspot", help="check HubSpot access or create the crmops properties")
    p.add_argument("action", choices=["check", "setup"])
    p.set_defaults(fn=cmd_hubspot)

    p = sub.add_parser("serve", help="run the webhook API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8020)
    p.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    if args.cmd == "reply" and not args.file and not (args.sender and args.text):
        ap.error("reply needs --file, or --from and --text")
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
