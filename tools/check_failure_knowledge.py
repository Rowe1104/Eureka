"""Exercise the private HTTPS API from the isolated Compose runner, without exporting secrets."""

import json
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from eureka.dare.domain.authority import Denial
from eureka.dare.postgres_claims import PostgresClaims
from eureka.private_config import CA
from eureka.private_runtime import Deployment, port

deployment = Deployment.load()
config = deployment.config
tls = ssl.create_default_context(cafile=str(CA))
revision = UUID(sys.argv[1])


def request(path: str, status: int = 200) -> dict:
    req = Request(
        "https://127.0.0.1:8443/v1/" + path,
        headers={
            "Authorization": "Bearer " + config.staff_token.get_secret_value(),
            # The socket is in the API container but the private origin uses the published port.
            "Host": f"127.0.0.1:{port('ARP_PORT')}",
        },
    )
    try:
        response = urlopen(req, context=tls, timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.status == status, (path, response.status, response.read())
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response)


def workspace(status: int = 200, **filters: str) -> dict:
    req = Request(
        "https://private-workspace:8443/workspace",
        data=json.dumps({"view": "knowledge", **filters}).encode(),
        headers={
            "Authorization": "Bearer " + config.browser_code.get_secret_value(),
            "Content-Type": "application/json",
        },
    )
    try:
        response = urlopen(req, context=tls, timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        assert response.status == status, (response.status, response.read())
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response)


source = config.ref("study/source")
search = "knowledge?" + urlencode({"source_ref": str(source)})
items = {item["scope"]: item for item in request(search)["items"]}
counterexample = items["private paired counter / counterexample"]
inconclusive = items["private paired counter / inconclusive"]
assert counterexample["revision_ref"] == str(revision)
assert counterexample["claim_ref"] == inconclusive["claim_ref"]
assert len(counterexample["source_refs"]) == 3
assert len(inconclusive["source_refs"]) == 4
judgment = request("judgments?claim_ref=" + inconclusive["claim_ref"])["items"]
assert len(judgment) == 1 and judgment[0]["record"]["assessment"] == "inconclusive"
historical = request(f"records/{revision}")
before = workspace(ref=str(revision))
assert before["retracted_at"] is None
assert set(counterexample["source_refs"]) < set(historical["source_refs"])
assert (
    judgment[0]["judgment_ref"] in request(f"records/{inconclusive['revision_ref']}")["source_refs"]
)
unknown = uuid4()
assert request(f"knowledge?source_ref={unknown}")["items"] == []
request(f"records/{unknown}", 404)

claims = PostgresClaims(deployment.connections.pg)
retraction = claims.retract_knowledge(
    config.context("researcher", "M6 acceptance retract knowledge"),
    revision,
    "synthetic withdrawal",
)
assert request(search)["items"] == [inconclusive]
assert request(f"records/{revision}") == historical
assert workspace(source_ref=str(source))["items"] == [inconclusive]
withdrawn = workspace(ref=str(revision))
assert (
    withdrawn.pop("retracted_at") and withdrawn.pop("retraction_reason") == "synthetic withdrawal"
)
assert {k: v for k, v in before.items() if not k.startswith("retract")} == withdrawn
print(f"M6 knowledge withdrawal={retraction} history={revision}")

fact = claims.begin_denial(
    config.context("manager", "M6 acceptance revoke reader", expected=1),
    Denial.REVOKE,
    config.ref("staff/grant"),
)
claims.confirm_denial(fact, deployment.ledger.append_and_verify(fact))
assert request(search, 403)["code"] == "REVOKED"
assert request(f"records/{revision}", 403)["code"] == "REVOKED"
assert workspace(403, source_ref=str(source))["code"] == "REVOKED"
assert workspace(403, ref=str(revision))["code"] == "REVOKED"
print(f"M6 reader grant revoked={config.ref('staff/grant')} query=403 record=403")
