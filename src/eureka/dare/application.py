"""Private kernel ports. No public transport or independent storage adapter is wired."""

from typing import Protocol
from uuid import UUID

from eureka.dare.domain.authority import (
    CommandContext,
    Consent,
    Denial,
    DenyFact,
    Manifest,
    Rejected,
    VerifiedReceipt,
)


class AuthorityTransactions(Protocol):
    """Each method returns only after committing a single bounded database transaction."""

    def create_project(self, ctx: CommandContext, manifest: Manifest, owner: Consent) -> UUID: ...
    def issue_grant(self, ctx: CommandContext, consent: Consent) -> UUID: ...
    def update_policy(self, ctx: CommandContext, manifest: Manifest) -> UUID: ...
    def current_policy(self, ctx: CommandContext) -> UUID: ...
    def resume_project(self, ctx: CommandContext) -> UUID: ...
    def begin_denial(self, ctx: CommandContext, kind: Denial, target: UUID) -> DenyFact: ...
    def confirm_denial(self, fact: DenyFact, receipt: VerifiedReceipt) -> UUID: ...


class DenyLedger(Protocol):
    def append_and_verify(self, fact: DenyFact) -> VerifiedReceipt:
        """Durably append by fixed ID and verify the independent signed receipt."""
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
