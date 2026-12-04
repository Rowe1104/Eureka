"""Eureka pre-development contract checks. No network or production access."""
from pathlib import Path
import json
import subprocess
import sys
from collections import Counter
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate_spec

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "docs" / "开发基线" / "contracts"
BASELINE = "9096b6f25cf5e743c8a450d83bfc1f27f68e3bc7"
def fail(msg):
    raise AssertionError(msg)
def load(name):
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))
def resolve(doc, ref):
    if not ref.startswith("#/"):
        fail(f"External reference is not allowed in this contract check: {ref}")
    cur = doc
    for part in ref[2:].split("/"):
        cur = cur[part.replace("~1", "/").replace("~0", "~")]
    return cur
def walk(value):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)
def check_schema(schema_file):
    doc = load(schema_file)
    Draft202012Validator.check_schema(doc)
    validator = Draft202012Validator(doc, format_checker=FormatChecker())
    for n in walk(doc):
        if "$ref" in n:
            resolve(doc, n["$ref"])
    for example in doc.get("examples", []):
        validator.validate(example)
    return doc
def check_oas():
    raw = (CONTRACTS / "openapi.yaml").read_text(encoding="utf-8")
    spec = yaml.safe_load(raw)
    validate_spec(spec)
    for n in walk(spec):
        if "$ref" in n:
            resolve(spec, n["$ref"])
    operations = [n["operationId"] for n in walk(spec) if "operationId" in n]
    assert len(set(operations)) == len(operations), Counter(operations)
    def validate_example(value, target):
        # Preserve document-local JSON Pointers, including component schemas.
        root = {"$schema": "https://json-schema.org/draft/2020-12/schema",
                "components": spec["components"], "allOf": [target]}
        Draft202012Validator(root, format_checker=FormatChecker()).validate(value)
    checked = 0
    for n in walk(spec):
        target = n.get("schema")
        if not isinstance(target, dict):
            continue
        if "example" in n:
            validate_example(n["example"], target)
            checked += 1
        for example in n.get("examples", {}).values() if isinstance(n.get("examples"), dict) else []:
            if "$ref" in example:
                example = resolve(spec, example["$ref"])
            if "value" in example:
                validate_example(example["value"], target)
                checked += 1
    # Exact compatibility of all old operations/component shapes. Need git history.
    old_text = subprocess.check_output(["git", "show", BASELINE + ":docs/开发基线/contracts/openapi.yaml"], cwd=ROOT)
    old = yaml.safe_load(old_text)
    for path, operation in old["paths"].items():
        assert spec["paths"][path] == operation, f"Old operation changed: {path}"
    for section, members in old["components"].items():
        for name, value in members.items():
            assert spec["components"][section][name] == value, f"Old component changed: {section}/{name}"
    for key in ("security", "jsonSchemaDialect", "openapi"):
        assert spec.get(key) == old.get(key), f"Old top-level contract changed: {key}"
    # New negative offer example: claimable task with unknown necessary upper bound.
    task_offer = resolve(spec, "#/components/schemas/TaskOffer")
    offer = {"task_id": "t", "row_version": 1, "policy_version": "p",
             "as_of": "2026-12-04T08:00:00Z", "claimable": True,
             "reason_code": "eligible", "max_runtime_seconds": 1,
             "bounds": [{"unit_ref": "action", "maximum": None, "estimate": None, "basis_ref": "template"}]}
    try:
        validate_example(offer, task_offer)
    except Exception as exc:
        from jsonschema.exceptions import ValidationError
        if not isinstance(exc, ValidationError):
            raise
    else:
        fail("Claimable offer accepted unknown upper bound")
    print(f"OpenAPI: {len(operations)} operations, {checked} examples, legacy shapes checked.")
def check_kernel(old, new):
    r = load("event-registry.json")
    m = load("kernel-state-machines.json")
    assert r["legacy_read"] == old["properties"]["schema_version"]["const"]
    assert r["new_write"] == new["properties"]["schema_version"]["const"]
    assert r["event_types"] == new["properties"]["event_type"]["enum"]
    assert set(old["properties"]["event_type"]["enum"]) <= set(r["event_types"])
    assert len(set(r["event_types"])) == len(r["event_types"])
    for name, events in r["consumers"].items():
        assert len(set(events)) == len(events), name
        assert set(events) <= set(r["event_types"]), name
    assert not {"ResearchDecision.Committed", "ResearchPermit.Issued"} & set(r["consumers"]["Decision"])
    assert "Task.Submitted" in r["consumers"]["Validation"]
    assert "Task.Completed" not in r["consumers"]["Validation"]
    for scan in r["scans"]:
        assert scan["event"] in r["event_types"] and scan["command"] and scan["key"]
    count = 0
    for name, model in m["models"].items():
        assert model["initial"] not in model["terminal"]
        seen = set()
        reachable = {model["initial"]}
        for e in model["edges"]:
            k = (e["from"], e["to"], e["command"])
            assert k not in seen and e["from"] not in model["terminal"]
            assert e["event"] in r["event_types"] and e["guards"] and e["command"], (name, e)
            seen.add(k)
        for _ in model["edges"]:
            for e in model["edges"]:
                if e["from"] in reachable:
                    reachable.add(e["to"])
        assert set(model["terminal"]) <= reachable, (name, "terminal unreachable")
        assert all(e["from"] in reachable for e in model["edges"]), name
        count += len(seen)
    print(f"Kernel: {len(r['event_types'])} event types, {len(m['models'])} machines, {count} transitions.")
def main():
    old = check_schema("event-envelope.schema.json")
    new = check_schema("event-envelope-v1.1.schema.json")
    for name in ("evp-plugin.schema.json", "research-profiles.schema.json", "method-strategy.schema.json"):
        check_schema(name)
    # Same old event example must not be accepted as a new event and vice versa.
    assert not Draft202012Validator(new).is_valid(old["examples"][0])
    assert not Draft202012Validator(old).is_valid(new["examples"][0])
    check_oas()
    check_kernel(old, new)
    print("Static contract checks passed. This is not runtime, security, or scientific validation.")
if __name__ == "__main__":
    main()
