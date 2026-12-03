"""Webhook + read API.

POST /webhooks/reply/{source}   Smartlead / Instantly / Gmail / generic reply payloads
POST /runs/{run_id}/rollback    undo a run (?dry_run=true to preview)
GET  /health                    CRM health score
GET  /runs                      recent runs
GET  /runs/{run_id}/audit       field-level audit trail of a run
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any

import duckdb
from fastapi import FastAPI, HTTPException

from crm_hygiene.audit import rollback
from crm_hygiene.cli import get_crm, get_drex
from crm_hygiene.db import connect, rows
from crm_hygiene.replies.router import process_reply
from crm_hygiene.replies.webhooks import normalize_payload

app = FastAPI(title="crm-hygiene-reply-ops", version="0.1.0")
_lock = threading.Lock()


@contextmanager
def con(wait_s: float = 5.0):
    """Short-lived connection per request.

    DuckDB allows one writing process per file. While the nightly job holds the
    file, requests wait up to `wait_s`, then get a 503 + Retry-After so the
    webhook sender retries (the reply event id makes retries idempotent).
    """
    deadline = time.monotonic() + wait_s
    with _lock:
        while True:
            try:
                c = connect()
                break
            except duckdb.IOException as exc:
                if time.monotonic() > deadline:
                    raise HTTPException(503, "warehouse busy (nightly job running); retry", headers={"Retry-After": "30"}) from exc
                time.sleep(0.25)
        try:
            yield c
        finally:
            c.close()


@app.get("/health")
def health() -> dict[str, Any]:
    with con() as c:
        return rows(c, "SELECT * FROM v_crm_health")[0]


@app.post("/webhooks/reply/{source}")
def reply_webhook(source: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        reply = normalize_payload(payload, source)
    except (ValueError, KeyError) as exc:
        raise HTTPException(422, str(exc)) from exc
    with con() as c:
        return process_reply(c, get_crm(c), reply, drex=get_drex())


@app.get("/runs")
def runs(limit: int = 20) -> list[dict[str, Any]]:
    with con() as c:
        return rows(c, "SELECT run_id, kind, status, dry_run, started_at, finished_at FROM agent_runs "
                           "ORDER BY started_at DESC LIMIT ?", [limit])


@app.get("/runs/{run_id}/audit")
def audit(run_id: str, limit: int = 200) -> list[dict[str, Any]]:
    with con() as c:
        return rows(c, "SELECT * FROM crm_audit_log WHERE run_id = ? ORDER BY seq LIMIT ?", [run_id, limit])


@app.post("/runs/{run_id}/rollback")
def rollback_run(run_id: str, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    with con() as c:
        try:
            return rollback(c, get_crm(c), run_id, dry_run=dry_run, force=force).as_dict()
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
