"""Private kernel ports. No public transport or independent storage adapter is wired."""

from typing import Protocol
from uuid import UUID

from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    DenyFact,
    Manifest,
    MaterialConsent,
    Rejected,
    VerifiedReceipt,
)
from eureka.dare.domain.execution import Attempt, Claim, ClaimReceipt
from eureka.dare.domain.materials import IssuedContext, Upload
from eureka.dare.domain.research import Goal, Proposal, ProposalReceipt, TaskOrigin
from eureka.dare.domain.workflow import Revision, WorkflowState


class ResearchTransactions(Protocol):
    def proposal_receipt(self, ctx: CommandContext, event: UUID) -> ProposalReceipt: ...
    def create_goal(self, ctx: CommandContext, goal: Goal) -> UUID: ...
    def due_windows(
        self, ctx: CommandContext, goal: UUID, source_event: UUID
    ) -> tuple[tuple[str, str], ...]: ...
    def mark_window_due(
        self, ctx: CommandContext, goal: UUID, subject_config: str, window: str, source_event: UUID
    ) -> UUID: ...
    def record_proposal(
        self, ctx: CommandContext, goal: UUID, proposal: Proposal, origin: TaskOrigin | None = None
    ) -> UUID: ...


class BudgetTransactions(Protocol):
    def hold_effect(
        self, ctx: CommandContext, run: UUID, account: UUID, effect: UUID, maximum: int
    ) -> UUID: ...
    def reconcile(self, ctx: CommandContext, evidence: UUID) -> UUID: ...
    def release_closed_run(self, ctx: CommandContext, run: UUID) -> UUID: ...


class ExecutionTransactions(Protocol):
    def claim(self, ctx: CommandContext, claim: Claim) -> ClaimReceipt: ...
    def release(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> UUID: ...
    def recover_one(self, ctx: CommandContext) -> UUID | None: ...
    def context(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt
    ) -> IssuedContext: ...
    def init_upload(
        self, ctx: CommandContext, workflow: UUID, task: UUID, attempt: Attempt, spec: Upload
    ) -> UUID: ...
    def upload(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        ticket: UUID,
        data: bytes,
    ) -> None: ...
    def submit(
        self,
        ctx: CommandContext,
        workflow: UUID,
        task: UUID,
        attempt: Attempt,
        artifact_version: UUID,
    ) -> UUID: ...


class WorkflowTransactions(Protocol):
    def revise(self, ctx: CommandContext, workflow: UUID, graph: Revision) -> UUID: ...
    def control(self, ctx: CommandContext, workflow: UUID, target: WorkflowState) -> UUID: ...
    def evaluate_task(self, ctx: CommandContext, workflow: UUID, task: UUID) -> UUID: ...
    def cancel_task(self, ctx: CommandContext, workflow: UUID, task: UUID) -> UUID: ...


class AuthorityTransactions(Protocol):
    """Each method returns only after committing a single bounded database transaction."""

    def create_project(self, ctx: CommandContext, manifest: Manifest, owner: Consent) -> UUID: ...
    def issue_grant(
        self, ctx: CommandContext, consent: Consent, *, materials: MaterialConsent | None = None
    ) -> UUID: ...
    def update_policy(self, ctx: CommandContext, manifest: Manifest) -> UUID: ...
    def current_policy(self, ctx: CommandContext) -> UUID: ...
    def resume_project(self, ctx: CommandContext) -> UUID: ...
    def begin_denial(self, ctx: CommandContext, kind: Denial, target: UUID) -> DenyFact: ...
    def confirm_denial(self, fact: DenyFact, receipt: VerifiedReceipt) -> UUID: ...


class DenyLedger(Protocol):
    def append_and_verify(self, fact: DenyFact) -> VerifiedReceipt:
        """Durably append by fixed ID and verify the independent signed receipt."""
        ...


class DenyCheckpoint(Protocol):
    def checkpoint(self) -> tuple[UUID, str]:
        """Verify the independent lineage and digest of all confirmed receipt identities."""
        ...


def deny(
    authority: AuthorityTransactions,
    ledger: DenyLedger,
    ctx: CommandContext,
    kind: Denial,
    target: UUID,
) -> UUID:
    """Failures at either boundary leave a durable barrier for same-ID reconciliation."""
    fact = authority.begin_denial(ctx, kind, target)
    receipt = ledger.append_and_verify(fact)
    if (receipt.fact_id, receipt.fact_sha256) != (fact.id, fact.sha256):
        raise Rejected("deny_receipt_mismatch")
    return authority.confirm_denial(fact, receipt)
