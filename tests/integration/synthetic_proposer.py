"""DEV-017 rule proposer. Its entire input is committed observation data."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Observation:
    previous: int
    current: int
    previous_score: int
    current_score: int
    previous_config: str
    current_config: str

    @property
    def comparable(self) -> bool:
        return self.previous_config != "unknown" and self.current_config == self.previous_config

    def shared_difference(self) -> int | None:
        return self.current_score - self.previous_score if self.comparable else None

    def independent_difference(self) -> int | None:
        return self.current - self.previous if self.comparable else None


def next_probe(shared: int | None) -> str:
    if shared is None:
        return "recover_configuration"
    return "rescore" if abs(shared) > 1 else "watch"


def findings(shared: int, corrected: int) -> tuple[bool, bool]:
    """Compare two scorers on the identical input pair before asking for new data."""
    return abs(corrected) > 1, abs(shared - corrected) > 1
