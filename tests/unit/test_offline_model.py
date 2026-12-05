import logging
import socket
from dataclasses import replace
from uuid import uuid4

import pytest

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.materials import ContextItem, IssuedContext
from eureka.executor_limits import OFFLINE_MODEL_INPUT
from eureka.offline_model import MockModelAPI, OfflineModelExecutor


def issued(*texts: str) -> IssuedContext:
    return IssuedContext(
        uuid4(),
        uuid4(),
        uuid4(),
        "manifest",
        tuple(ContextItem(uuid4(), uuid4(), "digest", text) for text in texts),
    )


def test_byte_and_item_limits(caplog: pytest.LogCaptureFixture) -> None:
    executor = OfflineModelExecutor.offline()
    caplog.set_level(logging.INFO, logger="eureka.offline_model")
    full = "é" * (OFFLINE_MODEL_INPUT.utf8_bytes // 2)
    assert executor.execute(issued(full)) == b'{"count": 2048}'
    assert executor.execute(issued(*([""] * OFFLINE_MODEL_INPUT.items))) == b'{"count": 0}'
    for context, reason in [
        (issued(full, "x"), "model_input_limit"),
        (issued(*([""] * (OFFLINE_MODEL_INPUT.items + 1))), "invalid_model_context"),
        (replace(issued(), truncated=True), "invalid_model_context"),
    ]:
        with pytest.raises(Rejected, match=reason):
            executor.execute(context)
        assert "mock_calls=0" in caplog.messages[-1]


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (b"x" * 129, "model_output_limit"),
        (b"private-response", "invalid_model_response"),
        (b'{"count":true}', "invalid_model_response"),
        (b'{"count":1,"count":2}', "invalid_model_response"),
        (b'{"count":1,"private":"value"}', "invalid_model_response"),
        (b'{"count":-1}', "invalid_model_response"),
        (b'["count",1]', "invalid_model_response"),
    ],
)
def test_reject_reply(reply: bytes, reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(self: MockModelAPI, inputs: tuple[str, ...], *, credential: bytes) -> bytes:
        return reply

    monkeypatch.setattr(MockModelAPI, "observe", respond)
    with pytest.raises(Rejected, match=reason) as failure:
        OfflineModelExecutor.offline().execute(issued())
    assert failure.value.__context__ is None


@pytest.mark.parametrize(
    ("exception", "reason"),
    [
        (PermissionError, "model_auth_denied"),
        (TimeoutError, "model_timeout"),
        (RuntimeError, "model_unavailable"),
    ],
)
def test_private_failures(
    exception: type[Exception],
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = issued("private-input")
    correlation = uuid4()
    credential_canary = b"synthetic-host-only"
    observed = []

    def fail(self: MockModelAPI, inputs: tuple[str, ...], *, credential: bytes) -> bytes:
        observed.append((inputs, credential))
        raise exception(f"{credential!r} {inputs!r}")

    monkeypatch.setattr(MockModelAPI, "observe", fail)
    caplog.set_level(logging.INFO, logger="eureka.offline_model")
    with pytest.raises(Rejected, match=reason) as failure:
        OfflineModelExecutor(
            MockModelAPI(credential_canary), credential_canary, correlation
        ).execute(context)
    assert observed == [(("private-input",), credential_canary)]
    assert failure.value.__context__ is None
    assert str(failure.value) == reason
    assert (
        f"correlation_id={correlation} task_id={context.task_id} run_id={context.run_id}"
        in caplog.text
    )
    assert f"outcome={reason} mock_calls=1" in caplog.text
    assert "private-input" not in caplog.text
    assert credential_canary.decode() not in caplog.text


def test_mock_authentication_is_separate_from_inputs() -> None:
    api = MockModelAPI(b"synthetic-expected")
    with pytest.raises(PermissionError):
        api.observe(("synthetic-expected",), credential=b"synthetic-wrong")


def test_stock_executor_needs_no_network_or_provider_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_network(*args: object, **kwargs: object) -> None:
        pytest.fail("offline fixture attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect", unexpected_network)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-volunteer-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unapproved.invalid")
    assert OfflineModelExecutor.offline().execute(issued("mock")) == b'{"count": 4}'
