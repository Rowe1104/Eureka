"""Reconcile one run's two independently collected histories using the frozen WP-04 types."""

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from eureka.dare.bounded_contracts import (
    BoundedStudy,
    Judged,
    Observed,
    Proposed,
    UsageReceipt,
    Waiting,
)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_ref: UUID
    bounded_study: BoundedStudy


class Snapshot(BaseModel):
    """One complete run, extracted after quiescence. Private input, aggregate-only output."""

    model_config = ConfigDict(extra="forbid")
    candidate_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    project_id: UUID
    goal_ref: UUID
    run_ref: UUID
    records: Annotated[list[Record], Field(min_length=1)]

    @model_validator(mode="after")
    def complete_chain(self) -> Self:
        rows = {row.version_ref: row for row in self.records}
        if len(rows) != len(self.records):
            raise ValueError("duplicate version")
        by_parent: dict[UUID | None, Record] = {}
        for row in self.records:
            study = row.bounded_study
            if study.run_ref != self.run_ref or study.previous_version_ref in by_parent:
                raise ValueError("foreign run or fork")
            by_parent[study.previous_version_ref] = row
        ordered: list[Record] = []
        current = by_parent.get(None)
        while current is not None:
            ordered.append(current)
            current = by_parent.get(current.version_ref)
        if len(ordered) != len(rows):
            raise ValueError("missing predecessor or disconnected cycle")
        self.records = ordered
        return self


def reconcile(pg: Snapshot, studio: Snapshot) -> dict[str, int]:
    if pg != studio:
        raise ValueError("candidate, scope or exact Studio history differs from PostgreSQL")
    totals: Counter[str] = Counter(
        observation_rows=0,
        initial_observation_rows=0,
        judged_trials=0,
        proposals=0,
        waits=0,
        engineering_double_settled=0,
        engineering_double_unknown=0,
        engineering_double_not_sent=0,
        engineering_double_reconciled=0,
        product_gpt_settled=0,
        product_gpt_unknown=0,
        product_gpt_not_sent=0,
        product_gpt_reconciled=0,
    )
    requests: dict[UUID, UsageReceipt] = {}
    for index, record in enumerate(pg.records):
        study = record.bounded_study
        detail = study.detail
        if isinstance(detail, Observed):
            totals["observation_rows"] += len(detail.observations)
            if index == 0:
                totals["initial_observation_rows"] = len(detail.observations)
        if isinstance(detail, Judged):
            judgment = detail.judgment
            proposal = judgment.proposal
            if index < 2:
                raise ValueError("judgment lacks its proposal and measurement")
            plan = pg.records[index - 2].bounded_study.detail
            observed = pg.records[index - 1].bounded_study.detail
            if not isinstance(plan, Proposed) or plan.proposal != proposal:
                raise ValueError("judgment lacks its preceding exact proposal")
            if not isinstance(observed, Observed) or observed.observations != (judgment.actual,):
                raise ValueError("judgment lacks its preceding exact measurement")
            if judgment.actual.trial != proposal.trial:
                raise ValueError("measurement used a different trial")
            actual = judgment.actual.comparisons
            verdict = "neither"
            if actual == proposal.predicted:
                verdict = "primary_only"
            elif actual == proposal.rival_predicted:
                verdict = "rival_only"
            if judgment.verdict != verdict:
                raise ValueError("verdict disagrees with the recorded measurement")
            totals["judged_trials"] += 1
        if isinstance(detail, (Proposed, Waiting)):
            receipt = detail.receipt
            if isinstance(detail, Proposed):
                if receipt is None or receipt.disposition != "settled":
                    raise ValueError("proposal without settlement")
                totals["proposals"] += 1
            else:
                totals["waits"] += 1
            if receipt is not None:
                prior = requests.get(receipt.request_ref)
                if prior is not None:
                    if (
                        prior.disposition != "unknown"
                        or receipt.disposition != "settled"
                        or prior.channel != receipt.channel
                        or (
                            prior.account_ref is not None
                            and prior.account_ref != receipt.account_ref
                        )
                        or (prior.model is not None and prior.model != receipt.model)
                    ):
                        raise ValueError("invalid receipt transition for the same request")
                    totals[f"{receipt.channel}_unknown"] -= 1
                    totals[f"{receipt.channel}_reconciled"] += 1
                elif receipt.channel == "product_gpt" and receipt.disposition != "not_sent":
                    if study.permission.status != "covered":
                        raise ValueError("product dispatch without recorded coverage")
                requests[receipt.request_ref] = receipt
                totals[f"{receipt.channel}_{receipt.disposition}"] += 1
    return dict(totals)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("postgres", type=Path)
    parser.add_argument("studio", type=Path)
    args = parser.parse_args()
    pg = Snapshot.model_validate_json(args.postgres.read_bytes())
    studio = Snapshot.model_validate_json(args.studio.read_bytes())
    print(json.dumps(reconcile(pg, studio), sort_keys=True))


if __name__ == "__main__":
    main()
