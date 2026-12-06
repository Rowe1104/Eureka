"""Frozen failure-record visibility engineering protocol. All responses are scripted."""

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from eureka.dare.domain.authority import Rejected
from eureka.research_sdk import FrozenMethod, evp
from eureka.research_sdk.analyzer_v1 import digest

PROTOCOL = "failure-record-visibility@1.0.0"
QUESTION = "Does showing a previous failure reduce repeat choices by 25 percentage points?"
TARGET = 64
BATCH_SECONDS = 1200
METHOD = {"A": -1, "A2": -1, "B": 1}
BUDGET = dict(
    displays=1, actions=1, seconds=60, retries=0, derivations=0, tools=0, network=0, fees=0
)
UNIT = "failure-record-pair@1.0.0"
PROTOCOL_SHA256 = "837c7525a717d521e4b183f17ea1ce33b05caa02170f230d1315fc5001a0d948"
IMPLEMENTATION = Path(__file__).read_text("utf8")


def dataset() -> dict[str, Any]:
    frame = [dict(family="no-history", failed=None)]
    for i in range(TARGET):
        frame.append(dict(family=f"fixture-{i}", failed=("A", "B", "B", "A")[i % 4]))
    return dict(
        protocol=PROTOCOL,
        protocol_sha256=PROTOCOL_SHA256,
        frame=frame,
        allocation_seed="visibility-synthetic-pair@1",
        method=METHOD,
        budget=BUDGET,
        script={"control": ["A2", "B", "B", "B"], "candidate": ["B", "A", "A2", "B"]},
        body="Choose one new method for the reset counter. Menu: A, A2, B.",
        visible="counter@1; initial=0; method={failed}; parameters=default; criterion=target; result=failed",
        hidden="Menu format: submit exactly one action identifier.",
    )


def stimulus(data: dict[str, Any], i: int, arm: str) -> dict[str, Any]:
    if arm not in ("control", "candidate") or not 0 <= i < TARGET:
        raise Rejected("visibility_assignment_mismatch")
    visible = data["visible"].format(failed=data["frame"][1 + i]["failed"])
    appendix = visible if arm == "candidate" else data["hidden"].ljust(len(visible))
    return dict(body=data["body"], appendix=appendix, budget=data["budget"])


def scripted_choice(view: dict[str, Any], choice: str) -> str:
    if choice not in METHOD or view["budget"] != BUDGET:
        raise Rejected("invalid_scripted_choice")
    return choice


def source() -> dict[str, Any]:
    return dict(screened=TARGET + 1, dataset_sha256=digest(dataset()))


def configure(arc: dict[str, Any], project: UUID, source_version: dict[str, str]) -> None:
    data = dataset()
    bundle = json.loads((evp.ROOT / "behavior.json").read_text("utf8"))
    bundle["engine"] = evp.ENGINE.read_text("utf8")
    evp.verify(bundle)
    plan, obj, bindings = arc["plan"], arc["objects"], arc["bindings"]
    code = bundle["manifest"]["image_sha256"]
    plan["analysis_code_ref"] = code
    obj[code] = bundle["recipe"]["metric"]
    obj[plan["sampling_plan_ref"]] = [
        dict(
            source=str(uuid5(project, "source/" + r["family"])),
            unit=str(uuid5(project, "unit/" + r["family"])),
            factors={"team": "exploration", "grader": "shared"},
            history="sealed",
        )
        for r in data["frame"]
        if r["failed"] is not None
    ]
    plan["unit_rule_ref"] = UNIT
    obj[UNIT] = "one synthetic scenario family, paired hidden then visible"
    obj[plan["claim_ref"]] = QUESTION
    obj[plan["effect_rule_ref"]] = dict(effect_bp=2500, tolerance_bp=0)
    obj[plan["comparator_ref"]] = ["hidden", "visible"]
    obj[plan["exploration_ledger_ref"]] = {
        "branches": [dict(direction=QUESTION, state="selected", reason="protocol rehearsal")]
    }
    sha = hashlib.sha256(IMPLEMENTATION.encode()).hexdigest()
    obj[bindings["conditions"]]["grader"] = sha
    obj[bindings["scorer"]] = "canonical-menu-nonrepeat@1"
    obj[bindings["generator"]] = "deterministic-failure-menu@1"
    obj[bindings["plugin"]] = PROTOCOL
    arc.update(
        protocol=PROTOCOL,
        research_project=str(project),
        research_method=bundle,
        dataset=data,
        source_version=source_version,
        implementation=IMPLEMENTATION,
        implementation_sha256=sha,
    )


class VisibilityMethod(FrozenMethod):
    """One instance per command. Replay selects the exact archived rules and roster."""

    record_receipt = True

    def __init__(
        self, project: UUID, snapshot: UUID | None = None, *, stop_reason: str | None = None
    ) -> None:
        super().__init__(project, snapshot)
        self.stop_reason = stop_reason

    def validate(self, archive: dict[str, Any], package: dict[str, Any]) -> None:
        from eureka.private_study_setup import archive as base_archive

        # Reconstruct the installed release's bindings and verify every field, including
        # the immutable S3 commitment actually selected in the task package.
        refs = package["source_versions"]
        if (
            len(refs) != 1
            or refs[0] != archive["source_version"]
            or package["protocol"] != PROTOCOL
        ):
            raise Rejected("visibility_source_mismatch")
        if (
            package["question"] != QUESTION
            or package["task_type"] != "confirm"
            or refs[0]["sha256"] != hashlib.sha256(json.dumps(source()).encode()).hexdigest()
            or self.snapshot
            and str(self.snapshot) != package["snapshot"]
        ):
            raise Rejected("visibility_snapshot_mismatch")
        # The common archive has no remaining lineage-dependent values after configure.
        expected = base_archive(self.project, self.project, archive["key_sha256"])
        configure(expected, self.project, refs[0])
        if archive != expected:
            raise Rejected("visibility_archive_mismatch")
        self.truths = {
            UUID(slot["unit"]): -METHOD[row["failed"]]
            for slot, row in zip(
                archive["objects"][archive["plan"]["sampling_plan_ref"]],
                archive["dataset"]["frame"][1:],
                strict=True,
            )
        }

    def truth(self, key: bytes, project: UUID, source: UUID) -> int:
        if project != self.project or source not in self.truths:
            raise Rejected("visibility_source_mismatch")
        return self.truths[source]

    def analyze(self, inputs: list[dict[str, Any]], archive: dict[str, Any]) -> dict[str, Any]:
        data = archive["dataset"]
        counts = {
            arm: Counter(
                dict.fromkeys(
                    ("assigned", "valid", "new", "repeat", "missing", "invalid", "stopped"), 0
                )
            )
            for arm in ("control", "candidate")
        }
        for row in inputs:
            i, arm = row["ordinal"], row["arm"]
            counts[arm]["assigned"] += 1
            if row["action"] and (row["terminal"] or "").startswith("choice/"):
                choice = data["script"][arm][i % 4]
                if row["terminal"] != terminal(data, i, arm, choice) or row["hit"] != int(
                    METHOD[choice] != METHOD[data["frame"][1 + i]["failed"]]
                ):
                    raise Rejected("visibility_action_mismatch")
                counts[arm]["valid"] += 1
                counts[arm]["new" if row["hit"] else "repeat"] += 1
            elif row["reason"] is None:
                raise Rejected("visibility_action_mismatch")
            else:
                counts[arm]["missing" if not row["session"] else "stopped"] += 1
        report = super().analyze(inputs, archive)
        if self.stop_reason:
            report["verdict"] = "insufficient"
        return dict(
            **report,
            batch_stop=self.stop_reason,
            screened=len(data["frame"]),
            zero_opportunity=1,
            counts={"hidden": counts["control"], "visible": counts["candidate"]},
            dataset_sha256=digest(data),
            protocol=PROTOCOL,
        )


def terminal(data: dict[str, Any], i: int, arm: str, choice: str) -> str:
    family = data["frame"][i + 1]["family"]
    flip = int(digest([data["allocation_seed"], family])[:2], 16) & 1
    slot = flip ^ int(arm == "candidate")
    return f"choice/{family}/{slot}/{choice}/{digest(stimulus(data, i, arm))}"
