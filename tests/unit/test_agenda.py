"""Only an approved finite method exposes its public vocabulary to the research proposer."""

import hashlib
import importlib
import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from eureka.agenda import AgendaInput
from eureka.agenda_counter import method_description
from eureka.dare.domain.authority import Rejected
from eureka.private_bootstrap import bootstrap


@pytest.mark.parametrize(
    "names", [(), ("observe",), ("counter_panel_extra",), ("counter_panel", "counter_panel")]
)
def test_prompt_binds_approved_method_description(names: tuple[str, ...]) -> None:
    visible = AgendaInput(
        request_ref=UUID(int=1),
        mission="Understand program behavior",
        sources=(),
        approved_methods={UUID(int=i + 1): n for i, n in enumerate(names)},
        resource_caps={"actions": 3},
        max_seconds=60,
    )
    prompt = visible.prompt()
    assert prompt.count(method_description()) == int("counter_panel" in names)
    text, digest = prompt.rsplit("\ncontext_sha256=", 1)
    assert digest == hashlib.sha256(text.encode()).hexdigest()
    assert AgendaInput.model_validate_json(visible.model_dump_json()).prompt() == prompt


def test_read_bound_codex_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("read_agenda_turn")
    thread, turn = uuid4(), uuid4()
    workspace = tmp_path / "dedicated"
    prompt = "frozen synthetic mission"
    items = [
        {"type": "userMessage", "content": [{"type": "text", "text": prompt}]},
        {"type": "agentMessage", "phase": "final_answer", "text": "{}"},
    ]
    calls = []

    def metadata(
        cwd: Path, queries: list[tuple[str, dict[str, object]]]
    ) -> list[dict[str, object]]:
        assert cwd == workspace
        method, params = queries[0]
        assert params["threadId"] == str(thread)
        calls.append(method)
        if method == "thread/read":
            return [
                dict(thread=dict(id=str(thread), model="synthetic-model-id", cwd=str(workspace)))
            ]
        assert method == "thread/turns/list"
        return [dict(data=[dict(id=str(turn), status="completed", items=items)])]

    monkeypatch.setattr(bridge, "metadata", metadata)
    captured = bridge.capture(workspace, thread, turn, prompt)
    assert calls == ["thread/read", "thread/turns/list"]
    assert captured["format"] == "codex_thread_read"
    record = json.loads(captured["content"])
    assert record["thread_ref"] == str(thread) and record["turn_ref"] == str(turn)
    assert record["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
    with pytest.raises(ValueError, match="prompt mismatch"):
        bridge.capture(workspace, thread, turn, "another prompt")
    with pytest.raises(ValueError, match="receipt unavailable"):
        bridge.capture(workspace, thread, uuid4(), prompt)


@pytest.mark.parametrize("rounds", [0, 4, -1])
def test_invalid_development_round_limit(rounds: int) -> None:
    with pytest.raises(Rejected, match="invalid_agenda_rounds"):
        bootstrap(agenda_goal="Synthetic mission", agenda_rounds=rounds)


def test_round_limit_requires_agenda_development(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Rejected, match="invalid_agenda_rounds"):
        bootstrap(agenda_rounds=1)
    monkeypatch.setenv("EUREKA_PRIVATE_PREVIEW", "1")
    with pytest.raises(Rejected, match="invalid_agenda_counter_goal"):
        bootstrap(agenda_goal="Synthetic mission", agenda_rounds=2)


def test_native_receiver_caps_responses_before_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path("tools").resolve()))
    bridge = importlib.import_module("run_agenda_turn")
    binary = tmp_path / "synthetic-client"
    binary.write_bytes(b"fixture")
    monkeypatch.setattr(bridge.shutil, "which", lambda _: str(binary))
    calls = []

    def stop_at_receiver(*args: object, **kwargs: object) -> None:
        calls.append(kwargs["request_limit"])
        raise RuntimeError("checked_before_transport")

    monkeypatch.setattr(bridge, "probe", stop_at_receiver)
    view = {
        "release": dict(
            destination="credential_free_loopback",
            account="no_credentials",
            client_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
            deadline="2099-01-01T00:00:00+00:00",
            max_requests=2,
            max_tokens=5,
        ),
        "prompt": "Synthetic",
    }
    with pytest.raises(RuntimeError, match="checked_before_transport"):
        bridge.run_turn(view, "{}", lambda: None)
    assert calls == [1]
