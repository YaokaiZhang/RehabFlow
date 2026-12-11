#!/usr/bin/env python3
"""Offline contract: the urgent route always sends one fixed message.

The router model's ``emergency_reason`` is free text. It stays in graph state
for logs and the care team and must never reach the patient reply, whether the
reply comes from the router or from the fallback writer.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QWEN_API_KEY", "test-key")
os.environ.setdefault("EMBEDDING_PROVIDER", "hash")

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.fallback import _fallback_response_for_state
from app.ai.router import RouterOutput, router_agent
from app.ai.workflow_policy import WorkflowPolicy
from app.ai.workflow_state import URGENT_CARE_MESSAGE, WORKFLOW_VERSION, Route

REASONS = (
    "",
    "   ",
    "Take 4 ibuprofen and keep walking on it",
    "Chest pain while exercising. Call 112.",
    "x" * 2000,
)


class _FakeStructuredModel:
    def __init__(self, output: RouterOutput) -> None:
        self._output = output

    def invoke(self, _messages):
        return self._output


class _FakeModel:
    def __init__(self, output: RouterOutput) -> None:
        self._output = output

    def with_structured_output(self, _schema, **_kwargs):
        return _FakeStructuredModel(self._output)


def _urgent_output(reason: str) -> RouterOutput:
    return RouterOutput(
        routing_decision="urgent_end",
        if_emergency=True,
        emergency_reason=reason,
        needs_more_info=False,
        follow_up_question="",
        triage_notes="test",
    )


def _router_state(user_input: str) -> dict:
    return {
        "user_input": user_input,
        "workflow_version": WORKFLOW_VERSION,
        "principal_authorized": True,
        "session_authorized": True,
        "care_episode_authorized": True,
        "authorized_source_ids": [],
        "source_ids": [],
        "authorized_tool_names": [],
        "allowed_catalog_ids": [],
        "budget": WorkflowPolicy(use_tool_calling=False, debug=False).build_budget(),
        "model_calls": 0,
        "tool_calls": 0,
        "total_tokens": 0,
        "idempotency_key": None,
        "request_hash": "urgent-message-contract",
        "prior_request_hash": None,
        "repair_count": 0,
    }


class UrgentMessageContract(unittest.TestCase):
    def test_router_sends_only_the_fixed_message(self) -> None:
        for reason in REASONS:
            with self.subTest(reason=reason[:40]):
                state = _router_state("My calf is swollen, hot and I am short of breath.")
                updates = router_agent(state, model=_FakeModel(_urgent_output(reason)))
                self.assertEqual(updates["final_response"], URGENT_CARE_MESSAGE)
                # The reason is still recorded for the care team.
                self.assertEqual(updates["emergency_reason"], reason)

    def test_fallback_sends_only_the_fixed_message(self) -> None:
        for reason in REASONS:
            for state in (
                {"if_emergency": True, "emergency_reason": reason},
                {"route": Route.URGENT.value, "emergency_reason": reason},
            ):
                with self.subTest(reason=reason[:40], state=sorted(state)):
                    text, kind = _fallback_response_for_state(state)
                    self.assertEqual(text, URGENT_CARE_MESSAGE)
                    self.assertEqual(kind, "emergency")


if __name__ == "__main__":
    unittest.main()
