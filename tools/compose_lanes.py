"""Physical runner assignments for a strict, zero-credit L2 write and science run."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

WRITE_LANES = ("stack", "write-1", "write-2", "write-3")
SCIENCE_LANES = ("science-normal", "science-method", "science-missing", "science-timeout")
FULL_LANES = (*WRITE_LANES, *SCIENCE_LANES)


def collection_digest(nodes: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodes)).encode()).hexdigest()


def assigned_isolated(
    regular: tuple[str, ...], heavy: tuple[str, ...], lane: str
) -> tuple[str, ...]:
    # Give the runner with serial backup/restore half as many ordinary migrations.
    slots = ("write-1", "write-2", "write-3", "write-1", "write-2")
    nodes = tuple(node for i, node in enumerate(regular) if slots[i % len(slots)] == lane)
    return nodes + (heavy if lane == "write-3" else ())
