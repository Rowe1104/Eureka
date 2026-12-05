"""Join ARP and controlled sessions. The session branch supplies the shared event allowlist."""

revision = "m009_merge_arp_sessions"
down_revision = ("m008_arp", "m008_sessions")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parent schemas and their history are present."""


def downgrade() -> None:
    """Restore the two parent revision rows."""
