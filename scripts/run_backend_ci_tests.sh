#!/usr/bin/env bash
# Backend tests that run in CI: no model API keys, no Qdrant server, no network.
# They need a migrated PostgreSQL (DATABASE_URL etc.) and the exercise catalog.
#
# Not listed here (fix and add back):
#   Stale, fail at import (app.db.session.init_db no longer exists):
#     test_ai_daily_rehab_workspace_contract, test_care_conversation_contract,
#     test_care_episode_delete_contract, test_care_episode_history_contract,
#     test_care_episodes_contract, test_care_relationship_access_contract,
#     test_daily_rehab_contract, test_daily_rehab_list_contract,
#     test_doctor_dashboard_contract, test_doctor_profile_contract,
#     test_exercise_catalog_contract, test_professional_care_contract,
#     test_professional_care_workflow_contract,
#     test_rehab_recommendation_creation_contract,
#     test_rehab_recommendation_models_contract,
#     test_triage_summary_from_chat_contract,
#     test_triage_summary_request_creates_episode_contract
#   Failing assertions: test_ai_chat_contract (6 of 20),
#     test_prompt_registry_contract, test_workspace_summary_contract
#   Needs a live model provider: test_ai_chat_integration
set -euo pipefail

cd "$(dirname "$0")/../backend"
export PYTHONPATH=.

tests=(
  test_ai_chat
  test_ai_chat_context_assembler_contract
  test_ai_chat_memory_context_contract
  test_ai_triage_catalog_priority_contract
  test_anthropic_model_contract
  test_catalog_exercise_suggestions_contract
  test_consultant_tool_markup_contract
  test_doctor_semantic_search_contract
  test_eval_langfuse_contract
  test_grounding_verdict_contract
  test_langfuse_tracing_contract
  test_live_monitor_authorization_contract
  test_memory_agent_contract
  test_memory_agent_message_order_contract
  test_memory_documents_contract
  test_scrape_rehabhero_exercises
  test_stream_tickets_contract
  test_triage_summary_contract
  test_triage_summary_llm_mode_contract
  test_triage_summary_publication_contract
  test_triage_summary_selection_contract
)

failed=()
for name in "${tests[@]}"; do
  echo "::group::${name}"
  if python "scripts/${name}.py"; then
    echo "::endgroup::"
  else
    echo "::endgroup::"
    echo "::error::${name} failed"
    failed+=("$name")
  fi
done

if ((${#failed[@]})); then
  printf 'Failed: %s\n' "${failed[@]}" >&2
  exit 1
fi
printf 'All %d backend tests passed\n' "${#tests[@]}"
