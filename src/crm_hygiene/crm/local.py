"""DuckDB-backed CRM sandbox with the same shape as a HubSpot/Salesforce org."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import duckdb

from crm_hygiene.crm.base import ObjectType
from crm_hygiene.db import one, rows

TABLES: dict[str, tuple[str, str, str]] = {
    # object_type: (table, primary key, id prefix)
    "contact": ("crm_contacts", "contact_id", "c_"),
    "account": ("crm_accounts", "account_id", "a_"),
    "task": ("crm_tasks", "task_id", "t_"),
}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class LocalCRM:
    provider = "local"

    def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
        self.con = con
        self._columns: dict[str, set[str]] = {}

    def _cols(self, object_type: ObjectType) -> set[str]:
        table = TABLES[object_type][0]
        if table not in self._columns:
            self._columns[table] = {r[0] for r in self.con.execute(f"DESCRIBE {table}").fetchall()}
        return self._columns[table]

    def _check_fields(self, object_type: ObjectType, fields: dict[str, Any]) -> None:
        unknown = set(fields) - self._cols(object_type)
        if unknown:
            raise ValueError(f"unknown {object_type} fields: {sorted(unknown)}")

    def get(self, object_type: ObjectType, object_id: str) -> dict[str, Any] | None:
        table, pk, _ = TABLES[object_type]
        return one(self.con, f"SELECT * FROM {table} WHERE {pk} = ?", [object_id])

    def update(self, object_type: ObjectType, object_id: str, fields: dict[str, Any]) -> None:
        if not fields:
            return
        self._check_fields(object_type, fields)
        table, pk, _ = TABLES[object_type]
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.con.execute(
            f"UPDATE {table} SET {sets}, updated_at = ? WHERE {pk} = ?",
            [*fields.values(), _now(), object_id],
        )

    def create(self, object_type: ObjectType, fields: dict[str, Any]) -> str:
        table, pk, prefix = TABLES[object_type]
        record = {pk: fields.get(pk) or f"{prefix}{uuid.uuid4().hex[:10]}", **fields}
        record.setdefault("created_at", _now())
        record["updated_at"] = _now()
        self._check_fields(object_type, record)
        cols = ", ".join(record)
        marks = ", ".join("?" for _ in record)
        self.con.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(record.values()))
        return record[pk]

    def delete_created(self, object_type: ObjectType, object_id: str) -> None:
        table, pk, _ = TABLES[object_type]
        self.con.execute(f"DELETE FROM {table} WHERE {pk} = ?", [object_id])

    def list_objects(self, object_type: ObjectType) -> list[dict[str, Any]]:
        table, pk, _ = TABLES[object_type]
        where = "NOT is_deleted"
        if "merged_into" in self._cols(object_type):
            where += " AND merged_into IS NULL"
        return rows(self.con, f"SELECT * FROM {table} WHERE {where} ORDER BY {pk}")

    def find_contact_by_email(self, email: str) -> dict[str, Any] | None:
        return one(
            self.con,
            "SELECT * FROM crm_contacts WHERE lower(trim(email)) = lower(trim(?)) "
            "AND NOT is_deleted AND merged_into IS NULL ORDER BY contact_id LIMIT 1",
            [email],
        )
