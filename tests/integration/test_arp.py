"""ARP 1.0 simulated participant, using HTTPS ASGI origins and real PG/object storage."""

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import yaml  # type: ignore[import-untyped]
from alembic import command
from alembic.config import Config
from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]
from mypy_boto3_s3 import S3Client

from eureka.arp_offline import create_offline_apps
from eureka.arp_sessions import OfflineSessions, RunDelegation
from eureka.dare.arp import OfflineARP
from eureka.dare.arp_access import Enrollment, Fields, digest
from eureka.dare.domain.authority import DenyFact, VerifiedReceipt
from eureka.dare.materials import MaterialStore
from eureka.dare.postgres_decisions import PostgresDecisions
from eureka.dare.postgres_execution import PostgresExecution
from eureka.material_buckets import MATERIALS, QUARANTINE

from .authority_support import next_command
from .test_decisions import Trial, discover, trial
from .test_migration_heads import snapshot

CONTRACT = next(Path("docs").rglob("openapi.yaml"))
ORIGIN, OBJECTS = "https://arp.test", "https://objects.test"
SPEC = yaml.safe_load(CONTRACT.read_text("utf-8"))
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class OfflineLedger:
    """Independent, test-only append-once deny receipt store; faults can be injected."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.available = True

    def append_and_verify(self, fact: DenyFact) -> VerifiedReceipt:
        if not self.available:
            raise ConnectionError("offline ledger unavailable")
        path = self.root / fact.id.hex
        try:
            with path.open("x") as f:
                f.write(fact.sha256)
        except FileExistsError:
            pass
        assert path.read_text() == fact.sha256
        return VerifiedReceipt(fact.id, fact.sha256, fact.id)


def check(response: httpx.Response, status: int, schema: str) -> Fields:
    assert response.status_code == status, response.text
    data: Fields = response.json()
    Draft202012Validator(
        {"components": SPEC["components"], "$ref": "#/components/schemas/" + schema},
        format_checker=FormatChecker(),
    ).validate(data)
    assert response.headers["cache-control"] == "no-store"
    return data


@dataclass
class Participant:
    client: httpx.AsyncClient
    objects: httpx.AsyncClient
    host: OfflineARP
    ledger: OfflineLedger
    trial: Trial
    owner: str
    consent: Fields
    registration: Fields

    async def post(
        self, path: str, token: str, body: Fields, key: str | None = None, proof: str | None = None
    ) -> httpx.Response:
        headers = {"Authorization": "Bearer " + token, "Idempotency-Key": key or uuid4().hex}
        if proof:
            headers["X-Lease-Token"] = proof
        return await self.client.post(path, headers=headers, json=body)

    async def join(self) -> tuple[str, str]:
        boot = check(
            await self.post("/v1/authorizations/bootstrap", self.owner, self.consent),
            201,
            "Bootstrap",
        )
        key = uuid4().hex

        async def register() -> Fields:
            return check(
                await self.post(
                    "/v1/agents/register", boot["bootstrap_token"], self.registration, key
                ),
                201,
                "Registration",
            )

        a, b = await asyncio.gather(register(), register())
        assert a == b
        assert (
            check(
                await self.post("/v1/agents/register", boot["bootstrap_token"], self.registration),
                401,
                "Error",
            )["code"]
            == "INVALID_CREDENTIAL"
        )
        return a["access_token"], a["authorization_id"]


@pytest.fixture
async def participant(
    database: str,
    objects: tuple[S3Client, S3Client],
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> AsyncIterator[Participant]:
    admin, proxy = objects

    def public_object(project: UUID, source: UUID) -> tuple[str, str, int]:
        raw = b'{"observation":1}'
        result = admin.put_object(
            Bucket=MATERIALS, Key=f"{project}/{source}", Body=raw, ContentType="application/json"
        )
        return result["VersionId"], hashlib.sha256(raw).hexdigest(), len(raw)

    controlled = getattr(request, "param", None) == "controlled"
    t = trial(
        database,
        (2, 2) if controlled else (1, 1),
        units_for_step=("action", "world_tick") if controlled else ("actions", "seconds"),
        public_object=public_object,
    )
    ctx = t.ctx
    agent = uuid4()
    with psycopg.connect(database) as db:
        db.execute("INSERT INTO actor VALUES (%s,%s,'agent',false,false)", (agent, uuid4()))
        db.execute(
            "INSERT INTO agent VALUES (%s,%s,'offline','1','{}',ARRAY['observe'],'offline')",
            (agent, ctx.actor),
        )
        db.execute(
            """INSERT INTO budget_account(project_id,id,kind,scope_ref,unit_ref,precision_digits,window_ref,
            starts_at,ends_at,limit_units) VALUES (%s,%s,'actor_slot',%s,'slot',0,%s,'-infinity','infinity',1)""",
            (ctx.project, uuid4(), agent, uuid4()),
        )
        db.execute("UPDATE executor_profile SET online=false WHERE grant_id=%s", (ctx.grant,))
    limits = {
        "max_tasks": 1,
        "max_concurrent_tasks": 1,
        "max_runtime_seconds": 60,
        "max_actions": 6,
        "max_upload_bytes": 1024,
        "resource_caps": [
            {"unit_ref": "actions", "maximum": 6},
            {"unit_ref": "seconds", "maximum": 50},
        ],
    }
    owner = secrets.token_urlsafe()
    member = Enrollment(
        ctx,
        digest(owner),
        agent,
        t.research.policy,
        {**limits, "max_tasks": 3},
        ("counter",),
        "material@1",
        "store@1",
        uuid4(),
        {"input": "fixed", "grader": "fresh"},
        ("p1", "p2"),
    )
    ledger = OfflineLedger(tmp_path)
    host = OfflineARP(
        database,
        member,
        MaterialStore(proxy, QUARANTINE, MATERIALS),
        ledger,
        secrets.token_urlsafe(40),
        frozenset({"fixture"}),
    )
    api, storage = create_offline_apps(host, CONTRACT, ORIGIN, OBJECTS)
    consent = dict(
        project_id=str(ctx.project),
        policy_version=str(member.policy),
        mode="once",
        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        scopes=["tasks:read", "tasks:work"],
        limits=limits,
        allowed_tools=["counter"],
        data_scope=dict(
            policy_ref="material@1",
            destination_ref="store@1",
            input_mode="public_inputs",
            allowed_artifact_kinds=["structured_observation"],
        ),
    )
    registration = dict(
        protocol_version="1.0",
        client_name="offline",
        client_version="1",
        capabilities=["observe", "isolated_validation"],
        tools=["counter"],
        limits=limits,
    )
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url=ORIGIN) as client,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=storage), base_url=OBJECTS) as bucket,
    ):
        yield Participant(client, bucket, host, ledger, t, owner, consent, registration)


@pytest.mark.parametrize("database", ["m008_arp"], indirect=True)
async def test_arp_history_survives_session_merge(database: str, participant: Participant) -> None:
    p = participant
    token, _ = await p.join()
    PostgresDecisions(database).decide(next_command(p.trial.ctx, 0))
    tasks = check(
        await p.client.get("/v1/tasks", headers={"Authorization": "Bearer " + token}),
        200,
        "TaskPage",
    )
    task = tasks["items"][0]
    route = "/v1/tasks/" + task["task_id"] + "/claim"
    body = {"expected_version": task["row_version"], "policy_version": task["policy_version"]}
    key = uuid4().hex
    lease = check(await p.post(route, token, body, key), 201, "Lease")
    binding = lease["binding"]
    check(
        await p.post(
            "/v1/leases/" + binding["lease_id"] + "/heartbeat",
            token,
            binding,
            proof=lease["lease_token"],
        ),
        200,
        "Lease",
    )
    tables = (
        "arp_consent",
        "arp_attempt",
        "arp_token",
        "arp_receipt",
        "lease",
        "run",
        "reservation",
        "domain_event",
    )
    with psycopg.connect(database) as db:
        before = snapshot(db, tables)
        assert all(before.values())
    command.upgrade(Config("alembic.ini"), "head")
    with psycopg.connect(database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("m024_arp_activity",)
        ]
        assert db.execute("SELECT to_regclass('session_plan') IS NOT NULL").fetchone() == (True,)
        upgraded = snapshot(db, tables)
        assert all(row[-1] is None for row in upgraded["arp_consent"])
        upgraded["arp_consent"] = [row[:-1] for row in upgraded["arp_consent"]]
        assert upgraded == before
    assert check(await p.post(route, token, body, key), 201, "Lease") == lease
    # Remove only the empty session branch. Its downgrade must keep Task.Started.
    command.downgrade(Config("alembic.ini"), "m008_sessions@m007_decisions")
    with psycopg.connect(database) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [("m008_arp",)]
        assert snapshot(db, tables) == before
    command.upgrade(Config("alembic.ini"), "head")


@pytest.mark.parametrize("participant", ["controlled"], indirect=True)
@pytest.mark.parametrize("lose_receipt", [False, True], ids=["committed", "uncertain"])
async def test_delegated_session_protocol(
    database: str, participant: Participant, lose_receipt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = participant
    ctx = p.trial.ctx
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE executor_profile SET online=true,kind='controlled_program' WHERE grant_id=%s",
            (ctx.grant,),
        )
        db.execute("""INSERT INTO session_plan SELECT project_id,policy_id,id::text,'counter@1',2,2
                    FROM research_template WHERE task_type IN ('p1','p2')""")
    PostgresDecisions(database).decide(next_command(ctx, 0))
    execution = PostgresExecution(database)
    ctx, claim = discover(execution, ctx)
    attempt = execution.claim(ctx, claim).attempt
    secret = secrets.token_urlsafe()
    delegation = RunDelegation(
        ctx,
        claim.workflow,
        claim.task,
        attempt,
        digest(secret),
        datetime.now(UTC) + timedelta(minutes=5),
    )
    expired = secrets.token_urlsafe()
    expired_run = replace(
        delegation,
        attempt=replace(attempt, run=uuid4()),
        executor_digest=digest(expired),
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    other = secrets.token_urlsafe()
    other_run = replace(
        delegation, attempt=replace(attempt, run=uuid4()), executor_digest=digest(other)
    )
    sessions = OfflineSessions(
        database, ctx.project, secrets.token_bytes(32), (delegation, other_run, expired_run)
    )
    app, _ = create_offline_apps(p.host, CONTRACT, ORIGIN, OBJECTS, sessions=sessions)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        p = replace(p, client=client)
        route = "/v1/sessions"
        binding = {
            "run_id": str(attempt.run),
            "lease_id": str(attempt.lease),
            "fencing_token": attempt.generation,
        }
        body = {"binding": binding, "task_id": str(claim.task), "world_ref": "counter@1"}
        key = uuid4().hex
        assert (
            check(await p.post(route, p.owner, body), 401, "Error")["code"] == "INVALID_CREDENTIAL"
        )
        assert (
            check(
                await p.post(
                    route,
                    expired,
                    {**body, "binding": {**binding, "run_id": str(expired_run.attempt.run)}},
                ),
                401,
                "Error",
            )["code"]
            == "INVALID_CREDENTIAL"
        )
        assert (
            check(
                await p.post(
                    route,
                    secret,
                    {**body, "binding": {**binding, "fencing_token": attempt.generation + 1}},
                ),
                410,
                "Error",
            )["code"]
            == "STALE_LEASE"
        )
        assert (
            check(await p.post(route, secret, {**body, "task_id": str(uuid4())}), 404, "Error")[
                "code"
            ]
            == "NOT_FOUND"
        )
        assert (
            check(
                await p.post(route, secret, {**body, "checkpoint_ref": str(uuid4())}), 422, "Error"
            )["code"]
            == "CHECKPOINT_INVALID"
        )
        grant = check(await p.post(route, secret, body, key), 201, "SessionGrant")
        assert check(await p.post(route, secret, body, key), 201, "SessionGrant") == grant
        assert check(await p.post(route, secret, body), 409, "Error")["code"] == "VERSION_CONFLICT"
        sid, token = grant["session_id"], grant["session_token"]
        route += "/" + sid
        headers = {"Authorization": "Bearer " + token}
        duplicated = [("Authorization", "Bearer " + token), ("Authorization", "Bearer " + secret)]
        assert (
            check(await client.get(route, headers=duplicated), 400, "Error")["code"]
            == "BAD_REQUEST"
        )
        initial = check(await client.get(route, headers=headers), 200, "SessionView")
        assert initial["observation"] == {"position": 0} and initial["next_action_seq"] == 1
        assert check(await client.get(route, headers=headers), 200, "SessionView") == initial
        assert (
            check(await client.get("/v1/sessions/" + str(uuid4()), headers=headers), 404, "Error")[
                "code"
            ]
            == "NOT_FOUND"
        )
        assert (
            check(
                await client.get(route, headers={"Authorization": "Bearer " + token + "0"}),
                401,
                "Error",
            )["code"]
            == "INVALID_CREDENTIAL"
        )
        action = {"action_seq": 1, "session_id": sid, "action": {"delta": 1}}
        path = route + "/actions"
        assert (
            check(await p.post(path, secret, action), 401, "Error")["code"] == "INVALID_CREDENTIAL"
        )
        assert (
            check(await p.post(path, token, {**action, "session_id": str(uuid4())}), 400, "Error")[
                "code"
            ]
            == "BAD_REQUEST"
        )
        assert (
            check(await p.post(path, token, {**action, "action_seq": 2}), 409, "Error")["code"]
            == "ACTION_SEQUENCE"
        )
        assert (
            check(await p.post(path, token, {**action, "action": {"delta": 99}}), 422, "Error")[
                "code"
            ]
            == "SCHEMA_INVALID"
        )
        key = uuid4().hex
        if lose_receipt:
            from eureka.dare.domain.authority import CommandContext
            from eureka.dare.postgres_sessions import PostgresSessions

            send = PostgresSessions._send

            def lose_after_execution(
                host: PostgresSessions, ctx: CommandContext, sid: UUID, command: UUID, attempt: int
            ) -> None:
                send(host, ctx, sid, command, attempt)
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(PostgresSessions, "_send", lose_after_execution)
                assert (
                    check(await p.post(path, token, action, key), 409, "Error")["code"]
                    == "EXECUTION_UNCERTAIN"
                )
            for retry in (key, uuid4().hex):
                assert (
                    check(await p.post(path, token, action, retry), 409, "Error")["code"]
                    == "EXECUTION_UNCERTAIN"
                )
            with psycopg.connect(database) as db:
                assert db.execute(
                    "SELECT (SELECT count(*) FROM action_dispatch),(SELECT count(*) FROM world_report),state FROM experiment_action"
                ).fetchone() == (1, 1, "UNKNOWN")
            assert (
                check(await client.get(route, headers=headers), 200, "SessionView")["status"]
                == "suspended"
            )
            return
        receipt = check(await p.post(path, token, action, key), 200, "ActionReceipt")
        assert receipt["observation"] == {"position": 1}
        assert check(await p.post(path, token, action, key), 200, "ActionReceipt") == receipt
        assert check(await p.post(path, token, action), 200, "ActionReceipt") == receipt
        assert (
            check(
                await p.post(path, token, {**action, "action": {"delta": -1}}, key), 409, "Error"
            )["code"]
            == "IDEMPOTENCY_MISMATCH"
        )
        assert (
            check(await p.post(path, token, {**action, "action": {"delta": -1}}), 409, "Error")[
                "code"
            ]
            == "ACTION_SEQUENCE"
        )
        close = {"binding": binding, "reason": "completed"}
        assert (
            check(await p.post(route + "/close", token, close), 401, "Error")["code"]
            == "INVALID_CREDENTIAL"
        )
        assert (
            check(
                await p.post(
                    route + "/close",
                    other,
                    {**close, "binding": {**binding, "run_id": str(other_run.attempt.run)}},
                ),
                404,
                "Error",
            )["code"]
            == "NOT_FOUND"
        )
        key = uuid4().hex
        closed = check(await p.post(route + "/close", secret, close, key), 200, "SessionView")
        assert closed["status"] == "closed"
        assert (
            check(await p.post(route + "/close", secret, close, key), 200, "SessionView") == closed
        )
        assert (
            check(await p.post(path, token, {**action, "action_seq": 2}), 410, "Error")["code"]
            == "STALE_SESSION"
        )
        assert (await p.post(route + "/retry", secret, action)).status_code == 404
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT (SELECT count(*) FROM action_dispatch),(SELECT count(*) FROM world_report),(SELECT count(*) FROM experiment_action)"
            ).fetchone() == (1, 1, 1)
            assert db.execute("SELECT state FROM run WHERE id=%s", (attempt.run,)).fetchone() == (
                "running",
            )
            db.execute(
                "UPDATE grant_record SET expires_at=clock_timestamp() WHERE id=%s", (ctx.grant,)
            )
        assert check(await client.get(route, headers=headers), 403, "Error")["code"] == "REVOKED"


async def test_join_refusal_identity_and_expiry(database: str, participant: Participant) -> None:
    p = participant
    join = await p.client.get("/join.md")
    assert (
        join.status_code == 200
        and "text/markdown" in join.headers["content-type"]
        and "撤销" in join.text
    )
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM arp_consent").fetchone() == (0,)
    path = "/v1/authorizations/bootstrap"
    assert (
        check(await p.post(path, "unknown", p.consent), 401, "Error")["code"]
        == "INVALID_CREDENTIAL"
    )
    refused: list[tuple[Fields, int]] = [
        ({"project_id": str(uuid4())}, 404),
        ({"scopes": ["research:read"]}, 403),
        ({"surprise": 1}, 422),
    ]
    for change, status in refused:
        assert check(await p.post(path, p.owner, {**p.consent, **change}), status, "Error")
    response = await p.client.post(
        path,
        headers={
            "Authorization": "Bearer " + p.owner,
            "Idempotency-Key": uuid4().hex,
            "Content-Type": "application/json",
        },
        content=b'{"project_id":"a","project_id":"b"}',
    )
    assert check(response, 400, "Error")["code"] == "BAD_REQUEST"
    key = uuid4().hex
    first = check(await p.post(path, p.owner, p.consent, key), 201, "Bootstrap")
    assert first == check(await p.post(path, p.owner, p.consent, key), 201, "Bootstrap")
    assert (
        check(await p.post(path, p.owner, {**p.consent, "mode": "timed"}, key), 409, "Error")[
            "code"
        ]
        == "IDEMPOTENCY_MISMATCH"
    )
    assert (
        check(
            await p.post(
                "/v1/agents/register",
                first["bootstrap_token"],
                {**p.registration, "protocol_version": "0.9"},
            ),
            422,
            "Error",
        )["code"]
        == "UNSUPPORTED_VERSION"
    )
    token, gid = await p.join()
    headers = {"Authorization": "Bearer " + token}
    assert check(
        await p.client.get("/v1/projects/" + str(uuid4()) + "/policy", headers=headers),
        404,
        "Error",
    )
    assert check(
        await p.client.get(f"/v1/projects/{p.trial.ctx.project}/policy", headers=headers),
        200,
        "Policy",
    )
    assert check(
        await p.post(
            "/v1/agents/renew", token, {"agent_id": str(uuid4()), "authorization_id": gid}
        ),
        404,
        "Error",
    )
    renewed = check(
        await p.post(
            "/v1/agents/renew",
            token,
            {"agent_id": str(p.host.member.agent), "authorization_id": gid},
        ),
        200,
        "Registration",
    )
    assert renewed["access_token"] != token
    with psycopg.connect(database) as db:
        db.execute(
            "UPDATE arp_token SET expires_at=clock_timestamp() WHERE digest=%s", (digest(token),)
        )
    assert check(await p.client.get("/v1/tasks", headers=headers), 401, "Error")
    assert (await p.client.post("/v1/sessions")).status_code == 404


@pytest.mark.parametrize("submit", [True, False], ids=["submit", "release"])
async def test_ordinary_round_trip(database: str, participant: Participant, submit: bool) -> None:
    p = participant
    if not submit:
        p.consent.update(mode="timed", limits={**p.consent["limits"], "max_tasks": 3})
    token, gid = await p.join()
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT claim_limit FROM grant_record WHERE id=%s", (gid,)
        ).fetchone() == (1,)
    headers = {"Authorization": "Bearer " + token}
    assert check(await p.client.get("/v1/tasks", headers=headers), 200, "TaskPage") == {"items": []}
    PostgresDecisions(database).decide(next_command(p.trial.ctx, 0))
    tasks = check(await p.client.get("/v1/tasks", headers=headers), 200, "TaskPage")["items"]
    assert len(tasks) == 1 and tasks[0]["resources"]["claimable"]
    task = tasks[0]
    route = "/v1/tasks/" + task["task_id"]
    body = {"expected_version": task["row_version"], "policy_version": task["policy_version"]}
    key = uuid4().hex
    r1, r2 = await asyncio.gather(
        p.post(route + "/claim", token, body, key), p.post(route + "/claim", token, body)
    )
    assert sorted([r1.status_code, r2.status_code]) == [201, 409]
    winner = r1 if r1.status_code == 201 else r2
    lease = check(winner, 201, "Lease")
    assert lease == check(
        await p.post(route + "/claim", token, body, winner.request.headers["Idempotency-Key"]),
        201,
        "Lease",
    )
    binding = lease["binding"]
    proof = lease["lease_token"]
    read_key = uuid4().hex
    context_headers = {
        **headers,
        "Idempotency-Key": read_key,
        "X-Lease-Id": binding["lease_id"],
        "X-Fencing-Token": str(binding["fencing_token"]),
        "X-Lease-Token": proof,
    }
    assert check(
        await p.client.get(
            route + "/context", headers={**context_headers, "X-Lease-Token": "x" * 32}
        ),
        403,
        "Error",
    )
    context = check(
        await p.client.get(route + "/context", headers=context_headers), 200, "TaskContext"
    )
    assert [i["content"] for i in context["items"]] == ['{"observation":1}']
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM arp_receipt WHERE key=%s", (read_key,)
        ).fetchone() == (0,)
    lease_path = "/v1/leases/" + binding["lease_id"]
    assert (
        check(await p.post(lease_path + "/heartbeat", token, binding, proof=proof), 200, "Lease")[
            "binding"
        ]
        == binding
    )
    if submit:
        raw = b'{"count":1}'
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
        ticket = check(
            await p.post("/v1/artifacts/init", token, init, proof=proof), 201, "UploadTicket"
        )
        put_headers = {"If-None-Match": "*", "Content-Type": "application/json"}
        assert (
            await p.objects.put(
                ticket["upload_url"], headers={**put_headers, **headers}, content=raw
            )
        ).status_code == 400
        assert (
            await p.objects.put(ticket["upload_url"], headers=put_headers, content=raw)
        ).status_code == 201
        assert (
            await p.objects.put(ticket["upload_url"], headers=put_headers, content=raw)
        ).status_code == 412
        provenance = {
            k: "fixture"
            for k in (
                "sample_origin_ref",
                "batch_ref",
                "group_ref",
                "subject_config_ref",
                "execution_team_ref",
                "environment_ref",
            )
        }
        submission = dict(
            binding=binding,
            outcome="observed",
            reason="completed",
            output_schema_ref=task["output_schema_ref"],
            artifact_refs=[ticket["artifact_ref"]],
            provenance={
                **provenance,
                "kind": "original",
                "first_observed_at": datetime.now(UTC).isoformat(),
                "shared_conditions": [],
            },
        )
        path, body, status = route + "/submit", submission, 202
    else:
        path, body, status = lease_path + "/release", dict(binding=binding, reason="user_stop"), 200
    key = uuid4().hex
    receipt = check(await p.post(path, token, body, key, proof), status, "Receipt")
    assert receipt["state"] == ("SUBMITTED" if submit else "FAILED")
    assert check(await p.post(path, token, body, key, proof), status, "Receipt") == receipt
    assert (
        check(await p.client.get(route, headers=headers), 200, "Task")["last_receipt_id"]
        == receipt["receipt_id"]
    )
    assert check(await p.post(lease_path + "/heartbeat", token, binding, proof=proof), 410, "Error")
    assert (
        check(await p.client.get(route + "/context", headers=context_headers), 410, "Error")["code"]
        == "STALE_LEASE"
    )
    if not submit:
        PostgresDecisions(database).decide(next_command(p.trial.ctx, 1))
        with psycopg.connect(database) as db:
            assert db.execute(
                "SELECT count(*) FROM research_permit WHERE state='ISSUED'"
            ).fetchone() == (0,)
    revoke = "/v1/authorizations/" + gid + "/revoke"
    assert (
        check(await p.post(revoke, p.owner, {"reason": "withdraw"}), 200, "Revocation")[
            "authorization_id"
        ]
        == gid
    )
    assert check(await p.post(path, token, body, key, proof), 403, "Error")["code"] == "REVOKED"
    with psycopg.connect(database) as db:
        assert db.execute(
            "SELECT count(*) FROM research_permit WHERE state='CONSUMED'"
        ).fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM run WHERE state='closed'").fetchone() == (1,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)


@pytest.mark.parametrize("barrier", ["lease", "grant", "withdraw"])
async def test_expiry_and_revocation_during_work(
    database: str, participant: Participant, barrier: str
) -> None:
    p = participant
    token, grant = await p.join()
    other, other_grant = await p.join()
    headers = {"Authorization": "Bearer " + token}
    PostgresDecisions(database).decide(next_command(p.trial.ctx, 0))
    task = check(await p.client.get("/v1/tasks", headers=headers), 200, "TaskPage")["items"][0]
    claim = {"expected_version": task["row_version"], "policy_version": task["policy_version"]}
    path = "/v1/tasks/" + task["task_id"] + "/claim"
    key = uuid4().hex
    lease = check(await p.post(path, token, claim, key), 201, "Lease")
    binding = lease["binding"]
    heartbeat = "/v1/leases/" + binding["lease_id"] + "/heartbeat"
    assert check(await p.post(heartbeat, other, binding, proof=lease["lease_token"]), 404, "Error")
    assert check(
        await p.post(
            "/v1/authorizations/" + other_grant + "/revoke", token, {"reason": "withdraw"}
        ),
        404,
        "Error",
    )
    if barrier == "withdraw":
        p.ledger.available = False
        revoke = "/v1/authorizations/" + grant + "/revoke"
        assert check(await p.post(revoke, token, {"reason": "withdraw"}), 503, "Error")
        assert check(await p.post(path, token, claim, key), 403, "Error")["code"] == "REVOKED"
        p.ledger.available = True
        check(await p.post(revoke, p.owner, {"reason": "withdraw"}), 200, "Revocation")
    else:
        with psycopg.connect(database) as db:
            if barrier == "lease":
                db.execute(
                    "UPDATE lease SET issued_at=clock_timestamp()-interval '1 minute',expires_at=clock_timestamp() WHERE id=%s",
                    (binding["lease_id"],),
                )
            else:
                db.execute(
                    "UPDATE grant_record SET expires_at=clock_timestamp() WHERE id=%s", (grant,)
                )
    assert check(
        await p.post(heartbeat, token, binding, proof=lease["lease_token"]),
        410 if barrier == "lease" else 403,
        "Error",
    )["code"] == ("STALE_LEASE" if barrier == "lease" else "REVOKED")
    from eureka.dare.postgres_execution import PostgresExecution

    assert PostgresExecution(database).recover_one(next_command(p.trial.ctx, 0))
    with psycopg.connect(database) as db:
        assert db.execute("SELECT count(*) FROM lease WHERE closed_at IS NULL").fetchone() == (0,)
        assert db.execute("SELECT sum(held) FROM budget_account").fetchone() == (0,)
