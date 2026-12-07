"""Match successful component JUnit cases to the L2 write collection."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from ci_groups import group_for_path

# Audited isolated-database component functions. A newly collected function stays in L2
# until its fixture and service semantics have been reviewed. Stack/phase, migrations,
# service restarts, material storage, backup and recovery keep their L2 execution.
COMPONENT_CASES = {
    "test_workflow": "revision_binding_and_dependency_outcomes graph_validation_storage_isolation_and_freeze controls_authorization_replay_and_atomic_rollback concurrent_cas_has_one_winner",
    "test_execution": "closed_and_exact_guards expired_issued_permit resume_cannot_revive_old_authority receipt_attempt_and_expired_fence rollback_constraints_and_history claim_race",
    "test_authority": "permissions_scope_clock_versions_and_replay outbox_failure_rolls_back_complete_command durable_revocation_and_same_id_reconciliation global_stop_has_system_scope_and_separate_authority business_then_pause_and_pause_then_business",
    "test_budget": "claim_failure_rolls_back_every_fact required_bounds_and_scope two_claims_for_last_units unknown_survives_close_and_reconciles_once open_settlement_and_trust revoked_worker_only_governance_reconciles",
    "test_decisions": "counterexample_and_last_units rotation_history_and_stable_tie expiry_empty_lanes_and_atomic_issue current_reader_only_sees_own_rounds cold_baseline_and_budget_window_rebind window_rollover_during_issue config_windows_and_unknown_remeasurement empty_pool_keeps_source_watermarks",
    "test_research": "participant_can_only_propose_from_issued_context equivalent_requirements_and_formal_method_gaps frozen_batches_and_unresolved_requirements unknown_configuration_and_changed_workflow",
    "test_research_reads": "research_event_cursor_resumes_and_reconciles_authorized_prefix timeline_graph_coverage_invalidation operations_budget_snapshots",
    "test_executors": "unavailable_preserves_ready compare_task_resources concurrent_change_fences_discovery private_configuration_and_revocation repeated_declaration_rejected hidden_input_and_full_transaction_rollback",
    "test_executor_resources": "private_resource_authorization offline_model_limits_and_rollback",
    "test_web_workspace": "research_workspace research_workspace_revisits_current_snapshot decision_round_comparison round_with_missing_historical_fields method_catalog_is_project_local governance_workspace",
}


def junit_node(classname: str, name: str) -> str | None:
    fields = classname.split(".")
    if len(fields) != 3 or fields[:2] != ["tests", "integration"]:
        return None
    function = name.partition("[")[0]
    if (
        not function.startswith("test_")
        or function[5:] not in COMPONENT_CASES.get(fields[2], "").split()
    ):
        return None
    return "/".join(fields) + ".py::" + name


def covered_cases(plan: dict[str, Any], diagnostics: Path) -> dict[str, str]:
    if plan["compose"]["full_reason"]:
        return {}
    ids = {
        k: plan[k] for k in ("source_head_sha", "base_sha", "tested_candidate_sha", "event_name")
    }
    covered: dict[str, str] = {}
    for job in plan["jobs"]:
        stage = job["job"]
        if not stage.startswith("l1-") or job["requirement"] != "REQUIRED":
            continue
        for directory in diagnostics.glob(f"diagnostics-{stage}-{ids['tested_candidate_sha']}-*"):
            receipt = directory / (stage + ".json")
            if not receipt.is_file():
                continue
            data = json.loads(receipt.read_text())
            if (
                data.get("conclusion") != "success"
                or data.get("job") != stage
                or any(data.get(k) != v for k, v in ids.items())
            ):
                raise ValueError(f"Mismatched component coverage receipt: {stage}")
            for report in (directory / "suite").glob("*.xml"):
                for case in ET.parse(report).iter("testcase"):
                    if list(case):
                        continue
                    node = junit_node(case.attrib["classname"], case.attrib["name"])
                    if node:
                        if group_for_path(node.split("::")[0]) != stage.removeprefix("l1-"):
                            raise ValueError(f"Component receipt outside its primary group: {node}")
                        if node in covered:
                            raise ValueError(f"Duplicate component coverage: {node}")
                        covered[node] = stage
    return covered
