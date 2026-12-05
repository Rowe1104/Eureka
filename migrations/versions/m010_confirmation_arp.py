"""Retain deployed confirmation and ARP/session histories on one head."""

revision = "m010_confirmation_arp"
down_revision = ("m009_merge_arp_sessions", "m009_confirmation")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parent schemas are required and their rows stay in place."""


def downgrade() -> None:
    """Restore both parent revision markers."""
