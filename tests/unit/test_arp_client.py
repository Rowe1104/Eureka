import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from eureka import arp_client

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="Reference CLI uses POSIX private storage"
)


def _guide_template() -> dict[str, Any]:
    guide = Path(arp_client.__file__).with_name("join.md").read_text("utf-8")
    template: dict[str, Any] = json.loads(guide.split("```json\n", 1)[1].split("\n```", 1)[0])
    return template


def _timed_consent(
    *,
    mode: str = "timed",
    max_tasks: int = 3,
    expires_delta: timedelta = timedelta(minutes=10),
    destination: str = "@DEST@",
) -> dict[str, Any]:
    return {
        "mode": mode,
        "expires_at": (datetime.now(UTC) + expires_delta).isoformat(),
        "allowed_tools": ["counter"],
        "data_scope": {
            "policy_ref": "material@1",
            "destination_ref": destination,
            "input_mode": "public_inputs",
            "allowed_artifact_kinds": ["structured_observation"],
        },
        "limits": {
            "max_tasks": max_tasks,
            "max_concurrent_tasks": 1,
            "max_actions": 6,
            "max_upload_bytes": 1024,
            "max_runtime_seconds": 60,
            "resource_caps": [
                {"unit_ref": "actions", "maximum": 6},
                {"unit_ref": "seconds", "maximum": 50},
            ],
        },
    }


@pytest.mark.parametrize("invalid", ["count", "limit", "reason", "provenance", "schema"])
def test_counter_rejects_invalid_recipe_before_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    template = _guide_template()
    client.state["consent"] = {
        "data_scope": {"destination_ref": "@DEST@"},
        "limits": {"max_upload_bytes": 10 if invalid == "limit" else 1024},
    }
    if invalid == "count":
        template["artifact"]["count"] = 1
    elif invalid == "reason":
        template["submit"]["reason"] = "free text"
    elif invalid == "provenance":
        template["submit"]["provenance"]["sample_origin_ref"] = "unapproved"
    elif invalid == "schema":
        template["upload"]["output_schema_ref"] = template["upload"].pop("schema_ref")

    def no_network(*args: object, **kwargs: object) -> bytes:
        pytest.fail("Recipe validation must precede network access")

    monkeypatch.setattr(arp_client, "exchange", no_network)
    with pytest.raises(arp_client.Stopped):
        client.run("00000000-0000-4000-8000-000000000000", template)
    assert not client.path.exists()


def test_registration_requires_private_handoff(tmp_path: Path) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    handoff = tmp_path / "handoff.json"
    handoff.write_text("synthetic placeholder")
    handoff.chmod(0o644)
    with pytest.raises(arp_client.Stopped, match="owner-only"):
        client.step("register", None)
    assert not client.path.exists()


def test_stop_between_upload_and_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        consent={"limits": {"max_upload_bytes": 100}},
        task={"output_schema_ref": "pilot"},
        observed_at="2026-01-01T00:00:00Z",
        ticket={
            "method": "PUT",
            "content_type": "application/json",
            "byte_length": 11,
            "upload_url": "https://objects.test/objects/test",
            "artifact_ref": "test",
        },
    )
    calls = []

    def stop_after_put(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        assert raw == b'{"count":1}' and set(headers) == {"If-None-Match", "Content-Type"}
        calls.append((base, path, method))
        (tmp_path / "stopped").touch()
        return b""

    monkeypatch.setattr(arp_client, "exchange", stop_after_put)
    with pytest.raises(arp_client.Stopped, match="Session stopped"):
        client.submit("/v1/tasks/test", 1, {})
    assert calls == [("https://objects.test", "/objects/test", "PUT")]
    assert json.loads(client.path.read_bytes())["uploaded"]


def test_upload_enforces_approved_origin(tmp_path: Path) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        consent={"limits": {"max_upload_bytes": 100}},
        task={"output_schema_ref": "pilot"},
        ticket={"upload_url": "https://unapproved.test/object"},
    )
    with pytest.raises(arp_client.Stopped, match="Object ticket outside approved scope"):
        client.submit("/v1/tasks/test", 1, {})


def test_work_rejects_invalid_recipe_before_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "origin": "https://arp.test",
                "authorization_id": "00000000-0000-4000-8000-000000000001",
                "bootstrap_token": "tok",
            }
        )
    )
    handoff.chmod(0o600)
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    bad = _guide_template()
    bad["artifact"]["count"] = 2

    def no_network(*args: object, **kwargs: object) -> bytes:
        pytest.fail("Invalid recipe must fail before registration")

    monkeypatch.setattr(arp_client, "exchange", no_network)
    with pytest.raises(arp_client.Stopped, match="Artifact"):
        client.work(bad)
    assert handoff.exists()
    assert not client.path.exists()


def test_work_empty_queue_backoff_and_idle_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=_timed_consent(),
        claims_used=0,
        receipts=[],
    )
    clock = [0.0]
    sleeps: list[float] = []
    polls: list[str] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(round(seconds, 4))
        clock[0] += seconds

    def empty_queue(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        assert method == "GET" and path == "/v1/tasks"
        polls.append(path)
        return b'{"items": []}'

    monkeypatch.setattr(arp_client, "monotonic", fake_monotonic)
    monkeypatch.setattr(arp_client, "exchange", empty_queue)
    summary = client.work(
        _guide_template(),
        poll_interval=0.5,
        max_poll_interval=2.0,
        idle_timeout=4.0,
        sleep_fn=fake_sleep,
    )
    assert summary["exit_reason"] == "idle_timeout"
    assert summary["tasks_completed"] == 0
    assert summary["model_calls"] == 0
    assert summary["empty_polls"] == len(polls)
    # Exponential backoff 0.5 -> 1.0 -> 2.0 -> 0.5 (clamped to remaining idle_timeout)
    assert sleeps == [0.5, 1.0, 2.0, 0.5]


def test_work_proactive_renew_and_pagination_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="old-token",
        token_expires_at=(datetime.now(UTC) + timedelta(seconds=10)).isoformat(),
        consent=_timed_consent(expires_delta=timedelta(minutes=20)),
        claims_used=0,
        receipts=[],
    )
    seen: list[tuple[str, str, str]] = []
    page2_conflicts = [0]

    def fake_exchange(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        seen.append((method, path, headers["Authorization"]))
        if path == "/v1/agents/renew":
            return json.dumps(
                {
                    "access_token": "fresh-token",
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                }
            ).encode()
        if path == "/v1/tasks":
            return json.dumps({"items": [], "next_cursor": "1.abc"}).encode()
        if path.startswith("/v1/tasks?cursor="):
            if page2_conflicts[0] == 0:
                page2_conflicts[0] += 1
                raise arp_client.Refused(409, "VERSION_CONFLICT")
            return b'{"items": []}'
        pytest.fail(f"Unexpected path {path}")

    monkeypatch.setattr(arp_client, "exchange", fake_exchange)
    summary = client.work(_guide_template(), idle_timeout=0.0)
    assert summary["exit_reason"] == "idle_timeout"
    assert client.state["token"] == "fresh-token"
    assert seen[0] == ("POST", "/v1/agents/renew", "Bearer old-token")
    assert seen[1] == ("GET", "/v1/tasks", "Bearer fresh-token")
    assert seen[2] == ("GET", "/v1/tasks?cursor=1.abc", "Bearer fresh-token")
    assert seen[3] == ("GET", "/v1/tasks", "Bearer fresh-token")
    assert seen[4] == ("GET", "/v1/tasks?cursor=1.abc", "Bearer fresh-token")


def test_work_expired_authorization_exits_without_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        consent=_timed_consent(expires_delta=timedelta(seconds=-1)),
        claims_used=0,
        receipts=[],
    )

    def no_network(*args: object, **kwargs: object) -> bytes:
        pytest.fail("Expired authorization must stop before network calls")

    monkeypatch.setattr(arp_client, "exchange", no_network)
    summary = client.work(_guide_template(), idle_timeout=10.0)
    assert summary["exit_reason"] == "expired"
    assert summary["tasks_completed"] == 0


def test_work_interrupt_releases_active_lease_but_preserves_pending_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case 1: Active lease before submit -> release cleanly on interrupt.
    stop = threading.Event()
    stop.set()
    client = arp_client.Pilot(
        tmp_path / "session1.json",
        "https://arp.test",
        "https://objects.test",
        None,
        stop_event=stop,
    )
    task_id = "00000000-0000-4000-8000-000000000010"
    lease_id = "00000000-0000-4000-8000-000000000020"
    run_id = "00000000-0000-4000-8000-000000000030"
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        consent=_timed_consent(),
        task={"task_id": task_id, "output_schema_ref": "schema@1"},
        lease={
            "task_id": task_id,
            "lease_token": "proof",
            "binding": {"lease_id": lease_id, "run_id": run_id, "fencing_token": 1},
        },
        claims_used=1,
    )
    released_paths: list[str] = []

    def fake_release(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        released_paths.append(path)
        return json.dumps(
            {
                "receipt_id": "00000000-0000-4000-8000-000000000099",
                "task_id": task_id,
                "run_id": run_id,
                "state": "FAILED",
                "committed_at": datetime.now(UTC).isoformat(),
                "row_version": 2,
            }
        ).encode()

    monkeypatch.setattr(arp_client, "exchange", fake_release)
    summary = client.work(_guide_template())
    assert summary["exit_reason"] == "interrupted"
    assert released_paths == [f"/v1/leases/{lease_id}/release"]
    assert summary["released_receipt"]["state"] == "FAILED"

    # Case 2: Pending submit -> must NOT release (preserves submit idempotency).
    client2 = arp_client.Pilot(
        tmp_path / "session2.json",
        "https://arp.test",
        "https://objects.test",
        None,
        stop_event=stop,
    )
    client2.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        consent=_timed_consent(),
        task={"task_id": task_id, "output_schema_ref": "schema@1"},
        lease={
            "task_id": task_id,
            "lease_token": "proof",
            "binding": {"lease_id": lease_id, "run_id": run_id, "fencing_token": 1},
        },
        pending={"path": f"/v1/tasks/{task_id}/submit", "body": {"x": 1}, "key": "k1"},
        claims_used=1,
    )

    def no_release(*args: object, **kwargs: object) -> bytes:
        pytest.fail("Pending submit must not trigger lease release")

    monkeypatch.setattr(arp_client, "exchange", no_release)
    summary2 = client2.work(_guide_template())
    assert summary2["exit_reason"] == "interrupted"
    assert "released_receipt" not in summary2
    assert client2.state["pending"]["key"] == "k1"


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (401, "INVALID_CREDENTIAL", "credential_expired"),
        (403, "REVOKED", "revoked"),
        (410, "STALE_LEASE", "lease_expired"),
    ],
)
def test_work_fatal_http_statuses_stop_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, code: str, expected: str
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=_timed_consent(),
        claims_used=0,
        receipts=[],
    )

    def fail_http(*args: object, **kwargs: object) -> bytes:
        raise arp_client.Refused(status, code)

    monkeypatch.setattr(arp_client, "exchange", fail_http)
    summary = client.work(_guide_template(), idle_timeout=5.0)
    assert summary["exit_reason"] == expected
    assert (tmp_path / "stopped").exists()


def test_participate_template_preserves_once_and_exposes_timed_limit() -> None:
    page = Path(arp_client.__file__).with_name("participate.html").read_text("utf-8")
    assert 'id="mode"' in page and 'value="timed"' in page
    assert 'id="max_tasks"' in page and 'max="@MAX_TASKS@"' in page
    assert 'id="scope"' in page and "@SCOPE@" in page


def test_work_rechecks_max_duration_before_claiming_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    consent = _timed_consent(max_tasks=2)
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=consent,
        claims_used=0,
        receipts=[],
    )
    clock = [0.0]
    task_id = "00000000-0000-4000-8000-000000000011"

    def fake_exchange(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        if path == "/v1/tasks":
            # Simulate a slow list response that exceeds max_duration=1.0s.
            clock[0] += 2.0
            return json.dumps(
                {
                    "items": [
                        {
                            "task_id": task_id,
                            "row_version": 1,
                            "policy_version": "p1",
                            "output_schema_ref": "schema@1",
                            "allowed_tools": ["counter"],
                            "required_data_scope": consent["data_scope"],
                            "resources": {"claimable": True, "reason_code": "eligible"},
                        }
                    ]
                }
            ).encode()
        pytest.fail(f"Must not inspect or claim candidate after max_duration elapsed: {path}")

    monkeypatch.setattr(arp_client, "monotonic", lambda: clock[0])
    monkeypatch.setattr(arp_client, "exchange", fake_exchange)
    summary = client.work(_guide_template(), max_duration=1.0, idle_timeout=10.0)
    assert summary["exit_reason"] == "timeout"
    assert summary["tasks_completed"] == 0
    assert summary["claims_used"] == 0


def test_work_revoke_on_exit_runs_on_exception_and_preserves_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    grant_id = "00000000-0000-4000-8000-000000000001"
    task_id = "00000000-0000-4000-8000-000000000012"
    lease_id = "00000000-0000-4000-8000-000000000022"
    run_id = "00000000-0000-4000-8000-000000000032"
    consent = _timed_consent(max_tasks=2)
    client.state.update(
        grant=grant_id,
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=consent,
        claims_used=0,
        receipts=[],
    )
    called_paths: list[str] = []

    def fake_exchange(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        called_paths.append(path)
        if path == "/v1/tasks":
            return json.dumps(
                {
                    "items": [
                        {
                            "task_id": task_id,
                            "row_version": 1,
                            "policy_version": "p1",
                            "output_schema_ref": "schema@1",
                            "allowed_tools": ["counter"],
                            "required_data_scope": consent["data_scope"],
                            "resources": {"claimable": True, "reason_code": "eligible"},
                        }
                    ]
                }
            ).encode()
        if path == f"/v1/tasks/{task_id}":
            return json.dumps(
                {
                    "task_id": task_id,
                    "row_version": 1,
                    "policy_version": "p1",
                    "output_schema_ref": "schema@1",
                    "allowed_tools": ["counter"],
                    "required_data_scope": consent["data_scope"],
                    "resources": {"claimable": True, "reason_code": "eligible"},
                }
            ).encode()
        if path == f"/v1/tasks/{task_id}/claim":
            return json.dumps(
                {
                    "task_id": task_id,
                    "expires_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                    "context_ref": run_id,
                    "input_refs": ["ref1"],
                    "lease_token": "proof",
                    "binding": {"lease_id": lease_id, "run_id": run_id, "fencing_token": 1},
                }
            ).encode()
        if path == f"/v1/tasks/{task_id}/context":
            # Truncated manifest triggers Stopped after lease claim.
            return json.dumps(
                {
                    "task_id": task_id,
                    "run_id": run_id,
                    "context_ref": run_id,
                    "truncated": True,
                    "items": [],
                }
            ).encode()
        if path == f"/v1/leases/{lease_id}/release":
            return json.dumps(
                {
                    "receipt_id": "00000000-0000-4000-8000-000000000099",
                    "task_id": task_id,
                    "run_id": run_id,
                    "state": "FAILED",
                    "committed_at": datetime.now(UTC).isoformat(),
                    "row_version": 2,
                }
            ).encode()
        if path == f"/v1/authorizations/{grant_id}/revoke":
            return json.dumps(
                {"authorization_id": grant_id, "revoked_at": datetime.now(UTC).isoformat()}
            ).encode()
        pytest.fail(f"Unexpected path {path}")

    monkeypatch.setattr(arp_client, "exchange", fake_exchange)
    with pytest.raises(arp_client.Stopped, match="Incomplete material manifest"):
        client.work(_guide_template(), revoke_on_exit=True)
    assert f"/v1/leases/{lease_id}/release" in called_paths
    assert f"/v1/authorizations/{grant_id}/revoke" in called_paths


def test_work_clamps_empty_queue_wait_to_token_renewal_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    base_now = datetime(2026, 12, 8, 2, 0, 0, tzinfo=UTC)
    elapsed = [0.0]

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "FakeDateTime":
            current = base_now + timedelta(seconds=elapsed[0])
            return cls(
                current.year,
                current.month,
                current.day,
                current.hour,
                current.minute,
                current.second,
                current.microsecond,
                tzinfo=current.tzinfo,
            )

    consent = _timed_consent(max_tasks=2)
    consent["expires_at"] = (base_now + timedelta(seconds=600)).isoformat()
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="tok-0",
        token_expires_at=(base_now + timedelta(seconds=300)).isoformat(),
        consent=consent,
        claims_used=0,
        receipts=[],
    )
    sleeps: list[float] = []
    renew_times: list[float] = []
    token_exp_sec = [300.0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(round(seconds, 4))
        elapsed[0] += seconds

    def fake_exchange(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        # Simulate server rejecting any request once current access token expired.
        if elapsed[0] >= token_exp_sec[0]:
            raise arp_client.Refused(401, "INVALID_CREDENTIAL")
        if path == "/v1/agents/renew":
            renew_times.append(round(elapsed[0], 4))
            token_exp_sec[0] = min(600.0, elapsed[0] + 300.0)
            return json.dumps(
                {
                    "access_token": f"tok-{len(renew_times)}",
                    "expires_at": (base_now + timedelta(seconds=token_exp_sec[0])).isoformat(),
                }
            ).encode()
        if path == "/v1/tasks":
            return b'{"items": []}'
        pytest.fail(f"Unexpected path {path}")

    monkeypatch.setattr(arp_client, "datetime", FakeDateTime)
    monkeypatch.setattr(arp_client, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(arp_client, "exchange", fake_exchange)
    summary = client.work(
        _guide_template(),
        poll_interval=300.0,
        max_poll_interval=300.0,
        idle_timeout=600.0,
        renew_margin=60.0,
        sleep_fn=fake_sleep,
    )
    assert summary["exit_reason"] == "expired"
    assert renew_times == [240.0, 480.0]
    assert sleeps == [240.0, 240.0, 120.0]


def test_work_treats_pre_claim_detail_unclaimable_as_conflict_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    consent = _timed_consent(max_tasks=2)
    task1 = "00000000-0000-4000-8000-000000000013"
    task2 = "00000000-0000-4000-8000-000000000014"
    lease2 = "00000000-0000-4000-8000-000000000024"
    run2 = "00000000-0000-4000-8000-000000000034"
    receipt2 = "00000000-0000-4000-8000-000000000044"
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=consent,
        claims_used=0,
        receipts=[],
    )
    obs = '{"observation":1}'
    import hashlib

    obs_sha = hashlib.sha256(obs.encode()).hexdigest()
    task2_submitted = [False]

    def task_view(tid: str, *, claimable: bool = True, state: str = "READY") -> dict[str, Any]:
        view: dict[str, Any] = {
            "task_id": tid,
            "row_version": 1,
            "policy_version": "p1",
            "state": state,
            "output_schema_ref": "schema@1",
            "allowed_tools": ["counter"],
            "required_data_scope": consent["data_scope"],
            "resources": {
                "claimable": claimable,
                "reason_code": "eligible" if claimable else "not_ready",
            },
        }
        if tid == task2 and task2_submitted[0]:
            view["last_receipt_id"] = receipt2
            view["state"] = "SUBMITTED"
            view["resources"] = {"claimable": False, "reason_code": "not_ready"}
        return view

    def fake_exchange(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        if path == "/v1/tasks":
            if task2_submitted[0]:
                return b'{"items": []}'
            return json.dumps({"items": [task_view(task1), task_view(task2)]}).encode()
        if path == f"/v1/tasks/{task1}":
            # Lost early race: task1 became LEASED before detail inspection.
            return json.dumps(task_view(task1, claimable=False, state="LEASED")).encode()
        if path == f"/v1/tasks/{task2}":
            return json.dumps(task_view(task2)).encode()
        if path == f"/v1/tasks/{task2}/claim":
            return json.dumps(
                {
                    "task_id": task2,
                    "expires_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                    "context_ref": run2,
                    "input_refs": ["ref1"],
                    "lease_token": "proof2",
                    "binding": {"lease_id": lease2, "run_id": run2, "fencing_token": 1},
                }
            ).encode()
        if path == f"/v1/tasks/{task2}/context":
            return json.dumps(
                {
                    "task_id": task2,
                    "run_id": run2,
                    "context_ref": run2,
                    "truncated": False,
                    "items": [{"ref": "ref1", "content": obs, "sha256": obs_sha}],
                }
            ).encode()
        if path == f"/v1/leases/{lease2}/heartbeat":
            return json.dumps(
                {
                    "task_id": task2,
                    "expires_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                    "context_ref": run2,
                    "input_refs": ["ref1"],
                    "lease_token": "proof2",
                    "binding": {"lease_id": lease2, "run_id": run2, "fencing_token": 1},
                }
            ).encode()
        if path == "/v1/artifacts/init":
            return json.dumps(
                {
                    "artifact_ref": "art2",
                    "upload_url": "https://objects.test/objects/art2",
                    "method": "PUT",
                    "content_type": "application/json",
                    "byte_length": 11,
                }
            ).encode()
        if base == "https://objects.test" and method == "PUT":
            return b""
        if path == f"/v1/tasks/{task2}/submit":
            task2_submitted[0] = True
            return json.dumps(
                {
                    "receipt_id": receipt2,
                    "task_id": task2,
                    "run_id": run2,
                    "state": "SUBMITTED",
                    "committed_at": datetime.now(UTC).isoformat(),
                    "row_version": 3,
                }
            ).encode()
        pytest.fail(f"Unexpected call {base}{path} ({method})")

    monkeypatch.setattr(arp_client, "exchange", fake_exchange)
    summary = client.work(_guide_template(), max_tasks=1, idle_timeout=0.0)
    assert summary["exit_reason"] == "limit_reached"
    assert summary["tasks_completed"] == 1
    assert summary["claim_conflicts"] == 1
    assert summary["receipts"][0]["task_id"] == task2


def test_work_once_mode_resumes_unverified_submit_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "00000000-0000-4000-8000-000000000015"
    run_id = "00000000-0000-4000-8000-000000000035"
    receipt_id = "00000000-0000-4000-8000-000000000045"
    client = arp_client.Pilot(
        tmp_path / "session.json", "https://arp.test", "https://objects.test", None
    )
    receipt = {
        "receipt_id": receipt_id,
        "task_id": task_id,
        "run_id": run_id,
        "state": "SUBMITTED",
        "committed_at": datetime.now(UTC).isoformat(),
        "row_version": 4,
    }
    client.state.update(
        grant="00000000-0000-4000-8000-000000000001",
        agent="00000000-0000-4000-8000-000000000002",
        token="agent-token",
        token_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        consent=_timed_consent(mode="once", max_tasks=1),
        task={"task_id": task_id, "output_schema_ref": "schema@1"},
        completed="submit",
        stopped=True,
        receipt=receipt,
        claims_used=1,
    )
    client.persist()
    verified_calls: list[str] = []

    def verify_only(
        base: str,
        path: str,
        method: str,
        headers: dict[str, str],
        raw: bytes | None,
        ca: str | None,
    ) -> bytes:
        assert method == "GET" and path == f"/v1/tasks/{task_id}"
        verified_calls.append(path)
        return json.dumps({"task_id": task_id, "last_receipt_id": receipt_id}).encode()

    monkeypatch.setattr(arp_client, "exchange", verify_only)
    summary = client.work(_guide_template(), idle_timeout=0.0)
    assert verified_calls == [f"/v1/tasks/{task_id}"]
    assert summary["exit_reason"] == "once_completed"
    assert summary["tasks_completed"] == 1
    assert summary["receipts"] == [receipt]
    assert client.state["receipt_verified"] is True
