#!/usr/bin/env bash
set -euo pipefail

if [ -z "${PYTHON:-}" ]; then
  if [ -x .venv/bin/python ]; then
    PYTHON=".venv/bin/python"
  else
    PYTHON="python"
  fi
fi

"$PYTHON" scripts/check_assets.py
"$PYTHON" -m ruff check \
  src/trade_compass_agent/runtime/report_audit.py \
  src/trade_compass_agent/runtime/report_coverage.py \
  tests/test_pdf_research_evidence.py \
  src/trade_compass_agent/runtime/specialists/multi_agent/assessment.py \
  src/trade_compass_agent/runtime/pdf_evidence.py \
  src/trade_compass_agent/runtime/pdf_metrics.py \
  src/trade_compass_agent/runtime/report_metrics.py \
  src/trade_compass_agent/evaluation/agent_research.py \
  scripts/check_assets.py \
  scripts/check_dist.py \
  scripts/release_acceptance.py \
  scripts/release_model_acceptance.py \
  scripts/report_narrative_acceptance.py \
  tests/test_release_acceptance_gate.py \
  tests/conftest.py \
  tests/test_unit_model_isolation.py \
  tests/test_report_batch_contract.py \
  scripts/mobile_probe.py \
  src/trade_compass_agent/llm/native.py \
  src/trade_compass_agent/llm/codex_transport.py \
  src/trade_compass_agent/llm/native_environment.py \
  src/trade_compass_agent/llm/native_runtime.py \
  src/trade_compass_agent/llm/native_session.py \
  src/trade_compass_agent/llm/connection.py \
  src/trade_compass_agent/llm/lmstudio_context.py \
  tests/test_native_context_counter.py \
  tests/test_agent_execution_policy.py \
  src/trade_compass_agent/runtime/turn_health.py \
  tests/test_native_agents.py \
  tests/test_native_runtime.py \
  tests/test_native_budgets.py \
  tests/test_native_usage.py \
  tests/test_native_budget_config.py \
  tests/test_native_specialist_recovery.py \
  tests/test_specialist_dispatch_termination.py \
  tests/test_specialist_failure_states.py \
  tests/test_session_cold_start.py \
  tests/test_agent_simulation_flow.py \
  tests/test_report_tool_citations.py \
  tests/test_report_contract.py \
  tests/test_report_nested_receipts.py \
  src/trade_compass_agent/runtime/tool_receipts.py \
  tests/test_report_publication.py \
  tests/test_report_reading.py \
  tests/test_report_narrative.py \
  tests/test_report_factual_role.py \
  tests/test_report_annotations.py \
  tests/test_report_plan_time.py \
  tests/test_report_source_review.py \
  tests/test_report_source_labels.py \
  tests/test_report_reader_calendar.py \
  tests/test_report_empirical_axes.py \
  tests/test_report_current_calendar.py \
  src/trade_compass_agent/runtime/report_time.py \
  tests/test_report_source_properties.py \
  src/trade_compass_agent/runtime/report_source_properties.py \
  src/trade_compass_agent/runtime/report_annotation_repair.py \
  tests/test_report_revision.py \
  src/trade_compass_agent/runtime/report_revision.py \
  tests/test_report_classifications.py \
  tests/test_report_chip_facts.py \
  tests/test_report_source_records.py \
  tests/test_report_transport.py \
  tests/test_report_scheduler_contract.py \
  tests/test_report_delivery_policy.py \
  tests/test_memory_write_policy.py \
  tests/test_report_incident_annotations.py \
  tests/report_contract_helpers.py \
  src/trade_compass_agent/runtime/report_contract.py \
  src/trade_compass_agent/runtime/report_execution.py \
  src/trade_compass_agent/runtime/report_publication.py \
  src/trade_compass_agent/runtime/report_assessments.py \
  src/trade_compass_agent/runtime/report_body.py \
  src/trade_compass_agent/runtime/report_classifications.py \
  src/trade_compass_agent/runtime/indicator_values.py \
  src/trade_compass_agent/runtime/report_reading.py \
  src/trade_compass_agent/runtime/report_transport.py \
  tests/test_tool_evidence_boundaries.py \
  tests/test_postmarket_archive.py \
  tests/test_review_nudge_persistence.py \
  tests/test_native_vision_boundary.py \
  tests/test_native_image_input.py \
  src/trade_compass_agent/llm/native_images.py \
  tests/test_debate_research_termination.py \
  tests/test_debate_incomplete_consumers.py \
  tests/test_memory_write_recovery.py \
  tests/test_mobile_access.py \
  tests/test_mobile_pwa.py \
  tests/test_mobile_peer.py \
  src/trade_compass_agent/mobile \
  tests/test_workflow_governance.py \
  tests/test_fetch_url_tool.py \
  tests/test_install_script.py \
  tests/test_specialists.py \
  src/trade_compass_agent/runtime/workflows \
  src/trade_compass_agent/runtime/readers \
  src/trade_compass_agent/runtime/facts.py \
  src/trade_compass_agent/runtime/schema_validator.py \
  src/trade_compass_agent/runtime/specialists/asset_runner.py \
  src/trade_compass_agent/runtime/specialists/assets.py \
  src/trade_compass_agent/runtime/specialists/multi_agent \
  src/trade_compass_agent/runtime/specialists/run.py \
  src/trade_compass_agent/runtime/tools/fetch_url.py \
  src/trade_compass_agent/runtime/tools/policy.py \
  src/trade_compass_agent/runtime/tools/readers.py \
  src/trade_compass_agent/runtime/tools/catalyst_calendar.py \
  src/trade_compass_agent/runtime/tools/idea_generation.py \
  src/trade_compass_agent/runtime/tools/artifact_tracking.py \
  src/trade_compass_agent/runtime/tools/builtin_operations.py \
  src/trade_compass_agent/ops/job_definition.py \
  src/trade_compass_agent/evaluation/signal_migration.py \
  src/trade_compass_agent/evaluation/workflow_artifacts.py \
  src/trade_compass_agent/web/api.py \
  tests/test_closed_loop_recovery.py
MPLBACKEND=Agg "$PYTHON" -m pytest -q
