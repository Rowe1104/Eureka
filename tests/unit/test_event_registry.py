import json
from pathlib import Path

from eureka.dare.postgres_events import REGISTRY, SUBSCRIBERS, VERSION


def test_installed_worker_registry_matches_the_frozen_contract() -> None:
    path = Path("docs/standards/contracts/event-registry.json")
    assert REGISTRY == json.loads(path.read_text(encoding="utf-8"))
    assert VERSION == "1.0"
    assert set(SUBSCRIBERS) == set(REGISTRY["consumers"]["Projection"])
    assert all(
        "Decision" in SUBSCRIBERS[kind]
        for kind in (
            "ResearchPermit.Closed",
            "Capability.Changed",
            "Budget.Changed",
            "Budget.Exhausted",
        )
    )
    assert all(
        "Decision" not in SUBSCRIBERS[kind]
        for kind in ("ResearchDecision.Committed", "ResearchPermit.Issued")
    )
