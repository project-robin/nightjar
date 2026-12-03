"""Small sync client for the Nace.AI System One API (Drex models).

System One models return typed answers with calibrated probabilities instead
of free text: a `choice` picks one option from a set, a `noul` returns P(yes).
This repo uses them three ways:

* classify a reply into one of six buckets (choice),
* pick the OOO return date / referral email / referral name from candidate
  spans that code already found in the reply (choice over the spans, so the
  model can select a value but never invent one),
* map ambiguous job titles to personas and adjudicate gray-zone duplicates.

An optional JSON replay cache makes evals and demos repeatable without a key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from crm_hygiene.config import Settings, get_settings

log = logging.getLogger(__name__)

NONE_OPTION = "none"


class DrexError(Exception):
    pass


class DrexUnavailable(DrexError):
    """No API key and no cached answer: callers fall back to rules."""


@dataclass
class Answer:
    type: str
    choice: str | None = None
    noul: float | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)


@dataclass
class DrexResult:
    answers: dict[str, Answer]
    model: str = ""
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False


def choice(instructions: str, criteria: dict[str, str | None]) -> dict[str, Any]:
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def noul(instructions: str, criteria: dict[str, str] | None = None) -> dict[str, Any]:
    q: dict[str, Any] = {"type": "noul", "instructions": instructions}
    if criteria:
        q["criteria"] = criteria
    return q


def _parse(payload: dict[str, Any]) -> dict[str, Answer]:
    out: dict[str, Answer] = {}
    for qid, a in (payload.get("answers") or {}).items():
        if not isinstance(a, dict):
            continue
        out[qid] = Answer(
            type=a.get("type", "choice" if "choice" in a else "noul"),
            choice=a.get("choice"),
            noul=a.get("noul"),
            confidence=a.get("confidence"),
            probabilities=a.get("probabilities") or {},
        )
    return out


class ReplayCache:
    """Request-hash -> raw response JSON, stored in one file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}

    @staticmethod
    def key(body: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24]

    def get(self, body: dict[str, Any]) -> dict[str, Any] | None:
        return self._data.get(self.key(body))

    def put(self, body: dict[str, Any], payload: dict[str, Any]) -> None:
        with self._lock:
            self._data[self.key(body)] = payload
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data, indent=1, sort_keys=True))


class DrexClient:
    def __init__(
        self,
        settings: Settings | None = None,
        cache: ReplayCache | None = None,
        transport: httpx.BaseTransport | None = None,
        replay_only: bool = False,
    ) -> None:
        self.settings = settings or get_settings()
        self.cache = cache
        self.replay_only = replay_only
        self._client = httpx.Client(timeout=self.settings.drex_timeout_seconds, transport=transport)

    @property
    def available(self) -> bool:
        return bool(self.settings.nace_api_key) and not self.replay_only

    def evaluate(self, state: Any, questions: dict[str, Any], *, max_retries: int = 3) -> DrexResult:
        body = {"model": self.settings.drex_model, "state": state, "questions": questions}
        if self.cache is not None:
            hit = self.cache.get(body)
            if hit is not None:
                return DrexResult(
                    answers=_parse(hit), model=hit.get("model", ""), cached=True,
                    latency_ms=float(hit.get("_latency_ms", 0.0)),
                    input_tokens=int((hit.get("usage") or {}).get("input_tokens", 0)),
                    output_tokens=int((hit.get("usage") or {}).get("output_tokens", 0)),
                )
        if not self.available:
            raise DrexUnavailable("NACE_API_KEY not set (or replay-only) and no cached answer")

        headers = {"Authorization": f"Bearer {self.settings.nace_api_key}"}
        last: Exception | None = None
        for attempt in range(max_retries):
            t0 = time.perf_counter()
            try:
                resp = self._client.post(self.settings.drex_url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                last = exc
                time.sleep(min(4.0, 0.5 * 2**attempt))
                continue
            latency = round((time.perf_counter() - t0) * 1000, 1)
            if resp.status_code == 200:
                payload = resp.json()
                payload["_latency_ms"] = latency
                if self.cache is not None:
                    self.cache.put(body, payload)
                usage = payload.get("usage") or {}
                return DrexResult(
                    answers=_parse(payload), model=payload.get("model", ""), latency_ms=latency,
                    input_tokens=int(usage.get("input_tokens", 0)),
                    output_tokens=int(usage.get("output_tokens", 0)),
                )
            if resp.status_code in (429,) or resp.status_code >= 500:
                last = DrexError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                time.sleep(min(4.0, 0.5 * 2**attempt))
                continue
            raise DrexError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        raise DrexError(f"Drex failed after {max_retries} attempts: {last}")
