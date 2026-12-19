"""Store an optional transcript on each call."""

import sqlalchemy as sa
from alembic import op

revision = "0012_call_transcript"
down_revision = "0011_archive_jobs"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("transcript_text", sa.Text()),
    ("transcript_engine", sa.String(20)),
    ("transcript_model", sa.String(200)),
    ("transcript_language", sa.String(20)),
    ("transcript_created_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, column_type in _COLUMNS:
        op.add_column("calls", sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    for name, _column_type in reversed(_COLUMNS):
        op.drop_column("calls", name)
