"""Owner admission for the private two-round sorting study."""

import hashlib
import hmac
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from eureka.dare.bounded_contracts import Frozen, Text
from eureka.dare.domain.authority import Rejected

STUDY_ID = UUID("3bd1c8f0-6cf8-4517-b459-5f7b081ca41f")
AUTHORITY = "WP04-132-" + str(STUDY_ID)
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class SortApproval(Frozen):
    schema_version: Literal["sort-c2-approval@1"]
    item: Literal[132]
    decision: Literal["owner_c2_released"]
    owner_event: Text
    issued_at: AwareDatetime
    start_by: AwareDatetime
    study: UUID
    project: UUID
    goal: UUID
    candidate: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    runtime_image: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    protocol: Literal["bounded-study@3"]
    science_protocol_blob: Literal["9ac0644f4251415f157f501d089aafa6d8ef8384"]
    client: Literal["local_orca_codex_cli"]
    client_version: Literal["0.174.0"]
    client_sha256: Digest
    model: Literal["gpt-6.2-astra"]
    destination: Literal["existing_chatgpt_subscription"]
    account_ref: Text
    inputs: Literal["approved_goal_development_readings_prior_proposal_and_result_provenance"]
    goal_sha256: Digest
    submission_limit: Literal[2]
    intervention_limit: Literal[2]
    window_seconds: Literal[1800]
    start_rule: Literal["first_committed_open"]
    incremental_cost_limit: Literal[0]
    stop_rule: Literal["owner_withdrawal_grant_revocation_deadline_unknown_or_budget"]

    @classmethod
    def verify(
        cls, raw: bytes, pin: str, project: UUID, goal: UUID, candidate: str
    ) -> "SortApproval":
        # The pin comes separately from the Owner's Item, never from the file.
        if len(raw) > 8192 or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), pin):
            raise Rejected("owner_approval_pin_mismatch")
        record = cls.model_validate_json(raw)
        if (record.study, record.project, record.goal, record.candidate) != (
            STUDY_ID,
            project,
            goal,
            candidate,
        ) or record.start_by < record.issued_at:
            raise Rejected("owner_approval_binding_mismatch")
        return record
