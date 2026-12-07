"""Select the existing L2 science harnesses from the reviewed inputs of a candidate."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

SCIENCE = ("study", "method", "visibility")

# The private study runner executes all three research families. M2 uses the
# method proposal path in its missing-config case; M6 uses it in its method pilot.
CONSUMERS = {
    "study-harness": {"study"},
    "method-harness": {"method"},
    "visibility-harness": {"visibility"},
    "method-model": {"study", "method"},
    "study-runtime": set(SCIENCE),
    "studio-display": set(),
}

INPUTS = {
    "tools/check_study_compose.sh": "study-harness",
    "tools/check_method_pilot_compose.sh": "method-harness",
    "tools/check_method_pilot.py": "method-harness",
    "tools/check_visibility_compose.sh": "visibility-harness",
    "docs/research-protocols/失败记录可见性-1.0.0.md.frozen": "visibility-harness",
    "src/eureka/dare/postgres_methods.py": "method-model",
    "src/eureka/dare/method_store.py": "method-model",
    "src/eureka/dare/method_views.py": "method-model",
    "src/eureka/private_study.py": "study-runtime",
    "src/eureka/private_study_setup.py": "study-runtime",
}


def select_science(plan: dict[str, Any], *, release: bool) -> dict[str, Any]:
    paths = plan["changed_files"]
    reasons: dict[str, list[str]] = {name: [] for name in SCIENCE}
    full = "release_or_manual_validation" if release else plan["fail_closed_reason"]
    for path in paths:
        if path in {"README.md", "AGENTS.md"} or (
            path.startswith("docs/")
            and path.endswith(".md")
            and not path.startswith(("docs/standards/contracts/", "docs/research-protocols/"))
        ):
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
