from __future__ import annotations

from typing import Any

import pytest

from crm_hygiene.crm.local import LocalCRM
from crm_hygiene.db import connect
from crm_hygiene.drex import Answer, DrexResult


@pytest.fixture
def con():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def crm(con):
    return LocalCRM(con)


@pytest.fixture
def seeded(con):
    from crm_hygiene.seed import seed

    seed(con, n_records=300)
    return con


class FakeDrex:
    """Answers each question from a script: {question_id: choice_or_prob}.

    A choice value of "first" picks the first non-`none` option, which lets a
    test say "pick whatever candidate code found".
    """

    available = True

    def __init__(self, script: dict[str, Any] | None = None, confidence: float = 0.95) -> None:
        self.script = script or {}
        self.confidence = confidence
        self.calls: list[dict[str, Any]] = []

    def evaluate(self, state: Any, questions: dict[str, Any], **_: Any) -> DrexResult:
        self.calls.append({"state": state, "questions": questions})
        answers = {}
        for qid, q in questions.items():
            want = self.script.get(qid, "none" if q["type"] == "choice" else 0.0)
            if q["type"] == "choice":
                opts = list(q["criteria"])
                if want == "first":
                    want = next((o for o in opts if o != "none"), "none")
                if want not in opts:
                    want = "none" if "none" in opts else opts[0]
                answers[qid] = Answer(type="choice", choice=want, confidence=self.confidence,
                                      probabilities={o: (self.confidence if o == want else 0.0) for o in opts})
            else:
                answers[qid] = Answer(type="noul", noul=float(want))
        return DrexResult(answers=answers, model="fake", latency_ms=1.0)
