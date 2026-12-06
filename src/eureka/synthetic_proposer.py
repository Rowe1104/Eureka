"""Pure, offline proposal port. No database, executor, scorer key or hidden world input."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from eureka.dare.domain.research import Explanation, Proposal, Step
from eureka.research_sdk.private_method import CONFIGURATION_PROTOCOL, CONFIGURATION_TASK

VERSION = "paired-observation-rule@1"
PROTOCOL = CONFIGURATION_PROTOCOL
CAPS = {"action": 2, "world_tick": 2}
CONFIGURATION_CAPS = {**CAPS, "method_attempt": 1}
ALTERNATIVES = (
    Explanation("Measured response changed", "The difference persists under independent rescoring"),
    Explanation("Shared scoring changed", "The difference shrinks under independent rescoring"),
)


@dataclass(frozen=True)
class ResearchContext:
    question: str
    source: UUID
    source_version: str
    artifact: UUID
    artifact_version: str
    observation: int
    operation: str
    comparable: bool
    configuration_lab: bool = False


class ResearchProposer(Protocol):
    version: str

    def propose(self, context: ResearchContext) -> Proposal: ...


class SyntheticProposer:
    version = VERSION

    def propose(self, context: ResearchContext) -> Proposal:
        phase: Literal["pilot", "formal"] = "pilot"
        name = ""
        if not context.comparable:
            name = CONFIGURATION_TASK
        elif abs(context.observation) > 1:
            if context.operation == "observe":
                name = "rescore"
            elif context.operation == "rescore":
                name, phase = "confirm", "formal"
        configuration = name == CONFIGURATION_TASK and context.configuration_lab
        caps = CONFIGURATION_CAPS if configuration else CAPS
        steps = (Step(name, name, "obs@1", 60, caps.copy(), phase=phase),) if name else ()
        explanations = ALTERNATIVES if steps else ()
        discriminator = "Hold input fixed, compare independently scored observations"
        version = self.version
        if configuration:
            version = "configuration-identity-proposal@1"
            explanations = (
                Explanation(
                    "Known identity matches", "Both observations name the same known configuration"
                ),
                Explanation("Identity unresolved", "The IDs differ or at least one is unknown"),
            )
            discriminator = "Compare sealed configuration IDs; unknown or different IDs keep the comparison pending"
        return Proposal(
            context.question,
            (context.source,),
            explanations,
            discriminator,
            steps,
            f"{version} {context.operation}={context.observation} "
            f"from {context.artifact}@{context.artifact_version}; comparable={context.comparable}",
        )
