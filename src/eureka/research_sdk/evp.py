"""Closed, offline EVP analyzer host. Only the installed declarative engine is executable."""

import base64
import json
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]

from eureka.dare.domain.authority import Rejected
from eureka.research_sdk.analyzer_v1 import digest

ROOT = Path(__file__).parent
ENGINE = ROOT / "analyzer_v1.py"
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "evp-plugin.schema.json").read_text("utf8")), format_checker=FormatChecker()
)
ENTRY = dict(
    method="analyze",
    domain="analyzer",
    input_schema_ref="evp.analyze.in@1",
    output_schema_ref="evp.analyze.out@1",
)
WALL_MS = 3000
MAX_OUTPUT_BYTES = 1 << 17
LIMITS = dict(
    wall_ms=WALL_MS, memory_bytes=64 << 20, max_output_bytes=MAX_OUTPUT_BYTES, network="none"
)
RELEASES = {"behavior": "1.0.0", "mechanism": "2.0.0"}
IDENTITY = ("project_ref", "request_id", "method", "plugin_id", "plugin_version")


# Schema of the staged content referenced by evp.analyze.out@1 for this installed engine.
_POINT = {"type": "number", "minimum": -1, "maximum": 1}
_REPORT = Draft202012Validator(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["effect", "interval", "verdict"],
        "properties": {
            "effect": {"anyOf": [_POINT, {"type": "null"}]},
            "interval": {
                "anyOf": [
                    {"type": "null"},
                    {"type": "array", "minItems": 2, "maxItems": 2, "items": _POINT},
                ]
            },
            "verdict": {"enum": ["insufficient", "support", "challenge"]},
        },
    }
)


def require_envelope(value: dict[str, Any], kind: str) -> None:
    if value.get("kind") != kind or not SCHEMA.is_valid(value):
        raise Rejected("invalid_evp_" + kind)


@lru_cache(maxsize=8)
def _verify_manifest(canonical: bytes, signature: str) -> None:
    # Manifest schema restricts keys and strings to ASCII and the accepted limits to small
    # integers. Sorted compact JSON is RFC 8785 on this closed subset.
    with tempfile.TemporaryDirectory() as directory:
        message = Path(directory) / "manifest"
        sig = Path(directory) / "signature"
        message.write_bytes(canonical)
        sig.write_bytes(base64.urlsafe_b64decode(signature + "=="))
        result = subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-inkey",
                str(ROOT / "esim-public.pem"),
                "-rawin",
                "-in",
                str(message),
                "-sigfile",
                str(sig),
            ],
            capture_output=True,
            timeout=3,
            check=False,
        )
        if result.returncode:
            raise Rejected("invalid_evp_signature")


def verify(bundle: dict[str, Any]) -> None:
    manifest = bundle["manifest"]
    require_envelope(manifest, "manifest")
    if not (
        manifest["plugin_id"] == "esim-paired-analysis"
        and manifest["plugin_version"] in RELEASES.values()
        and manifest["entrypoints"] == [ENTRY]
        and manifest["limits"] == LIMITS
        and manifest["permissions"] == ["observation.read", "analysis.stage"]
        and manifest["subscriptions"] == []
        and manifest["signature"]["key_id"] == "esim-offline"
        and manifest["image_sha256"] == digest([bundle["engine"], bundle["recipe"]])
        and bundle["engine"] == ENGINE.read_text("utf8")
    ):
        raise Rejected("unapproved_evp_image")
    unsigned = {k: v for k, v in manifest.items() if k != "signature"}
    _verify_manifest(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode(),
        manifest["signature"]["value"],
    )


def _check_materials(args: dict[str, Any], materials: dict[str, Any]) -> None:
    population = materials[args["population_manifest_ref"]]
    rules = materials[args["snapshot_ref"]]
    observed, terminated = args["observation_refs"], args["termination_refs"]
    if (
        not isinstance(population, list)
        or len(population) > 256
        or any(
            not isinstance(p, list) or len(p) != 2 or not all(isinstance(r, str) for r in p)
            for p in population
        )
        or sorted(ref for pair in population for ref in pair) != sorted(observed + terminated)
        or not isinstance(rules, dict)
        or rules.keys() != {"unit_rule_ref", "effect_bp", "alpha_bp", "comparisons", "tolerance_bp"}
        or not isinstance(rules["unit_rule_ref"], str)
        or any(
            type(rules[k]) is not int
            for k in ("effect_bp", "alpha_bp", "comparisons", "tolerance_bp")
        )
        or not (
            0 < rules["effect_bp"] <= 10000
            and 0 < rules["alpha_bp"] < 10000
            and 0 < rules["comparisons"] <= 1024
            and 0 <= rules["tolerance_bp"] <= 10000
        )
    ):
        raise Rejected("invalid_evp_material")
    for ref in observed + terminated:
        row = materials[ref]
        if (
            not isinstance(row, dict)
            or row.keys() != {"reason", "hit"}
            or (
                row["hit"] is not None and (type(row["hit"]) is not int or row["hit"] not in (0, 1))
            )
            or (ref in observed and (row["reason"] is not None or row["hit"] is None))
            or (
                ref in terminated
                and (not isinstance(row["reason"], str) or not 0 < len(row["reason"]) <= 128)
            )
        ):
            raise Rejected("invalid_evp_material")


def invoke(
    project: UUID,
    snapshot: UUID,
    bundle: dict[str, Any],
    args: dict[str, Any],
    materials: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    verify(bundle)
    manifest = bundle["manifest"]
    # The private caller issues this one-use invocation from DARE's authorized transaction.
    # The child gets only the material contents named by these method-specific fields.
    refs = [
        args["analysis_code_ref"],
        args["population_manifest_ref"],
        args["snapshot_ref"],
        *args["observation_refs"],
        *args["termination_refs"],
    ]
    if (
        args["snapshot_ref"] != str(snapshot)
        or args["analysis_code_ref"] != manifest["image_sha256"]
        or set(refs) != materials.keys()
        or len(refs) != len(set(refs))
        or digest(materials[args["population_manifest_ref"]]) != args["population_manifest_ref"]
        or materials[args["analysis_code_ref"]] != bundle["recipe"]
    ):
        raise Rejected("evp_capability_scope")
    deadline = datetime.now(UTC) + timedelta(milliseconds=WALL_MS)
    call = dict(
        kind="call",
        schema_version="1.0",
        request_id=str(uuid4()),
        project_ref=str(project),
        plugin_id=manifest["plugin_id"],
        plugin_version=manifest["plugin_version"],
        method="analyze",
        capability_ref=str(uuid4()),
        snapshot_ref=str(snapshot),
        deadline=deadline.isoformat(),
        input=args,
    )
    require_envelope(call, "call")
    _check_materials(args, materials)
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(ENGINE)],
            input=json.dumps(dict(call=call, materials=materials), allow_nan=False).encode(),
            capture_output=True,
            env={},
            timeout=WALL_MS / 1000,
            check=True,
        )
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise Rejected("evp_analyzer_unavailable") from exc
    if len(result.stdout) > MAX_OUTPUT_BYTES or datetime.now(UTC) >= deadline:
        raise Rejected("evp_limit")
    try:
        staged = json.loads(result.stdout)
        receipt = staged["receipt"]
        kind = receipt["kind"]
        if kind not in ("success", "failure"):
            raise Rejected("invalid_evp_receipt")
        require_envelope(receipt, kind)
        if any(call[k] != receipt[k] for k in IDENTITY):
            raise Rejected("invalid_evp_receipt")
        if kind == "failure":
            raise Rejected("evp_failure_" + receipt["code"].lower())
        if not _REPORT.is_valid(staged["report"]) or not isinstance(staged["exclusions"], dict):
            raise Rejected("invalid_evp_receipt")
    except (ValueError, KeyError, TypeError) as exc:
        raise Rejected("invalid_evp_receipt") from exc
    output = receipt["output"]
    if (
        output["analysis_ref"] != digest(staged["report"])
        or output["exclusion_manifest_ref"] != digest(staged["exclusions"])
        or output["included_units"] > output["eligible_units"]
    ):
        raise Rejected("invalid_evp_receipt")
    return receipt, staged
