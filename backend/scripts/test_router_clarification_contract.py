#!/usr/bin/env python3
"""Offline contract: a clarifying question reaches the patient.

The router no longer asks the model to quote the patient's exact words, so a
paraphrased reason must not turn the reply into an empty hard stop.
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
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from app.ai.router import ClarificationField, RouterOutput, router_agent
from test_urgent_message_contract import _FakeModel, _router_state

QUESTION = "How long has your knee been hurting, and is it getting better or worse?"


def _clarify_output() -> RouterOutput:
    return RouterOutput(
        routing_decision="ask_clarification",
        if_emergency=False,
        emergency_reason="",
        needs_more_info=True,
        follow_up_question=QUESTION,
        clarification_required_fields=("symptom_duration",),
        clarification_field_reasons=[
            ClarificationField(
                field="symptom_duration",
                status="unknown",
                reason="A new injury and a months-old ache need different exercise advice.",
            )
        ],
        triage_notes="test",
    )


class RouterClarificationContract(unittest.TestCase):
    def test_vague_input_gets_the_clarifying_question(self) -> None:
        updates = router_agent(
            _router_state("knee pain when walking"),
            model=_FakeModel(_clarify_output()),
        )
        self.assertEqual(updates["final_response"], QUESTION)
        self.assertNotIn("clarification_basis_invalid", updates.get("policy_gate_reason_codes") or [])


if __name__ == "__main__":
    unittest.main()
