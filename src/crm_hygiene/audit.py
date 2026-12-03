"""Reversible audit log: the only path by which the agent writes to a CRM.

Every write is logged to `crm_audit_log` *before* it is sent to the CRM
(write-ahead), one row per field, with the old and new value as JSON. A run
can then be undone with `rollback(run_id)`:

* each field is restored in reverse order;
* a field a human (or another system) has edited since the run is a
  **conflict** and is left alone unless `force=True`, so a rollback never
  clobbers newer work;
* records the run created are removed;
* the rollback is itself a run, so it is visible in `agent_runs`.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import duckdb

from crm_hygiene.crm.base import CRM, ObjectType
from crm_hygiene.db import one, rows

# Bookkeeping columns the agent never diffs or restores.
IGNORED_FIELDS = {"updated_at", "created_at"}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _plain(v: Any) -> Any:
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def _dump(v: Any) -> str:
    return json.dumps(_plain(v), default=str)


def _load(v: Any) -> Any:
    return None if v is None else json.loads(v)


def same(a: Any, b: Any) -> bool:
    return _plain(a) == _plain(b)


def new_run_id(kind: str) -> str:
    return f"{kind}-{_now():%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:6]}"


def start_run(con: duckdb.DuckDBPyConnection, kind: str, provider: str, dry_run: bool = False) -> str:
    run_id = new_run_id(kind)
    con.execute(
        "INSERT INTO agent_runs (run_id, kind, status, dry_run, provider, started_at) VALUES (?, ?, 'running', ?, ?, ?)",
        [run_id, kind, dry_run, provider, _now()],
    )
    return run_id


def finish_run(
    con: duckdb.DuckDBPyConnection, run_id: str, stats: dict[str, Any], status: str = "succeeded", error: str | None = None
) -> None:
    con.execute(
        "UPDATE agent_runs SET status = ?, finished_at = ?, stats = ?, error = ? WHERE run_id = ?",
        [status, _now(), _dump(stats), error, run_id],
    )


class AuditedCRM:
    """Wraps any CRM so each write is logged first and can be rolled back.

    In dry-run mode nothing is sent to the CRM; the audit rows still record
    the plan so it can be reviewed (they are tagged by the dry-run run_id).
    """

    def __init__(self, crm: CRM, con: duckdb.DuckDBPyConnection, run_id: str, dry_run: bool = False) -> None:
        self.crm = crm
        self.con = con
        self.run_id = run_id
        self.dry_run = dry_run
        self._seq = 0
        self._snapshotted: set[tuple[str, str]] = set()
        # In dry-run, keep a view of planned values so later steps see earlier ones.
        self._shadow: dict[tuple[str, str], dict[str, Any]] = {}
        self.change_count = 0

    # -- reads (see planned changes in dry-run) ------------------------------
    def get(self, object_type: ObjectType, object_id: str) -> dict[str, Any] | None:
        rec = self.crm.get(object_type, object_id)
        shadow = self._shadow.get((object_type, object_id))
        if shadow is not None:
            rec = {**(rec or {}), **shadow}
        return rec

    def find_contact_by_email(self, email: str) -> dict[str, Any] | None:
        return self.crm.find_contact_by_email(email)

    def list_objects(self, object_type: ObjectType) -> list[dict[str, Any]]:
        """Live records, with planned (dry-run) changes applied."""
        out = []
        for rec in self.crm.list_objects(object_type):
            pk = next(k for k in rec if k.endswith("_id") and k.startswith(object_type))
            shadow = self._shadow.get((object_type, rec[pk]))
            if shadow:
                rec = {**rec, **shadow}
            if rec.get("merged_into") or rec.get("is_deleted"):
                continue
            out.append(rec)
        return out

    # -- writes ----------------------------------------------------------------
    def _log(
        self,
        object_type: str,
        object_id: str,
        action: str,
        field_name: str | None,
        old: Any,
        new: Any,
        reason: str,
        snapshot: dict[str, Any] | None,
    ) -> None:
        self._seq += 1
        self.change_count += 1
        self.con.execute(
            """INSERT INTO crm_audit_log
               (change_id, run_id, seq, object_type, object_id, action, field,
                old_value, new_value, before_snapshot, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                uuid.uuid4().hex,
                self.run_id,
                self._seq,
                object_type,
                object_id,
                action,
                field_name,
                _dump(old),
                _dump(new),
                _dump({k: _plain(v) for k, v in snapshot.items()}) if snapshot else None,
                reason,
                _now(),
            ],
        )

    def update(self, object_type: ObjectType, object_id: str, fields: dict[str, Any], reason: str) -> int:
        """Apply only the fields that actually change. Returns the number changed."""
        current = self.get(object_type, object_id)
        if current is None:
            raise KeyError(f"{object_type} {object_id} not found")
        changes = {
            k: v for k, v in fields.items() if k not in IGNORED_FIELDS and not same(current.get(k), v)
        }
        if not changes:
            return 0
        key = (object_type, object_id)
        snapshot = None
        if key not in self._snapshotted:
            snapshot = current
            self._snapshotted.add(key)
        for k, v in changes.items():
            self._log(object_type, object_id, "update", k, current.get(k), v, reason, snapshot)
            snapshot = None
        if self.dry_run:
            self._shadow.setdefault(key, {}).update(changes)
        else:
            self.crm.update(object_type, object_id, changes)
        return len(changes)

    def create(self, object_type: ObjectType, fields: dict[str, Any], reason: str) -> str:
        if self.dry_run:
            object_id = f"dryrun_{object_type}_{uuid.uuid4().hex[:8]}"
        else:
            object_id = self.crm.create(object_type, fields)
        self._log(object_type, object_id, "create", None, None, fields, reason, None)
        return object_id


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------
@dataclass
class RollbackReport:
    run_id: str
    rollback_run_id: str | None
    dry_run: bool
    restored: int = 0
    deleted: int = 0
    already_reverted: int = 0
    conflicts: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "rollback_run_id": self.rollback_run_id,
            "dry_run": self.dry_run,
            "restored": self.restored,
            "deleted": self.deleted,
            "already_reverted": self.already_reverted,
            "conflicts": self.conflicts,
        }


def rollback(
    con: duckdb.DuckDBPyConnection, crm: CRM, run_id: str, *, force: bool = False, dry_run: bool = False
) -> RollbackReport:
    run = one(con, "SELECT * FROM agent_runs WHERE run_id = ?", [run_id])
    if run is None:
        raise KeyError(f"run {run_id} not found")
    if run["dry_run"]:
        raise ValueError(f"run {run_id} was a dry run; nothing was written, nothing to roll back")
    if run["kind"] == "rollback":
        raise ValueError("rolling back a rollback is not supported; re-run the original job instead")

    changes = rows(
        con,
        "SELECT * FROM crm_audit_log WHERE run_id = ? AND rolled_back_at IS NULL ORDER BY seq DESC",
        [run_id],
    )
    rb_run = None if dry_run else start_run(con, "rollback", crm.provider)
    report = RollbackReport(run_id=run_id, rollback_run_id=rb_run, dry_run=dry_run)
    done_ids: list[str] = []

    for ch in changes:
        obj_type, obj_id = ch["object_type"], ch["object_id"]
        if ch["action"] == "create":
            if not dry_run and crm.get(obj_type, obj_id) is not None:
                crm.delete_created(obj_type, obj_id)
            report.deleted += 1
            done_ids.append(ch["change_id"])
            continue

        fld, old, new = ch["field"], _load(ch["old_value"]), _load(ch["new_value"])
        current_rec = crm.get(obj_type, obj_id)
        current = None if current_rec is None else current_rec.get(fld)
        if same(current, new) or force:
            if not dry_run:
                crm.update(obj_type, obj_id, {fld: old})
            report.restored += 1
            done_ids.append(ch["change_id"])
        elif same(current, old):
            # The write never landed (e.g. CRM call failed after the log row).
            report.already_reverted += 1
            done_ids.append(ch["change_id"])
        else:
            report.conflicts.append(
                {
                    "object_type": obj_type,
                    "object_id": obj_id,
                    "field": fld,
                    "agent_wrote": new,
                    "current": _plain(current),
                    "would_restore": old,
                }
            )

    if not dry_run:
        if done_ids:
            con.execute(
                f"UPDATE crm_audit_log SET rolled_back_at = ?, rollback_run_id = ? "
                f"WHERE change_id IN ({','.join('?' for _ in done_ids)})",
                [_now(), rb_run, *done_ids],
            )
        if not report.conflicts:
            con.execute("UPDATE agent_runs SET status = 'rolled_back' WHERE run_id = ?", [run_id])
        finish_run(con, rb_run, report.as_dict(), status="succeeded" if not report.conflicts else "partial")
    return report
