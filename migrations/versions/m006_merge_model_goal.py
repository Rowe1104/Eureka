"""Join the deployed offline-model and goal-compilation histories."""

revision = "m006_merge_model_goal"
down_revision = ("m005_offline_model", "m006_goal_compilation")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Both parent revisions already supply their respective schema."""


def downgrade() -> None:
    """Alembic restores both parent version rows without changing data."""
