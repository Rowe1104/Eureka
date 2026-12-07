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


if __name__ == "__main__":
    import json
    import resource
    import sys

    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (1, 1))

    def offline(event: str, args: tuple[object, ...]) -> None:
        if event in ("open", "import", "exec", "compile") or event.startswith(
            ("socket.", "subprocess.", "os.", "ctypes.")
        ):
            raise PermissionError("offline counter capability")

    sys.addaudithook(offline)
    roster = json.loads(sys.stdin.buffer.read(8193))
    if len(roster) != 30 or len({unit for unit, _, _ in roster}) != 30:
        raise ValueError("invalid allocation")
    output = {}
    for unit, length, order in roster:
        if unit != f"n{length}" or sorted(order) != sorted(ARMS):
            raise ValueError("invalid allocation")
        for arm in order:
            value, ticks = measure(length, arm)
            output[f"{unit}_{arm}"] = value
            output[f"{unit}_{arm}_ticks"] = ticks
    print(json.dumps(output, sort_keys=True, separators=(",", ":")))
