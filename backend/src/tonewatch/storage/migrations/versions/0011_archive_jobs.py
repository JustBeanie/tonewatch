"""Add the durable archive outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0011_archive_jobs"
down_revision = "0010_call_started_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "archive_jobs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "call_id",
            sa.Uuid(),
            sa.ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_id", sa.String(100), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("object_key", sa.Text(), nullable=True),
        sa.Column("sidecar_sha256", sa.String(64), nullable=True),
        sa.Column("bytes_uploaded", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.UniqueConstraint("call_id", "target_id", name="uq_archive_job_call_target"),
    )
    op.create_index("ix_archive_jobs_call_id", "archive_jobs", ["call_id"])
    op.create_index("ix_archive_jobs_next_attempt_at", "archive_jobs", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_archive_jobs_next_attempt_at", table_name="archive_jobs")
    op.drop_index("ix_archive_jobs_call_id", table_name="archive_jobs")
    op.drop_table("archive_jobs")
