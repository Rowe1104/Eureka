"""Two independent wire clients exercise the same synthetic counter over TLS."""

import hashlib
import ipaddress
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from eureka import arp_client
from eureka.arp_offline import create_offline_apps
from eureka.dare.arp_access import Fields
from eureka.dare.postgres_decisions import PostgresDecisions

from . import test_arp
from .authority_support import next_command

pytestmark = pytest.mark.anyio
arp_member = test_arp.participant
anyio_backend = test_arp.anyio_backend


@dataclass
class Network:
    api: str
    objects: str
    cert: Path
    member: test_arp.Participant
    database: str

    def decide(self) -> None:
        PostgresDecisions(self.database).decide(next_command(self.member.trial.ctx, 0))

    def authorize(self, client: httpx.Client) -> Fields:
        response = client.post(
            "/v1/authorizations/bootstrap",
            json=self.member.consent,
            headers={
                "Authorization": "Bearer " + self.member.owner,
                "Idempotency-Key": uuid4().hex,
            },
        )
        result = test_arp.check(response, 201, "Bootstrap")
        return {**result, "origin": self.api}


@pytest.fixture
def network(
    database: str, arp_member: test_arp.Participant, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[Network]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Eureka disposable loopback")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    ca, pem = tmp_path / "ca.pem", tmp_path / "server.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    live = request.config.pluginmanager.getplugin("arp-live-fixture")
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(2)]
        for i, sock in enumerate(sockets):
            sock.bind((live.bind_host, 18443 + i) if live else ("127.0.0.1", 0))
        api, objects = [f"https://127.0.0.1:{sock.getsockname()[1]}" for sock in sockets]
        apps = create_offline_apps(arp_member.host, test_arp.CONTRACT, api, objects)
        servers = []
        for app, sock in zip(apps, sockets, strict=True):
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    ssl_certfile=str(ca),
                    ssl_keyfile=str(pem),
                    access_log=False,
                    log_level="critical",
                    proxy_headers=False,
                )
            )
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            servers.append(server)
            stack.callback(thread.join, 5)
            stack.callback(setattr, server, "should_exit", True)
        end = monotonic() + 10
        while not all(server.started for server in servers):
            if monotonic() > end:
                pytest.fail("TLS fixture unavailable")
            sleep(0.02)
        yield Network(api, objects, ca, arp_member, database)


def client_at(net: Network) -> httpx.Client:
    import ssl

    return httpx.Client(
        base_url=net.api, verify=ssl.create_default_context(cafile=str(net.cert)), trust_env=False
    )


async def test_published_counter_command(network: Network, tmp_path: Path) -> None:
    net = network
    directory = tmp_path / "published-client"
    directory.mkdir(mode=0o700)
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        assert guide.status_code == 200
        arp_client.save(directory / "handoff.json", net.authorize(owner))
    (directory / "counter.json").write_text(
        guide.text.split("```json\n", 1)[1].split("\n```", 1)[0], encoding="utf-8"
    )
    env = {
        **os.environ,
        "ARP_ORIGIN": net.api,
        "ARP_OBJECTS": net.objects,
        "ARP_CA": str(net.cert),
        "ARP_STATE": str(directory),
    }

    def command(action: str, task_id: str = "") -> Fields:
        line = next(
            line
            for line in guide.text.splitlines()
            if line.split()[0:4] == ["python", "-m", "eureka.arp_client", action]
        )
        _, *args = shlex.split(
            line.replace("TASK_ID", task_id).replace("$ARP_STATE", str(directory))
        )
        result = subprocess.run(
            [sys.executable, *args], env=env, capture_output=True, check=False, timeout=40
        )
        assert result.returncode == 0, result.stderr.decode()
        response: Fields = json.loads(result.stdout)
        return response

    command("register")
    net.decide()
    (task,) = command("list")["items"]
    receipt = command("run", task["task_id"])
    assert receipt["state"] == "SUBMITTED"
    assert receipt["task_id"] == task["task_id"]
    command("revoke")


@pytest.mark.parametrize("submit", [True, False], ids=["submit", "return"])
async def test_reference_client(network: Network, tmp_path: Path, submit: bool) -> None:
    net = network
    directory = tmp_path / "client"
    directory.mkdir(mode=0o700)
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        assert (
            guide.status_code == 200
            and net.objects in guide.text
            and "arp_client register" in guide.text
        )
        page = owner.get("/participate")
        assert (
            page.status_code == 200
            and "确认授权" in page.text
            and "no-store" in page.headers["cache-control"]
        )
        template = json.loads(guide.text.split("```json\n", 1)[1].split("\n```", 1)[0])
        arp_client.save(directory / "handoff.json", net.authorize(owner))

    def step(action: str, arg: str | None = None) -> Fields:
        # New client process state on every step. Only files in this directory survive.
        return arp_client.Pilot(directory / "state", net.api, net.objects, str(net.cert)).step(
            action, arg
        )

    assert step("register")["authorization"]["allowed_tools"] == ["counter"]
    assert not (directory / "handoff.json").exists()
    net.decide()
    (task,) = step("list")["items"]
    if submit:
        # Drop a committed reply once, then recover from the pre-dispatch disk journal.
        original = arp_client.exchange

        def disconnect(
            base: str,
            path: str,
            method: str,
            headers: dict[str, str],
            raw: bytes | None,
            ca: str | None,
        ) -> bytes:
            data = original(base, path, method, headers, raw, ca)
            if path.endswith("/submit"):
                raise ConnectionError("response lost")
            return data

        def run() -> Fields:
            return arp_client.Pilot(directory / "state", net.api, net.objects, str(net.cert)).run(
                task["task_id"], template
            )

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(arp_client, "exchange", disconnect)
            with pytest.raises(ConnectionError):
                run()
        receipt = run()
        assert receipt["state"] == "SUBMITTED"
        assert run() == receipt
    else:
        assert step("claim", task["task_id"])["task_id"] == task["task_id"]
        items = step("context")["items"]
        assert [i["content"] for i in items] == ['{"observation":1}']
        assert step("heartbeat")["expires_at"]
        step("stop")
        with pytest.raises(arp_client.Stopped, match="Session stopped"):
            step("heartbeat")
        receipt = step("release")
        assert receipt["state"] == "FAILED"
    with pytest.raises(arp_client.Stopped, match="Session stopped"):
        step("list")
    assert step("revoke")["authorization_id"]
    with psycopg.connect(net.database) as db:
        assert db.execute("SELECT count(*) FROM run WHERE state='closed'").fetchone() == (1,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)
        if submit:
            assert db.execute(
                "SELECT run_id::text FROM receipt WHERE event_id=%s", (receipt["receipt_id"],)
            ).fetchone() == (receipt["run_id"],)


@pytest.mark.parametrize("submit", [True, False], ids=["submit", "return"])
async def test_direct_https(network: Network, submit: bool) -> None:
    net = network
    with client_at(net) as api:
        assert api.get("/join.md").status_code == 200
        ticket = net.authorize(api)

        def post(path: str, token: str, body: Fields, proof: str = "") -> httpx.Response:
            headers = {"Authorization": "Bearer " + token, "Idempotency-Key": uuid4().hex}
            if proof:
                headers["X-Lease-Token"] = proof
            return api.post(path, json=body, headers=headers)

        registration = {
            **net.member.registration,
            "client_name": "direct-httpx",
            "capabilities": ["observe"],
        }
        registered = test_arp.check(
            post("/v1/agents/register", ticket["bootstrap_token"], registration),
            201,
            "Registration",
        )
        token = registered["access_token"]
        headers = {"Authorization": "Bearer " + token}
        net.decide()
        (task,) = api.get("/v1/tasks", headers=headers).json()["items"]
        path = "/v1/tasks/" + task["task_id"]
        claim = {"expected_version": task["row_version"], "policy_version": task["policy_version"]}
        lease = test_arp.check(post(path + "/claim", token, claim), 201, "Lease")
        proof, binding = lease["lease_token"], lease["binding"]
        ctx = api.get(
            path + "/context",
            headers={
                **headers,
                "X-Lease-Id": binding["lease_id"],
                "X-Lease-Token": proof,
                "X-Fencing-Token": str(binding["fencing_token"]),
            },
        )
        items = test_arp.check(ctx, 200, "TaskContext")["items"]
        assert [i["content"] for i in items] == ['{"observation":1}']
        lease_path = "/v1/leases/" + binding["lease_id"]
        test_arp.check(post(lease_path + "/heartbeat", token, binding, proof), 200, "Lease")
        if submit:
            raw = json.dumps({"count": len(items)}, separators=(",", ":")).encode()
            init = dict(
                binding=binding,
                task_id=task["task_id"],
                artifact_kind="structured_observation",
                destination_ref="store@1",
                media_type="application/json",
                byte_length=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                schema_ref=task["output_schema_ref"],
            )
            for change, status in (
                ({"artifact_kind": "diagnostic_log"}, 403),
                ({"destination_ref": "unapproved"}, 403),
            ):
                refused = post("/v1/artifacts/init", token, {**init, **change}, proof)
                assert refused.status_code == status
            dest = test_arp.check(
                post("/v1/artifacts/init", token, init, proof), 201, "UploadTicket"
            )
            assert dest["upload_url"].startswith(net.objects + "/objects/")
            assert (
                api.put(
                    dest["upload_url"],
                    content=raw,
                    headers={"If-None-Match": "*", "Content-Type": "application/json"},
                ).status_code
                == 201
            )
            provenance = dict.fromkeys(
                (
                    "sample_origin_ref",
                    "batch_ref",
                    "group_ref",
                    "subject_config_ref",
                    "execution_team_ref",
                    "environment_ref",
                ),
                "fixture",
            )
            result = post(
                path + "/submit",
                token,
                dict(
                    binding=binding,
                    outcome="observed",
                    reason="completed",
                    artifact_refs=[dest["artifact_ref"]],
                    output_schema_ref=task["output_schema_ref"],
                    provenance={
                        **provenance,
                        "kind": "original",
                        "first_observed_at": datetime.now(UTC).isoformat(),
                        "shared_conditions": ["fixture"],
                    },
                ),
                proof,
            )
            receipt = test_arp.check(result, 202, "Receipt")
        else:
            receipt = test_arp.check(
                post(
                    lease_path + "/release",
                    token,
                    {"binding": binding, "reason": "user_stop"},
                    proof,
                ),
                200,
                "Receipt",
            )
        assert api.get(path, headers=headers).json()["last_receipt_id"] == receipt["receipt_id"]
        test_arp.check(
            post(
                "/v1/authorizations/" + registered["authorization_id"] + "/revoke",
                net.member.owner,
                {"reason": "withdraw"},
            ),
            200,
            "Revocation",
        )
        assert api.get(path, headers=headers).status_code == 403
