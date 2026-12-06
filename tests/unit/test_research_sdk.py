import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from eureka.dare.domain.authority import Rejected
from eureka.research_sdk import evp
from eureka.research_sdk.analyzer_v1 import digest


def bundle() -> dict[str, Any]:
    value: dict[str, Any] = json.loads((evp.ROOT / "behavior.json").read_text("utf8"))
    value["engine"] = evp.ENGINE.read_text("utf8")
    return value


def test_runtime_schema_matches_contract() -> None:
    contract = Path("docs/standards/contracts/evp-plugin.schema.json")
    assert evp.SCHEMA.schema == json.loads(contract.read_text("utf8"))


@pytest.mark.parametrize(
    "change", ["signature", "image", "permissions", "schema", "method", "version"]
)
def test_unapproved_analysis_is_rejected(change: str) -> None:
    value = bundle()
    manifest = value["manifest"]
    if change == "signature":
        manifest["signature"]["value"] = "A" * 86
    elif change == "image":
        value["recipe"]["points"][0] = 1
    elif change == "permissions":
        manifest["permissions"].append("truth.read")
    elif change == "schema":
        manifest["entrypoints"][0]["output_schema_ref"] = "other@1"
    elif change == "method":
        manifest["entrypoints"][0]["method"] = "evaluate"
    else:
        manifest["plugin_version"] = "unknown"
    with pytest.raises(Rejected):
        evp.verify(value)


def test_only_scoped_materials_reach_analyzer() -> None:
    sid, project = uuid4(), uuid4()
    value = bundle()
    code = value["manifest"]["image_sha256"]
    roster = digest([])
    args = dict(
        snapshot_ref=str(sid),
        analysis_code_ref=code,
        population_manifest_ref=roster,
        observation_refs=[],
        termination_refs=[],
    )
    materials = {
        code: value["recipe"],
        roster: [],
        str(sid): dict(
            unit_rule_ref="unit@1", effect_bp=500, tolerance_bp=0, comparisons=1, alpha_bp=500
        ),
    }
    with pytest.raises(Rejected, match="evp_capability_scope"):
        evp.invoke(project, uuid4(), value, args, materials)
    with pytest.raises(Rejected, match="evp_capability_scope"):
        evp.invoke(project, sid, value, args, {**materials, "hidden-truth": 1})
    with pytest.raises(Rejected, match="evp_capability_scope"):
        evp.invoke(project, sid, value, args, {**materials, roster: [["extra", "extra"]]})
    receipt, staged = evp.invoke(project, sid, value, args, materials)
    assert receipt["output"]["included_units"] == 0
    assert staged["report"] == dict(effect=None, interval=None, verdict="insufficient")
