"""Eureka pre-development contract checks. No network or production access."""
from pathlib import Path
import json
import re
from collections import Counter
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from openapi_spec_validator import validate_spec

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "docs" / "standards" / "contracts"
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
    assert spec["info"]["version"] == "1.0.0"
    assert "/v1/tasks/{id}/offer" not in spec["paths"]
    version_constants = [n["properties"]["protocol_version"]["const"] for n in walk(spec["components"]["schemas"]) if isinstance(n.get("properties"), dict) and isinstance(n["properties"].get("protocol_version"), dict) and "const" in n["properties"]["protocol_version"]]
    assert version_constants and set(version_constants) == {"1.0"}
    # New negative offer example: claimable task with unknown necessary upper bound.
    task_offer = resolve(spec, "#/components/schemas/TaskResourceView")
    offer = {"as_of": "2026-12-04T08:00:00Z", "claimable": True,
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
    print(f"OpenAPI: {len(operations)} operations, {checked} examples, first-release contract checked.")
    return spec

def check_kernel(event, spec):
    r = load("event-registry.json")
    m = load("kernel-state-machines.json")
    assert r["schema_version"] == event["properties"]["schema_version"]["const"] == "1.0"
    assert r["envelope"] == "event-envelope.schema.json"
    assert r["event_types"] == event["properties"]["event_type"]["enum"]
    task_states = set(spec["components"]["schemas"]["Task"]["properties"]["state"]["enum"])
    model = m["models"]["Task"]
    assert task_states == ({model["initial"]} | {s for e in model["edges"] for s in (e["from"], e["to"])})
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
    check_action_session_contract(m, spec)
    print(f"Kernel: {len(r['event_types'])} event types, {len(m['models'])} machines, {count} transitions.")
def check_action_session_contract(m, spec):
    rules = m["cross_aggregate_rules"]
    session = m["models"]["Session"]
    action = m["models"]["Action"]
    states = {session["initial"]} | {s for e in session["edges"] for s in (e["from"], e["to"])}
    assert states == set(spec["components"]["schemas"]["SessionView"]["properties"]["status"]["enum"])
    def find(model, command, source, target):
        matches = [e for e in model["edges"] if (e["command"], e["from"], e["to"]) == (command, source, target)]
        assert len(matches) == 1, (command, source, target)
        return matches[0]
    retry = rules["retry"]
    re = find(session, retry["command"], retry["session"]["from"], retry["session"]["to"])
    ae = find(action, retry["command"], retry["action"]["from"], retry["action"]["to"])
    assert (re["from"], re["to"], ae["from"], ae["to"]) == ("suspended", "open", "NOT_EXECUTED", "INTENT")
    assert retry["atomic"] and retry["dispatch"] == "persist_one_dispatch_intent"
    assert retry["on_failed_guard"] == "no_state_or_dispatch_change"
    critical = {"trusted_negative_receipt", "same_session_seq_command_digest_world_run_fence",
                "suspension_matches_resolved_action", "live_original_run_lease_grant_and_fence",
                "current_policy_and_stop_gate", "verified_pre_world_version", "prior_dispatch_fenced",
                "bounded_retry", "reserve_action"}
    assert critical <= set(retry["guard_all"])
    assert {"paired_suspended_to_open", "live_original_run_lease_grant_and_fence",
            "prior_dispatch_fenced", "reserve_action"} <= set(ae["guards"])
    assert "paired_not_executed_to_intent" in re["guards"]
    resume = rules["resume"]
    se = find(session, resume["command"], resume["session"]["from"], resume["session"]["to"])
    assert (se["from"], se["to"], resume["action_state"]) == ("suspended", "open", "COMMITTED")
    assert resume["atomic"] and resume["dispatch"] == "none"
    assert {"no_unresolved_action", "live_original_run_lease_grant_and_fence",
            "current_policy_and_stop_gate", "verified_post_world_version"} <= set(resume["guard_all"])
    assert {e["command"] for e in session["edges"] if e["to"] == "open"} == {"retry_same_command", "resume_after_reconcile"}
    assert {e["from"] for e in action["edges"] if e["command"] == "retry_same_command"} == {"NOT_EXECUTED"}
    find(action, "mark_uncertain", "INTENT", "UNKNOWN")
    find(action, "reconcile_executed", "UNKNOWN", "COMMITTED")
    find(action, "reconcile_not_executed", "UNKNOWN", "NOT_EXECUTED")
    assert rules["reconcile"]["dispatch"] == "none" and rules["reconcile"]["terminal_session_never_reopens"]
    assert set(rules["reconcile"]["allowed_session_states"]) == {"suspended", "closed", "expired"}
    assert rules["uncertainty"]["atomic"] and rules["uncertainty"]["open_session_target"] == "suspended"
    assert rules["dispatch_identity"]["transport_replay_dispatches"] is False
    assert rules["dispatch_identity"]["previous_attempt_fenced"]
    assert rules["new_session"]["new_session_id"] and rules["new_session"]["new_command_id"]
    assert rules["new_session"]["unknown_world_not_reused"]
    assert set(rules["action_identity"]) >= {"session_id", "seq", "command_id", "payload_digest", "run_id", "lease_generation", "world_ref", "before_version"}
    print("Composition: Action/Session recovery pairs, terminal fencing, replay and authority/hold guards checked (static only).")

def check_design():
    docs = CONTRACTS.parent
    plan = (docs / "15-开发任务计划.md").read_text(encoding="utf-8")
    inv = (docs / "18-系统架构不变量规范.md").read_text(encoding="utf-8")
    seq = (docs / "19-核心业务交互时序设计.md").read_text(encoding="utf-8")
    risk = (docs / "20-系统风险分析与FMEA.md").read_text(encoding="utf-8")
    tc = (docs / "06-测试用例.md").read_text(encoding="utf-8")
    tasks = {}
    def expand(field, prefix, width):
        found = set()
        pattern = rf"\b{prefix}-(\d{{{width}}})(?:[～–](\d{{{width}}}))?((?:,\d{{{width}}})*)"
        for start, end, extra in re.findall(pattern, field):
            found.update(range(int(start), int(end or start) + 1))
            found.update(int(x) for x in extra.split(",") if x)
        return found
    for line in plan.splitlines():
        if re.match(r"^\| DEV-\d{3} \|", line):
            fields = [x.strip() for x in line.strip("|").split("|")]
            assert len(fields) == 4, line
            ident = int(fields[0][4:])
            assert ident not in tasks, ident
            tasks[ident] = expand(fields[2], "DEV", 3)
    assert set(range(32)) <= set(tasks), "Existing DEV IDs missing"
    visiting, done = set(), set()
    def visit(ident):
        assert ident in tasks and ident not in visiting, f"Invalid/cyclic task dependency: {ident}"
        if ident in done:
            return
        visiting.add(ident)
        for dep in tasks[ident]:
            visit(dep)
        visiting.remove(ident)
        done.add(ident)
    for ident in tasks:
        visit(ident)
    assert 13 in tasks[21] and 26 in tasks[25] and 6 in tasks[7]
    assert 16 in tasks[24] and {19, 20, 24} <= tasks[26]
    tc_ids = {int(x) for x in re.findall(r"\bTC-(\d{2})\b", tc)}
    assert set(range(1, 36)) <= tc_ids
    inv_ids = set()
    for line in inv.splitlines():
        if re.match(r"^\| INV-\d{3} \|", line):
            fields = [x.strip() for x in line.strip("|").split("|")]
            assert len(fields) == 6, line
            ident = int(fields[0][4:])
            assert ident not in inv_ids
            inv_ids.add(ident)
            dev_refs = expand(fields[4], "DEV", 3)
            tc_refs = expand(fields[5], "TC", 2)
            assert dev_refs and dev_refs <= set(tasks), line
            assert tc_refs and tc_refs <= tc_ids, line
    assert set(range(1, 35)) <= inv_ids
    seq_ids = {int(x) for x in re.findall(r"^### SEQ-(\d{2})", seq, re.M)}
    assert set(range(1, 16)) <= seq_ids
    risk_ids = {int(x) for x in re.findall(r"^\| F-(\d{2}) \|", risk, re.M)}
    assert set(range(1, 25)) <= risk_ids
    checked = 0
    for path in [ROOT / "README.md", ROOT / "AGENTS.md", *(ROOT / "docs").rglob("*.md")]:
        for link in re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", path.read_text(encoding="utf-8")):
            if re.match(r"^(https?:|mailto:|#|<|/)", link):
                continue
            target = link.split("#", 1)[0]
            if target:
                assert (path.parent / target).exists(), f"Broken local path: {path.name}: {link}"
                checked += 1
    print(f"Design: {len(tasks)} tasks ({sum(map(len, tasks.values()))} dependency edges, acyclic), {len(inv_ids)} invariants, {len(seq_ids)} sequences, {len(risk_ids)} FMEA entries, {checked} local document links.")

def main():
    event = check_schema("event-envelope.schema.json")
    for name in ("evp-plugin.schema.json", "research-profiles.schema.json", "method-strategy.schema.json"):
        check_schema(name)
    unsupported = dict(event["examples"][0], schema_version="999")
    assert not Draft202012Validator(event).is_valid(unsupported)
    spec = check_oas()
    check_kernel(event, spec)
    check_design()
    print("Static contract checks passed. This is not runtime, security, or scientific validation.")
if __name__ == "__main__":
    main()
