"""The CRM interface every provider implements.

The hygiene engine and the reply router only ever use these primitives, so a
run against the DuckDB sandbox and a run against HubSpot go through the same
audited write path. Merges are expressed as field updates (survivor fields +
`merged_into` / `is_deleted` on the loser) so that every merge is reversible:
no provider-native, irreversible merge endpoint is ever called.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol

ObjectType = Literal["contact", "account", "task"]


class CRM(Protocol):
    provider: str

    def get(self, object_type: ObjectType, object_id: str) -> dict[str, Any] | None: ...

    def update(self, object_type: ObjectType, object_id: str, fields: dict[str, Any]) -> None: ...

    def create(self, object_type: ObjectType, fields: dict[str, Any]) -> str: ...

    def delete_created(self, object_type: ObjectType, object_id: str) -> None:
        """Undo a create made by the agent (only ever called by rollback)."""
        ...

    def list_objects(self, object_type: ObjectType) -> list[dict[str, Any]]:
        """All live (not deleted, not merged) records of a type."""
        ...

    def find_contact_by_email(self, email: str) -> dict[str, Any] | None: ...
