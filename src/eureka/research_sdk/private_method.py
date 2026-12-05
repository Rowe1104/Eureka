"""Fixed signed EVP plans for the private binary-pair synthetic lab."""

import json
from typing import Any
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.research_sdk import evp
from eureka.research_sdk.analyzer_v1 import digest


def signed_plan(release: str) -> dict[str, Any]:
    if release not in evp.RELEASES:
        raise Rejected("unknown_private_plan")
    bundle: dict[str, Any] = json.loads((evp.ROOT / (release + ".json")).read_text("utf8"))
    bundle["engine"] = evp.ENGINE.read_text("utf8")
    evp.verify(bundle)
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
