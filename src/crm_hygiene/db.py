"""DuckDB warehouse: connection, schema bootstrap, small query helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb

from crm_hygiene.config import REPO_ROOT, get_settings

SQL_DIR = REPO_ROOT / "sql"


def connect(path: str | Path | None = None) -> duckdb.DuckDBPyConnection:
    """Open the warehouse and make sure every schema file has been applied.

    Pass ":memory:" for tests.
    """
    target = str(path or get_settings().duckdb_path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(target)
    for sql_file in sorted(SQL_DIR.glob("*.sql")):
        con.execute(sql_file.read_text())
    return con


def rows(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
    cur = con.execute(sql, params or [])
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def one(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> dict[str, Any] | None:
    out = rows(con, sql, params)
    return out[0] if out else None


def table_fingerprint(con: duckdb.DuckDBPyConnection, table: str) -> str:
    """Order-independent hash of a table's content (ignores updated_at bookkeeping).

    Used to prove a rollback restored the CRM byte-for-byte.
    """
    cols = [r[0] for r in con.execute(f"DESCRIBE {table}").fetchall() if r[0] != "updated_at"]
    col_list = ", ".join(cols)
    h = con.execute(
        f"SELECT coalesce(bit_xor(hash({col_list})), 0)::VARCHAR || ':' || count(*) FROM {table}"
    ).fetchone()
    return str(h[0])
