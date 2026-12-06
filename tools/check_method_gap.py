"""Verify the private method gap report against stored receipts and S3 versions."""

import hashlib
import json
import sys
from uuid import UUID

from jsonschema import Draft202012Validator

from eureka.dare.domain.authority import Rejected
from eureka.dare.postgres_methods import PostgresMethods
from eureka.private_runtime import Deployment
from eureka.private_study import Study
from eureka.synthetic_proposer import SyntheticProposer

(gap,) = json.loads(sys.argv[1])
schema = json.loads(sys.argv[2])
candidate = gap["candidate"]
Draft202012Validator(schema).validate(candidate)
assert gap["status"] == "missing_method"
assert gap["snapshot"] is None
assert candidate["missing_capability"] == "recover_configuration"
assert candidate["intent_ref"] == gap["intent"]
assert candidate["source_refs"] == [ref["id"] for ref in gap["source_versions"]]
assert candidate["max_runtime_seconds"] == 60
assert {b["unit_ref"]: b["maximum"] for b in candidate["budget_bounds"]} == {
    "action": 2,
    "world_tick": 2,
}

deployment = Deployment.load()
study = Study(deployment, SyntheticProposer())
observation = gap["observation"]
(source,) = gap["source_versions"]
artifact = observation["artifact"]
for item in (source, artifact):
    version, raw = study.material("researcher", UUID(item["id"]))
    assert (version, hashlib.sha256(raw.encode()).hexdigest()) == (item["version"], item["sha256"])
    if item is artifact:
        assert json.loads(raw) == {"count": 7}
    else:
        assert json.loads(raw)["current_config"] == "unknown"

ctx = deployment.config.context("researcher")
receipt = study.proposal_receipt(ctx, UUID(gap["proposal_event"]))
assert str(receipt.proposal) == gap["proposal"]
assert [(name, str(intent), status) for name, intent, status in receipt.steps] == [
    ("recover_configuration", gap["intent"], "missing_method")
]
assert candidate["claim_revision_ref"] in {f"{lead}:1" for lead in receipt.leads}
assert gap["template"] == str(deployment.config.ref("study/template/recover_configuration"))
assert observation["method"] == str(deployment.config.ref("study/method/observe"))

methods = PostgresMethods(deployment.connections.pg)
try:
    methods.decide(
        deployment.config.context("approve", "check missing-method admission", 1),
        UUID(candidate["proposal_ref"]),
        "admit",
        "isolated acceptance checks that the unbound candidate cannot be admitted",
    )
except Rejected as exc:
    assert str(exc) == "forbidden"
else:
    raise AssertionError("admitted a method proposal without a registered spec")

print("M6-04 PASS method proposal schema, versioned S3 bytes, proposal receipt and admission gate")
