"""Two independent wire clients exercise the same synthetic counter over TLS."""

import hashlib
import ipaddress
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import unescape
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
from mypy_boto3_s3 import S3Client

from eureka import arp_client
from eureka.arp_offline import create_offline_apps
from eureka.dare.arp_access import Fields
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.material_buckets import MATERIALS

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

    def authorize(
        self,
        client: httpx.Client,
        *,
        mode: str | None = None,
        max_tasks: int | None = None,
        expires_delta: timedelta | None = None,
    ) -> Fields:
        consent: Fields = json.loads(json.dumps(self.member.consent))
        if mode is not None:
            consent["mode"] = mode
        if max_tasks is not None:
            consent["limits"]["max_tasks"] = max_tasks
        if expires_delta is not None:
            consent["expires_at"] = (datetime.now(UTC) + expires_delta).isoformat()
        response = client.post(
            "/v1/authorizations/bootstrap",
            json=consent,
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


def _wait_lock_held(lock_path: Path, timeout: float = 10.0) -> None:
    import fcntl

    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if lock_path.exists():
            with lock_path.open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                fcntl.flock(lock, fcntl.LOCK_UN)
        sleep(0.02)
    raise AssertionError(f"Expected subprocess to acquire {lock_path} before timeout")


def _wait_submitted(database: str, expected: int, timeout: float = 15.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        with psycopg.connect(database) as db:
            row = db.execute("SELECT count(*) FROM task WHERE state='SUBMITTED'").fetchone()
            if row == (expected,):
                return
        sleep(0.05)
    raise AssertionError(f"Expected {expected} SUBMITTED tasks before timeout")


async def test_timed_continuous_work_two_tasks_and_empty_queue_arrival(
    network: Network, objects: tuple[S3Client, S3Client], tmp_path: Path
) -> None:
    net = network
    admin, _proxy = objects
    directory = tmp_path / "timed-terminal"
    directory.mkdir(mode=0o700)
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        assert guide.status_code == 200 and "arp_client work" in guide.text
        page = owner.get("/participate")
        assert page.status_code == 200 and 'id="max_tasks"' in page.text
        assert 'max="3"' in page.text
        scope = json.loads(
            unescape(page.text.split('<pre id="scope">', 1)[1].split("</pre>", 1)[0])
        )
        assert scope["limits"]["max_tasks"] == 1  # Static default stays valid for once mode.
        ticket = net.authorize(owner, mode="timed", max_tasks=2)
        arp_client.save(directory / "handoff.json", ticket)
    template_path = directory / "counter.json"
    template_path.write_text(
        guide.text.split("```json\n", 1)[1].split("\n```", 1)[0], encoding="utf-8"
    )
    env = {
        **os.environ,
        "ARP_ORIGIN": net.api,
        "ARP_OBJECTS": net.objects,
        "ARP_CA": str(net.cert),
        "ARP_STATE": str(directory),
    }

    reg = subprocess.run(
        [sys.executable, "-m", "eureka.arp_client", "register", "--max-tasks", "2"],
        env=env,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert reg.returncode == 0, reg.stderr.decode()
    reg_data: Fields = json.loads(reg.stdout)
    assert reg_data["authorization"]["mode"] == "timed"
    assert reg_data["authorization"]["limits"]["max_tasks"] == 2
    assert not (directory / "handoff.json").exists()

    # Launch reusable terminal worker while queue is empty; feed two distinct tasks over time.
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "eureka.arp_client",
            "work",
            "--template",
            str(template_path),
            "--poll-interval",
            "0.15",
            "--max-poll-interval",
            "0.4",
            "--idle-timeout",
            "15",
            "--revoke-on-exit",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait until the worker process holds its lock, then observe empty queue before Task 1.
        _wait_lock_held(directory / "lock")
        sleep(0.35)
        net.decide()
        _wait_submitted(net.database, 1)
        # Let worker observe empty queue again between Task 1 and Task 2.
        sleep(0.35)
        net.decide()
        _wait_submitted(net.database, 2)
        stdout, stderr = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert proc.returncode == 0, stderr
    # Desensitized output must never leak tokens or upload URLs.
    for forbidden in (ticket["bootstrap_token"], net.member.owner, "lease_token", "access_token"):
        assert forbidden not in stdout and forbidden not in stderr
    summary: Fields = json.loads(stdout)
    assert summary["mode"] == "timed"
    assert summary["authorization_id"] == ticket["authorization_id"]
    assert summary["exit_reason"] == "limit_reached"
    assert summary["tasks_completed"] == 2
    assert summary["claims_used"] == 2
    assert summary["empty_polls"] >= 1
    assert summary["model_calls"] == 0
    assert summary["revoked"] is True
    receipts = summary["receipts"]
    assert len(receipts) == 2
    assert len({r["task_id"] for r in receipts}) == 2
    assert len({r["run_id"] for r in receipts}) == 2
    assert len({r["receipt_id"] for r in receipts}) == 2
    assert all(r["state"] == "SUBMITTED" for r in receipts)

    with psycopg.connect(net.database) as db:
        assert db.execute("SELECT count(*) FROM task WHERE state='SUBMITTED'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM run WHERE state='closed'").fetchone() == (2,)
        assert db.execute(
            "SELECT count(*) FROM lease WHERE grant_id=%s AND closed_at IS NOT NULL",
            (ticket["authorization_id"],),
        ).fetchone() == (2,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)
        assert db.execute(
            "SELECT revoked_at IS NOT NULL FROM grant_record WHERE id=%s",
            (ticket["authorization_id"],),
        ).fetchone() == (True,)
        outputs = db.execute(
            """SELECT id,object_version,sha256,byte_length FROM artifact_version
               WHERE producer_run = ANY(%s) ORDER BY id""",
            ([r["run_id"] for r in receipts],),
        ).fetchall()
    assert len(outputs) == 2
    project = net.member.trial.ctx.project
    for ref, version, sha, size in outputs:
        obj = admin.get_object(Bucket=MATERIALS, Key=f"{project}/{ref}", VersionId=version)
        with closing(obj["Body"]) as body:
            raw = body.read(size + 1)
        assert raw == b'{"count":1}' and len(raw) == size
        assert hashlib.sha256(raw).hexdigest() == sha


async def test_timed_work_competition_and_lost_submit_response(
    network: Network, tmp_path: Path
) -> None:
    net = network
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        template = json.loads(guide.text.split("```json\n", 1)[1].split("\n```", 1)[0])
        ticket = net.authorize(owner, mode="timed", max_tasks=2)

    # Part A: Two concurrent contenders share the timed session and race on Task 1.
    # Exactly one wins Task 1; the loser handles 409 cleanly and claims Task 2 on arrival.
    dir_a, dir_b = tmp_path / "contender-a", tmp_path / "contender-b"
    dir_a.mkdir(mode=0o700)
    dir_b.mkdir(mode=0o700)
    arp_client.save(dir_a / "handoff.json", ticket)
    arp_client.Pilot(dir_a / "session.json", net.api, net.objects, str(net.cert)).step(
        "register", "2"
    )
    arp_client.save(dir_b / "session.json", json.loads((dir_a / "session.json").read_bytes()))
    net.decide()
    barrier = threading.Barrier(2, timeout=10)
    raced = threading.Event()

    class RacingPilot(arp_client.Pilot):
        def call(self, path: str, body: Fields | None = None, *, lease: bool = False) -> Fields:
            if path.endswith("/claim") and not raced.is_set():
                try:
                    barrier.wait()
                finally:
                    raced.set()
            return super().call(path, body, lease=lease)

    def run_contender(folder: Path) -> Fields:
        pilot = RacingPilot(folder / "session.json", net.api, net.objects, str(net.cert))
        return pilot.work(
            template,
            max_tasks=1,
            poll_interval=0.1,
            max_poll_interval=0.2,
            idle_timeout=10.0,
        )

    def trigger_second() -> None:
        _wait_submitted(net.database, 1)
        net.decide()

    feeder = threading.Thread(target=trigger_second, daemon=True)
    feeder.start()
    with ThreadPoolExecutor(2) as pool:
        res_a, res_b = list(pool.map(run_contender, (dir_a, dir_b)))
    feeder.join(timeout=15)

    assert res_a["tasks_completed"] == 1 and res_b["tasks_completed"] == 1
    assert res_a["claim_conflicts"] + res_b["claim_conflicts"] >= 1
    assert res_a["receipts"][0]["task_id"] != res_b["receipts"][0]["task_id"]
    arp_client.Pilot(dir_a / "session.json", net.api, net.objects, str(net.cert)).step(
        "revoke", None
    )
    with psycopg.connect(net.database) as db:
        assert db.execute("SELECT count(*) FROM task WHERE state='SUBMITTED'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM lease").fetchone() == (2,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)


async def test_timed_work_lost_submit_reply_recovers_and_continues(
    network: Network, tmp_path: Path
) -> None:
    net = network
    directory = tmp_path / "lost-reply"
    directory.mkdir(mode=0o700)
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        template = json.loads(guide.text.split("```json\n", 1)[1].split("\n```", 1)[0])
        ticket = net.authorize(owner, mode="timed", max_tasks=2)
    arp_client.save(directory / "handoff.json", ticket)
    pilot = arp_client.Pilot(directory / "session.json", net.api, net.objects, str(net.cert))
    pilot.step("register", "2")
    net.decide()

    original = arp_client.exchange
    dropped = [False]

    def drop_first_submit(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        data = original(base, path, method, headers, raw, ca)
        if path.endswith("/submit") and not dropped[0]:
            dropped[0] = True
            raise ConnectionError("simulated lost submit reply")
        return data

    def feed_second() -> None:
        _wait_submitted(net.database, 1)
        sleep(0.15)
        net.decide()

    feeder = threading.Thread(target=feed_second, daemon=True)
    feeder.start()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(arp_client, "exchange", drop_first_submit)
        summary = pilot.work(
            template,
            poll_interval=0.1,
            max_poll_interval=0.2,
            idle_timeout=10.0,
            revoke_on_exit=True,
        )
    feeder.join(timeout=15)

    assert dropped[0] is True
    assert summary["exit_reason"] == "limit_reached"
    assert summary["tasks_completed"] == 2
    assert summary["claims_used"] == 2
    assert summary["retries"] >= 1
    assert summary["revoked"] is True
    assert len({r["task_id"] for r in summary["receipts"]}) == 2
    assert len({r["receipt_id"] for r in summary["receipts"]}) == 2
    with psycopg.connect(net.database) as db:
        assert db.execute("SELECT count(*) FROM task WHERE state='SUBMITTED'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM lease").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM run WHERE state='closed'").fetchone() == (2,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)


async def test_timed_work_interrupt_timeout_renew_revocation_and_once_mode(
    network: Network, tmp_path: Path
) -> None:
    net = network
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        template = json.loads(guide.text.split("```json\n", 1)[1].split("\n```", 1)[0])

    # 1. Idle timeout & SIGTERM interruption in real subprocess on empty queue.
    dir_idle = tmp_path / "idle-and-sigterm"
    dir_idle.mkdir(mode=0o700)
    template_path = dir_idle / "counter.json"
    template_path.write_text(json.dumps(template), encoding="utf-8")
    with client_at(net) as owner:
        ticket_idle = net.authorize(owner, mode="timed", max_tasks=2)
    arp_client.save(dir_idle / "handoff.json", ticket_idle)
    env = {
        **os.environ,
        "ARP_ORIGIN": net.api,
        "ARP_OBJECTS": net.objects,
        "ARP_CA": str(net.cert),
        "ARP_STATE": str(dir_idle),
    }
    res_idle = subprocess.run(
        [
            sys.executable,
            "-m",
            "eureka.arp_client",
            "work",
            "--template",
            str(template_path),
            "--max-tasks",
            "2",
            "--poll-interval",
            "0.1",
            "--max-poll-interval",
            "0.2",
            "--idle-timeout",
            "0.35",
        ],
        env=env,
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )
    assert res_idle.returncode == 0, res_idle.stderr
    idle_summary: Fields = json.loads(res_idle.stdout)
    assert idle_summary["exit_reason"] == "idle_timeout"
    assert idle_summary["empty_polls"] >= 1
    assert idle_summary["model_calls"] == 0

    # Reuse the SAME registered session, then send SIGTERM during empty-queue wait.
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "eureka.arp_client",
            "work",
            "--template",
            str(template_path),
            "--poll-interval",
            "0.1",
            "--max-poll-interval",
            "0.3",
            "--idle-timeout",
            "30",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_lock_held(dir_idle / "lock")
        sleep(0.2)
        proc.send_signal(signal.SIGTERM)
        out_sig, err_sig = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0, err_sig
    assert json.loads(out_sig)["exit_reason"] == "interrupted"

    # 2. Proactive token renewal + Task 1 completion + owner revocation mid-session.
    pilot_idle = arp_client.Pilot(dir_idle / "session.json", net.api, net.objects, str(net.cert))
    old_token = pilot_idle.state["token"]
    pilot_idle.state["token_expires_at"] = (datetime.now(UTC) + timedelta(seconds=10)).isoformat()
    pilot_idle.persist()
    net.decide()

    def revoke_after_first() -> None:
        _wait_submitted(net.database, 1)
        sleep(0.25)
        with client_at(net) as owner_client:
            resp = owner_client.post(
                f"/v1/authorizations/{ticket_idle['authorization_id']}/revoke",
                json={"reason": "withdraw"},
                headers={
                    "Authorization": "Bearer " + net.member.owner,
                    "Idempotency-Key": uuid4().hex,
                },
            )
            test_arp.check(resp, 200, "Revocation")

    revoker = threading.Thread(target=revoke_after_first, daemon=True)
    revoker.start()
    rev_summary = pilot_idle.work(
        template, poll_interval=0.1, max_poll_interval=0.2, idle_timeout=15.0
    )
    revoker.join(timeout=15)
    assert pilot_idle.state["token"] != old_token
    assert rev_summary["tasks_completed"] == 1
    assert rev_summary["exit_reason"] == "revoked"
    assert rev_summary["revoked"] is True

    # 3. Single-task once mode preserved via work (completes Task 2 and stops without claiming more).
    dir_once = tmp_path / "once-mode"
    dir_once.mkdir(mode=0o700)
    with client_at(net) as owner:
        ticket_once = net.authorize(owner, mode="once", max_tasks=1)
    arp_client.save(dir_once / "handoff.json", ticket_once)
    once_pilot = arp_client.Pilot(dir_once / "session.json", net.api, net.objects, str(net.cert))
    once_pilot.step("register", None)
    net.decide()
    once_summary = once_pilot.work(
        template, poll_interval=0.1, idle_timeout=5.0, revoke_on_exit=True
    )
    assert once_summary["mode"] == "once"
    assert once_summary["exit_reason"] == "once_completed"
    assert once_summary["tasks_completed"] == 1
    assert once_summary["claims_used"] == 1
    assert once_summary["revoked"] is True
    with psycopg.connect(net.database) as db:
        assert db.execute("SELECT count(*) FROM task WHERE state='SUBMITTED'").fetchone() == (2,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)


async def test_timed_work_lease_release_on_stop_and_server_expiry(
    network: Network, tmp_path: Path
) -> None:
    net = network
    with client_at(net) as owner:
        guide = owner.get("/join.md")
        template = json.loads(guide.text.split("```json\n", 1)[1].split("\n```", 1)[0])
        ticket = net.authorize(owner, mode="timed", max_tasks=2)

    # 1. Interrupt during an active lease (after claim, before submit) releases the lease cleanly.
    dir_rel = tmp_path / "release-on-interrupt"
    dir_rel.mkdir(mode=0o700)
    arp_client.save(dir_rel / "handoff.json", ticket)
    stop_event = threading.Event()
    pilot = arp_client.Pilot(
        dir_rel / "session.json", net.api, net.objects, str(net.cert), stop_event=stop_event
    )
    pilot.step("register", "2")
    net.decide()
    original = arp_client.exchange

    def interrupt_after_claim(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        data = original(base, path, method, headers, raw, ca)
        if path.endswith("/claim"):
            stop_event.set()
        return data

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(arp_client, "exchange", interrupt_after_claim)
        summary = pilot.work(template, poll_interval=0.1, idle_timeout=5.0, revoke_on_exit=True)
    assert summary["exit_reason"] == "interrupted"
    assert summary["tasks_completed"] == 0
    assert summary["released_receipt"]["state"] == "FAILED"
    assert summary["revoked"] is True
    with psycopg.connect(net.database) as db:
        assert db.execute(
            "SELECT count(*) FROM lease WHERE grant_id=%s AND closed_at IS NOT NULL",
            (ticket["authorization_id"],),
        ).fetchone() == (1,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)

    # 2. Server-side grant expiry mid-session stops promptly without claiming any task.
    dir_exp = tmp_path / "server-expiry"
    dir_exp.mkdir(mode=0o700)
    with client_at(net) as owner:
        ticket_exp = net.authorize(owner, mode="timed", max_tasks=2)
    arp_client.save(dir_exp / "handoff.json", ticket_exp)
    exp_pilot = arp_client.Pilot(dir_exp / "session.json", net.api, net.objects, str(net.cert))
    exp_pilot.step("register", "2")
    with psycopg.connect(net.database) as db:
        db.execute(
            "UPDATE grant_record SET expires_at=clock_timestamp() WHERE id=%s",
            (ticket_exp["authorization_id"],),
        )
    exp_summary = exp_pilot.work(template, poll_interval=0.1, idle_timeout=5.0)
    assert exp_summary["exit_reason"] == "revoked"
    assert exp_summary["tasks_completed"] == 0
    assert exp_summary["claims_used"] == 0
