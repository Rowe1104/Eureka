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
