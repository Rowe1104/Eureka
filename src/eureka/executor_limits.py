"""Fixed input limits shared by admission and the built-in executors."""

from dataclasses import dataclass


@dataclass(frozen=True)
class InputLimits:
    items: int
    utf8_bytes: int


OFFLINE_MODEL_INPUT = InputLimits(items=32, utf8_bytes=4096)
OFFLINE_MODEL_RESPONSE_BYTES = 128


def input_limits(kind: str) -> InputLimits | None:
    return OFFLINE_MODEL_INPUT if kind == "project_model_offline" else None
