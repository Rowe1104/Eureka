"""Wire acceptance for the normal Compose entry point. Runs on the Actions host."""

import json
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from html import unescape
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
from typing import cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from eureka.arp_client import Data, Pilot, Refused, Stopped, save


def race_claim(path: Path, api: str, objects: str, task: str, template: Data) -> Data:
    """Two connections share a synthetic consent but send distinct claim intents."""
    ready = Barrier(2, timeout=15)

    class Contender(Pilot):
        def call(self, route: str, body: Data | None = None, *, lease: bool = False) -> Data:
            if route.endswith("/claim"):
                ready.wait()
                claimed = super().call(route, body, lease=lease)
                self.state["acceptance_claim"] = {
                    "run_id": claimed["binding"]["run_id"],
                    "expires_at": claimed["expires_at"],
                }
                return claimed
            return super().call(route, body, lease=lease)

    def claim(directory: str) -> Data | None:
        local = Path(directory) / "session.json"
        save(local, json.loads(path.read_bytes()))
        pilot = Contender(local, api, objects, environ["ARP_CA"])
        try:
            assert pilot.run(task, template)["task_id"] == task
        except Refused as exc:
            if exc.status != 409:
                raise
            return None
        return pilot.state

    with (
        TemporaryDirectory() as first,
        TemporaryDirectory() as second,
        ThreadPoolExecutor(2) as pool,
    ):
        winners = [state for state in pool.map(claim, (first, second)) if state is not None]
    assert len(winners) == 1
    save(path, winners[0])
    claimed, receipt = winners[0]["acceptance_claim"], winners[0]["receipt"]
    assert receipt["run_id"] == claimed["run_id"]
    assert datetime.fromisoformat(receipt["committed_at"]) < datetime.fromisoformat(
        claimed["expires_at"]
    )
    print("M4 wire claim: two distinct intents, one winner, one HTTP 409")
    print("Counter committed in the original claim window")
    return cast(Data, receipt)


def request(
    url: str, *, code: int = 200, payload: Data | None = None, token: str = "", origin: str = ""
) -> bytes:
    headers = {"Content-Type": "application/json", "Idempotency-Key": uuid4().hex}
    if token:
        headers["Authorization"] = "Bearer " + token
    if origin:
        headers["Origin"] = origin
    tls = ssl.create_default_context(cafile=environ["ARP_CA"]) if url.startswith("https:") else None
    req = Request(
        url, data=json.dumps(payload).encode() if payload is not None else None, headers=headers
    )
    try:
        with urlopen(req, context=tls, timeout=10) as response:
            assert response.status == code, (response.status, code, url)
            return bytes(response.read())
    except HTTPError as exc:
        with exc:
            assert exc.code == code, (exc.code, code, url, exc.read(1000).decode(errors="replace"))
            return bytes(exc.read())


def main(phase: str) -> None:
    api, objects, web = (environ[k] for k in ("ARP_ORIGIN", "ARP_OBJECTS", "EUREKA_WEB_ORIGIN"))
    root = Path(environ["ARP_STATE"])
    if phase == "stopped":
        browser = (root / "browser").read_text().strip()
        request(
            web + "/workspace", token=browser, origin=web, payload={"view": "timeline"}, code=403
        )
        print("M4 stopped: the previously authorized Studio credential was refused")
        return
    for base in (api, objects):
        assert json.loads(request(base + "/healthz")) == {"status": "ok"}
        assert json.loads(request(base + "/readyz")) == {"status": "ready"}
    request(objects + "/join.md", code=404)
    request(api + "/workspace", code=404, payload={"view": "entry"})
    request(web + "/workspace", token="bad", origin=web, payload={"view": "entry"}, code=401)
    browser = (root / "browser").read_text().strip()
    request(web + "/workspace", token=browser, origin=objects, payload={"view": "entry"}, code=403)

    def workspace(view: str) -> Data:
        return cast(
            Data,
            json.loads(
                request(web + "/workspace", token=browser, origin=web, payload={"view": view})
            ),
        )

    entry = workspace("entry")
    assert entry["landing"] == "timeline"
    assert workspace("timeline")["project_id"] == entry["project_id"]

    if phase == "persisted":
        prior = json.loads((root / "session.json").read_bytes())
        assert entry["project_id"] == prior["project"]
        request(api + "/v1/tasks", token=prior["revoked_token"], code=403)
        assert workspace("operations")["pending_validation_count"] == 1
        print(
            "M1 persisted: same authenticated project and submitted task, withdrawn credential denied"
        )
        return

    guide = request(api + "/join.md").decode()
    assert objects in guide and "arp_client run TASK_ID" in guide
    template = json.loads(guide.split("```json\n", 1)[1].split("\n```", 1)[0])
    page = request(api + "/participate").decode()
    consent = json.loads(unescape(page.split('<pre id="scope">', 1)[1].split("</pre>", 1)[0]))
    assert consent["project_id"] == entry["project_id"]
    consent.update(mode="once", expires_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat())
    owner = (root / "owner").read_text().strip()
    ticket = json.loads(
        request(api + "/v1/authorizations/bootstrap", code=201, token=owner, payload=consent)
    )
    save(root / "handoff.json", {**ticket, "origin": api})
    path = root / "session.json"

    def step(action: str, arg: str | None = None) -> Data:
        return Pilot(path, api, objects, environ["ARP_CA"]).step(action, arg)

    step("register")
    deadline = monotonic() + 30
    while True:
        tasks = [row for row in step("list")["items"] if row["resources"]["claimable"]]
        if tasks or monotonic() >= deadline:
            break
        sleep(0.5)
    assert len(tasks) == 1, workspace("operations")
    task = tasks[0]["task_id"]
    pilot = Pilot(path, api, objects, environ["ARP_CA"])
    for bad, diagnostic in (
        ({**template, "artifact": {"count": "1"}}, "Artifact"),
        ({**template, "submit": {**template["submit"], "reason": "free text"}}, "reason"),
        (
            {
                **template,
                "submit": {
                    **template["submit"],
                    "provenance": {**template["submit"]["provenance"], "batch_ref": "unknown"},
                },
            },
            "provenance",
        ),
        ({**template, "submit": {**template["submit"], "schema_ref": "wrong"}}, "template"),
    ):
        before = path.read_bytes()
        try:
            pilot.run(task, bad)
        except Stopped as exc:
            assert diagnostic in str(exc)
        else:
            raise AssertionError("Bad recipe accepted")
        assert path.read_bytes() == before
    print("Counter preflight rejected four malformed templates before claim")
    receipt = race_claim(path, api, objects, task, template)
    assert receipt["state"] == "SUBMITTED"
    assert Pilot(path, api, objects, environ["ARP_CA"]).run(task, template) == receipt
    before = json.loads(path.read_bytes())
    assert step("revoke")["authorization_id"] == ticket["authorization_id"]
    request(api + "/v1/tasks", token=before["token"], code=403)
    save(path, {"project": entry["project_id"], "revoked_token": before["token"]})
    save(root / "submission.json", receipt)
    print(
        f"M1 submitted: project={entry['project_id']} task={task} "
        f"receipt={receipt['receipt_id']} state=SUBMITTED; authorization withdrawn"
    )


if __name__ == "__main__":
    main(sys.argv[1])
