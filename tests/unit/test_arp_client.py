import json
import os
from pathlib import Path

import pytest

from eureka import arp_client

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="Reference CLI uses POSIX private storage"
)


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
