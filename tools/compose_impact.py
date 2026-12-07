"""Select the existing L2 science harnesses from the reviewed inputs of a candidate."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from change_impact import is_pure_markdown_doc

SCIENCE = ("study", "method", "visibility")

# The M2 Studio and M6 method Studio checkers both import the private HTTP client.
# Visibility replays the snapshot directly through the private study service.
CONSUMERS = {
    "study-harness": {"study"},
    "method-harness": {"method"},
    "visibility-harness": {"visibility"},
    "private-http-client": {"study", "method"},
    "studio-display": set(),
}

INPUTS = {
    "tools/check_study_compose.sh": "study-harness",
    "tools/check_method_pilot_compose.sh": "method-harness",
    "tools/check_method_pilot.py": "method-harness",
    "tools/check_visibility_compose.sh": "visibility-harness",
    "docs/research-protocols/失败记录可见性-1.0.0.md.frozen": "visibility-harness",
    "tools/check_private.py": "private-http-client",
    "tools/check_studio.py": "study-harness",
    "tools/check_method_gap.py": "study-harness",
    "tools/check_failure_knowledge.py": "study-harness",
    "tools/check_method_studio.py": "method-harness",
}


def select_science(plan: dict[str, Any], *, release: bool) -> dict[str, Any]:
    paths = plan["changed_files"]
    reasons: dict[str, list[str]] = {name: [] for name in SCIENCE}
    full = "release_or_manual_validation" if release else plan["fail_closed_reason"]
    for path in paths:
        if is_pure_markdown_doc(path):
            continue
        domain = INPUTS.get(path)
        if path.startswith("apps/web/app/") and PurePosixPath(path).suffix == ".css":
            domain = "studio-display"
        if domain is None:
            full = full or f"shared_or_unclassified:{path}"
            continue
        for scenario in CONSUMERS[domain]:
            reasons[scenario].append(f"{path} -> {domain} -> {scenario}")
    return {
        "full_reason": full,
        "scenarios": {
            name: {
                "selected": bool(full or why),
                "reason": full or ", ".join(why) or "no_dependency_in_diff",
            }
            for name, why in reasons.items()
        },
    }
