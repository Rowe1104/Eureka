"""Project model executor for the offline engineering fixture."""

import hmac
import json
import logging
from secrets import token_bytes
from time import monotonic_ns
from typing import Protocol, Self
from uuid import UUID

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.materials import IssuedContext
from eureka.executor_limits import OFFLINE_MODEL_INPUT, OFFLINE_MODEL_RESPONSE_BYTES

logger = logging.getLogger(__name__)


class ModelAPI(Protocol):
    def observe(self, inputs: tuple[str, ...], *, credential: bytes) -> bytes: ...


class MockModelAPI:
    """In-process API with a synthetic credential and a deterministic character-count reply."""

    def __init__(self, credential: bytes) -> None:
        self._expected = credential

    def observe(self, inputs: tuple[str, ...], *, credential: bytes) -> bytes:
        if not hmac.compare_digest(credential, self._expected):
            raise PermissionError
        return json.dumps({"count": sum(map(len, inputs))}).encode()


class OfflineModelExecutor:
    def __init__(
        self, api: ModelAPI, credential: bytes, correlation_id: UUID | None = None
    ) -> None:
        self._api = api
        self._credential = credential
        self._correlation_id = correlation_id

    @classmethod
    def offline(cls, correlation_id: UUID | None = None) -> Self:
        credential = token_bytes(32)
        return cls(MockModelAPI(credential), credential, correlation_id)

    def execute(self, context: IssuedContext) -> bytes:
        started = monotonic_ns()
        input_bytes = output_bytes = calls = 0
        outcome = "executor_error"
        try:
            if context.truncated or len(context.items) > OFFLINE_MODEL_INPUT.items:
                raise Rejected("invalid_model_context")
            inputs = tuple(item.content for item in context.items)
            input_bytes = sum(len(item.encode("utf-8")) for item in inputs)
            if input_bytes > OFFLINE_MODEL_INPUT.utf8_bytes:
                raise Rejected("model_input_limit")
            calls = 1
            reply = self._observe(inputs)
            if not isinstance(reply, bytes):
                raise Rejected("invalid_model_response")
            output_bytes = len(reply)
            if output_bytes > OFFLINE_MODEL_RESPONSE_BYTES:
                raise Rejected("model_output_limit")
            result = _observation(reply)
        except Rejected as exc:
            outcome = str(exc)
            raise
        else:
            outcome = "ok"
            return result
        finally:
            logger.info(
                "offline_model correlation_id=%s task_id=%s run_id=%s outcome=%s "
                "mock_calls=%d input_bytes=%d response_bytes=%d elapsed_ns=%d",
                self._correlation_id,
                context.task_id,
                context.run_id,
                outcome,
                calls,
                input_bytes,
                output_bytes,
                monotonic_ns() - started,
            )

    def _observe(self, inputs: tuple[str, ...]) -> bytes:
        try:
            return self._api.observe(inputs, credential=self._credential)
        except PermissionError:
            reason = "model_auth_denied"
        except TimeoutError:
            reason = "model_timeout"
        except Exception:
            # Provider exceptions may contain credentials or private inputs.
            reason = "model_unavailable"
        # Discard the provider traceback before surfacing the stable reason code.
        raise Rejected(reason)


def _observation(reply: bytes) -> bytes:
    try:
        fields = json.loads(reply, object_pairs_hook=tuple)
    except (UnicodeDecodeError, ValueError):
        fields = None
    if isinstance(fields, tuple) and len(fields) == 1:
        key, count = fields[0]
        if key == "count" and type(count) is int and 0 <= count <= OFFLINE_MODEL_INPUT.utf8_bytes:
            return json.dumps({"count": count}).encode()
    raise Rejected("invalid_model_response")
