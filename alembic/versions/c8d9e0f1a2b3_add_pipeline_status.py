"""Persist scrape and summary stage outcomes and retryable summary failures."""

import sqlalchemy as sa

from alembic import op

revision: str = "c8d9e0f1a2b3"  # pragma: allowlist secret
down_revision: str = "b7c8d9e0f1a2"  # pragma: allowlist secret
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "pipeline_stage",
        sa.Column("stage", sa.Text(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(), nullable=False),
        sa.Column("last_success_at", sa.DateTime()),
        sa.Column("last_error_at", sa.DateTime()),
        sa.Column("last_error_class", sa.Text()),
        sa.Column("eligible_pending", sa.Integer()),
    )
    op.add_column(
        "documents",
        sa.Column("summary_failed", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("documents", "summary_failed")
    op.drop_table("pipeline_stage")
