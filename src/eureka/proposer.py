"""A proposal port has only its version and the visible input to a single invocation."""

from typing import Protocol


class ResearchProposer[Context, Candidate](Protocol):
    version: str

    def propose(self, context: Context) -> Candidate: ...
