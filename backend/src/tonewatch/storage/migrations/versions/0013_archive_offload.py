"""Track offloaded recordings and log every archive upload attempt."""

import sqlalchemy as sa
from alembic import op

revision = "0013_archive_offload"
down_revision = "0012_call_transcript"
branch_labels = None
depends_on = None

_RECORDING_COLUMNS = (
    ("archived_target_id", sa.String(100)),
    ("archived_key", sa.Text()),
    ("archived_sha256", sa.String(64)),
    ("archived_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, column_type in _RECORDING_COLUMNS:
        op.add_column("recordings", sa.Column(name, column_type, nullable=True))
    op.create_table(
        "archive_attempts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "job_id",
            sa.Integer(),
            sa.ForeignKey("archive_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "call_id",
            sa.Uuid(),
            sa.ForeignKey("calls.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_id", sa.String(100), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=True),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_archive_attempts_created_at", "archive_attempts", ["created_at"])
    op.create_index("ix_archive_attempts_target_id", "archive_attempts", ["target_id"])


def downgrade() -> None:
    op.drop_index("ix_archive_attempts_target_id", table_name="archive_attempts")
    op.drop_index("ix_archive_attempts_created_at", table_name="archive_attempts")
    op.drop_table("archive_attempts")
    for name, _column_type in reversed(_RECORDING_COLUMNS):
        op.drop_column("recordings", name)
