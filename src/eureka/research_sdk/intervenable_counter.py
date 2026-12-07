"""Complete source of the installed synthetic integer counter. No host capabilities."""

from typing import Literal

ArmName = Literal["intact", "removed", "sham", "restored", "competitor"]
ARMS: tuple[ArmName, ...] = ("intact", "removed", "sham", "restored", "competitor")


def measure(length: int, arm: ArmName) -> tuple[int, int]:
    """Apply one intervention. All arms visit the same items with the same step budget."""
    if type(length) is not int or not 1 <= length <= 64 or arm not in ARMS:
        raise ValueError("outside installed counter protocol")
    gain = 2
    if arm in ("removed", "restored"):
        gain = 0
    if arm == "restored":
        gain = 2
    total = scratch = ticks = 0
    for index in range(length):
        increment = gain if arm != "competitor" or index < 2 else 0
        total += increment
        scratch ^= int(arm == "sham")
        ticks += 1
    return total, ticks
