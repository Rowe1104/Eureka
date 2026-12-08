"""Complete source of the installed synthetic integer counter. No host capabilities."""

from typing import Literal

ArmName = Literal["intact", "removed", "sham", "restored", "competitor"]
ARMS: tuple[ArmName, ...] = ("intact", "removed", "sham", "restored", "competitor")
ConfoundMode = Literal["none", "sham_leak", "removed_short_circuit"]
CONFOUNDS: tuple[ConfoundMode, ...] = ("none", "sham_leak", "removed_short_circuit")


def measure(
    length: int,
    arm: ArmName,
    *,
    gain: int = 2,
    confound: ConfoundMode = "none",
) -> tuple[int, int]:
    """Apply one intervention. Clean arms visit the same items with the same step budget."""
    if (
        type(length) is not int
        or not 1 <= length <= 64
        or arm not in ARMS
        or type(gain) is not int
        or not 0 <= gain <= 10
        or confound not in CONFOUNDS
    ):
        raise ValueError("outside installed counter protocol")
    active = gain
    if arm in ("removed", "restored"):
        active = 0
    if arm == "restored":
        active = gain
    total = scratch = ticks = 0
    for index in range(length):
        if confound == "removed_short_circuit" and arm == "removed" and index >= 1:
            break
        increment = active if arm != "competitor" or index < 2 else 0
        total += increment
        scratch ^= int(arm == "sham")
        if confound == "sham_leak" and arm == "sham":
            total += scratch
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
    payload = json.loads(sys.stdin.buffer.read(8193))
    gain = 2
    confound: ConfoundMode = "none"
    if isinstance(payload, dict):
        if payload.keys() != {"roster", "gain", "confound"}:
            raise ValueError("invalid allocation")
        roster = payload["roster"]
        raw_gain = payload["gain"]
        raw_confound = payload["confound"]
        if type(raw_gain) is not int or not 0 <= raw_gain <= 10 or raw_confound not in CONFOUNDS:
            raise ValueError("outside installed counter protocol")
        gain = raw_gain
        confound = raw_confound
    else:
        roster = payload
    if (
        not isinstance(roster, list)
        or len(roster) != 30
        or len({unit for unit, _, _ in roster}) != 30
    ):
        raise ValueError("invalid allocation")
    output = {}
    for unit, length, order in roster:
        if unit != f"n{length}" or sorted(order) != sorted(ARMS):
            raise ValueError("invalid allocation")
        for arm in order:
            value, ticks = measure(length, arm, gain=gain, confound=confound)
            output[f"{unit}_{arm}"] = value
            output[f"{unit}_{arm}_ticks"] = ticks
    print(json.dumps(output, sort_keys=True, separators=(",", ":")))
