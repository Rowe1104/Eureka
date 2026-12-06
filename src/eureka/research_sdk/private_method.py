"""Fixed plans using the installed, signed EVP analyzer in the private synthetic lab."""

import json
from typing import Any
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.research_sdk import evp
from eureka.research_sdk.analyzer_v1 import digest

CONFIGURATION_TASK = "recover_configuration"
CONFIGURATION_PROTOCOL = "private-paired-counter@1"
CONFIGURATION_RELEASE = "configuration-identity@1"
CONFIGURATION_OPERATION = "known-equal-configuration-ids@1"
CONFIGURATION_LAB = "configuration-identity-lab"
CONFIGURATION_FIXTURES = {
    "positive": ("input@1", "input@1"),
    "negative": ("input@1", "input@2"),
    "unknown": ("unknown", "unknown"),
}
CONFIGURATION_EXPECTED = {"positive": 1, "negative": -1, "unknown": -1}
CONFIGURATION_TRIAL_COUNT = len(CONFIGURATION_FIXTURES)
CONFIGURATION_PLAN = dict(
    ref=CONFIGURATION_RELEASE,
    input_schema="paired-observation@1",
    operation=CONFIGURATION_OPERATION,
    fixtures={name: list(refs) for name, refs in CONFIGURATION_FIXTURES.items()},
    expected=CONFIGURATION_EXPECTED,
    stage="pilot",
)


def signed_plan(release: str) -> dict[str, Any]:
    analyzer = "behavior" if release == CONFIGURATION_RELEASE else release
    if analyzer not in evp.RELEASES:
        raise Rejected("unknown_private_plan")
    bundle: dict[str, Any] = json.loads((evp.ROOT / (analyzer + ".json")).read_text("utf8"))
    bundle["engine"] = evp.ENGINE.read_text("utf8")
    evp.verify(bundle)
    if release == CONFIGURATION_RELEASE:
        bundle["private_plan"] = CONFIGURATION_PLAN
    return bundle


def declaration(
    project: UUID, version: UUID, method: UUID, protocol: str, bundle: dict[str, Any]
) -> dict[str, Any]:
    image = bundle["manifest"]["image_sha256"]
    spec = dict(
        kind="method_spec",
        project_ref=str(project),
        method_ref=str(method),
        version_ref=str(version),
        protocol_ref=protocol,
        input_schema_ref="esim.binary-pair@1",
        output_schema_ref="obs@1",
        primitive_plan_ref=image,
        dependency_refs=[bundle["manifest"]["plugin_id"]],
        allowed_tools=["analyze"],
        network="none",
        network_policy_ref=None,
        termination_rule_ref="one-pair@1",
        outcome_rules_ref="paired-difference@1",
        resource_profile_ref="esim-evp-bounded@1",
        limitations="Public synthetic binary pairs only.",
    )
    if plan := bundle.get("private_plan"):
        if plan != CONFIGURATION_PLAN or bundle["manifest"]["plugin_version"] != "1.0.0":
            raise Rejected("method_plan_mismatch")
        spec.update(
            input_schema_ref=plan["input_schema"],
            primitive_plan_ref=digest([plan, image]),
            termination_rule_ref="one-observation-or-three-fixtures@1",
            outcome_rules_ref=plan["operation"],
            limitations="Synthetic pilot only. Missing configuration IDs cannot be recovered.",
        )
    spec["spec_sha256"] = digest(spec)
    return spec


def _score(project: UUID, run: UUID, bundle: dict[str, Any], left: int, right: int) -> int:
    image = bundle["manifest"]["image_sha256"]
    pairs = [["control", "candidate"]]
    roster = digest(pairs)
    rules = dict(unit_rule_ref="pair@1", effect_bp=500, tolerance_bp=0, comparisons=1, alpha_bp=500)
    args = dict(
        snapshot_ref=str(run),
        analysis_code_ref=image,
        population_manifest_ref=roster,
        observation_refs=pairs[0],
        termination_refs=[],
    )
    materials = {
        image: bundle["recipe"],
        roster: pairs,
        str(run): rules,
        "control": dict(reason=None, hit=left),
        "candidate": dict(reason=None, hit=right),
    }
    receipt, staged = evp.invoke(project, run, bundle, args, materials)
    effect = staged["report"]["effect"]
    if receipt["output"]["included_units"] != 1 or effect not in (-1, 0, 1):
        raise Rejected("invalid_private_score")
    return int(effect)


def evaluate(
    project: UUID, run: UUID, bundle: dict[str, Any], content: str, *, trial: bool
) -> dict[str, Any]:
    try:
        pair = json.loads(content)
    except ValueError as error:
        raise Rejected("invalid_synthetic_pair") from error
    if plan := bundle.get("private_plan"):
        if plan != CONFIGURATION_PLAN or not isinstance(pair, dict):
            raise Rejected("method_plan_mismatch")
        previous, current = pair.get("previous_config"), pair.get("current_config")
        if (
            not isinstance(previous, str)
            or not isinstance(current, str)
            or not 0 < len(previous) <= 64
            or not 0 < len(current) <= 64
        ):
            raise Rejected("invalid_synthetic_configuration")

        def score(left: str, right: str) -> int:
            match = int(left != "unknown" and left == right)
            return _score(project, run, bundle, 1 - match, match)

        if not trial:
            return dict(count=score(previous, current))
        checks = {name: score(*refs) for name, refs in CONFIGURATION_FIXTURES.items()}
        return dict(
            checks=checks, count=sum(n == CONFIGURATION_EXPECTED[k] for k, n in checks.items())
        )
    if (
        not isinstance(pair, dict)
        or pair.keys() != {"control", "candidate"}
        or any(type(n) is not int or n not in (0, 1) for n in pair.values())
    ):
        raise Rejected("invalid_synthetic_pair")
    if trial:
        positive = _score(project, run, bundle, 0, 1)
        negative = _score(project, run, bundle, 1, 0)
        return dict(positive=positive, negative=negative, count=(positive + 1) * 3 + negative + 1)
    return dict(count=_score(project, run, bundle, pair["control"], pair["candidate"]))
