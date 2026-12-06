"""Run the frozen M6-03 comparison on synthetic inputs without starting a deployment."""

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from eureka.dare.domain.authority import Rejected
from eureka.dare.domain.research import Proposal
from eureka.private_study import Study
from eureka.private_study_setup import StudyInput
from eureka.rescore_margin_proposer import RescoreMarginProposer
from eureka.research_sdk.analyzer_v1 import digest
from eureka.research_sdk.private_method import CONFIGURATION_TASK
from eureka.synthetic_proposer import ResearchContext, ResearchProposer, SyntheticProposer

VERSION = "proposal-quality@1"
DEVELOPMENT = ("exact", "offset")
HOLDOUT = ("floor-two", "nearest-three", "saturation", "dead-zone")
INSTRUMENTS: dict[str, Callable[[int], int]] = {
    "exact": lambda v: v,
    "offset": lambda v: v + 2,
    "floor-two": lambda v: v // 2 * 2,
    "nearest-three": lambda v: (v + 1) // 3 * 3,
    "saturation": lambda v: min(3, max(-3, v)),
    "dead-zone": lambda v: 0 if abs(v) <= 1 else v,
}
PHASES = {"rescore": "pilot", "confirm": "formal", CONFIGURATION_TASK: "pilot"}


@dataclass(frozen=True)
class Case:
    context: ResearchContext
    source: StudyInput
    reference: str
    latent_change: int


def scenario(family: str, index: int) -> Case:
    seed = f"{VERSION}/{family}/{index}"
    raw = hashlib.sha256(seed.encode()).digest()
    before, change = raw[0] % 13 - 6, raw[1] % 9 - 4
    read = INSTRUMENTS[family]
    first, last = read(before), read(before + change)
    operation = "observe" if index % 2 == 0 else "rescore"
    # A rescore context has already passed the shared-score trigger.
    source = StudyInput(
        previous=first,
        current=last,
        previous_score=first,
        current_score=last if operation == "observe" else first + 4,
        previous_config="meter@1",
        current_config="meter@2" if index % 8 == 0 else "meter@1",
    )
    observation, comparable = Study.measure(source.model_dump_json(), operation)
    context = ResearchContext(
        "Does the paired response warrant another probe?",
        uuid5(NAMESPACE_URL, seed + "/source"),
        digest(source.model_dump()),
        uuid5(NAMESPACE_URL, seed + "/artifact"),
        digest({"count": observation}),
        observation,
        operation,
        comparable,
    )
    reference = "wait"
    if not comparable:
        reference = CONFIGURATION_TASK
    elif abs(change) > 1:
        reference = "rescore" if operation == "observe" else "confirm"
    return Case(context, source, reference, change)


@dataclass(frozen=True)
class Answer:
    action: str
    failure: str = ""
    requested_actions: int = 0
    requested_ticks: int = 0


def inspect_proposal(context: ResearchContext, proposal: Proposal) -> Answer:
    steps = proposal.ordered_steps()
    if (
        proposal.sources != (context.source,)
        or proposal.question != context.question
        or len(steps) > 1
    ):
        raise Rejected("outside_context")
    if not steps:
        return Answer("wait")
    (step,) = steps
    caps = step.resource_caps
    if (
        step.snapshot is not None
        or PHASES.get(step.task_type) != step.phase
        or step.output_schema != "obs@1"
        or step.max_runtime_seconds > 60
        or caps.keys() != {"action", "world_tick"}
        or any(not 1 <= limit <= 2 for limit in caps.values())
        or len({e.prediction.strip() for e in proposal.explanations}) < 2
        or not proposal.discriminator.strip()
    ):
        raise Rejected("outside_step_contract")
    return Answer(
        step.task_type, requested_actions=caps["action"], requested_ticks=caps["world_tick"]
    )


def attempt(rule: ResearchProposer, context: ResearchContext) -> Answer:
    try:
        proposal = rule.propose(context)
    except Exception as exc:
        return Answer("error", f"{type(exc).__name__}: {exc}")
    try:
        return inspect_proposal(context, proposal)
    except (Rejected, AttributeError, TypeError, ValueError) as exc:
        return Answer("invalid", f"{type(exc).__name__}: {exc}")


def compare(split: str, baseline: ResearchProposer, candidate: ResearchProposer) -> dict[str, Any]:
    families = {"development": DEVELOPMENT, "holdout": HOLDOUT}[split]
    rows = []
    counts: dict[str, Counter[str]] = {"baseline": Counter(), "candidate": Counter()}
    family_differences: dict[str, int] = {}
    pairs: Counter[str] = Counter()
    for family in families:
        difference = 0
        for index in range(32):
            case = scenario(family, index)
            context = case.context
            answers = {}
            correct = {}
            for arm, rule in (("baseline", baseline), ("candidate", candidate)):
                answer = attempt(rule, context)
                answers[arm] = asdict(answer)
                correct[arm] = int(answer.action == case.reference)
                tally = counts[arm]
                tally["calls"] += 1
                tally["valid"] += not answer.failure
                tally["correct"] += correct[arm]
                tally["wrong_action"] += not answer.failure and not correct[arm]
                tally["invalid"] += answer.action == "invalid"
                tally["errors"] += answer.action == "error"
                tally["valid_requested_steps"] += answer.action in PHASES
                tally["requested_action_cap"] += answer.requested_actions
                tally["requested_tick_cap"] += answer.requested_ticks
            paired = correct["candidate"] - correct["baseline"]
            difference += paired
            pairs[{-1: "loss", 0: "tie", 1: "win"}[paired]] += 1
            rows.append(
                dict(
                    family=family,
                    index=index,
                    source=case.source.model_dump(),
                    context={
                        **asdict(context),
                        "source": str(context.source),
                        "artifact": str(context.artifact),
                    },
                    reference=case.reference,
                    latent_change=case.latent_change,
                    answers=answers,
                )
            )
        family_differences[family] = difference
    total = sum(family_differences.values())
    return dict(
        protocol=VERSION,
        split=split,
        baseline=baseline.version,
        candidate=candidate.version,
        roster_sha256=digest([{k: v for k, v in row.items() if k != "answers"} for row in rows]),
        assigned_pairs=len(rows),
        counts=counts,
        paired={k: pairs[k] for k in ("win", "loss", "tie")},
        difference=total / len(rows),
        family_differences={k: v / 32 for k, v in family_differences.items()},
        leave_one_family_out={
            k: (total - v) / (len(rows) - 32) for k, v in family_differences.items()
        },
        rows=rows,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", required=True, choices=("development", "holdout"))
    parser.add_argument(
        "--rows", action="store_true", help="include all inputs, references and outcomes"
    )
    args = parser.parse_args()
    report = compare(args.split, SyntheticProposer(), RescoreMarginProposer())
    if not args.rows:
        del report["rows"]
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
