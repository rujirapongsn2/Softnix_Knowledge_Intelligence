"""Track resumable KB copies and the embedding profile of existing chunks."""

import sqlalchemy as sa
from alembic import op

revision = "0046_knowledge_copy"
down_revision = "0045_backfill_template_snapshots"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("documents", sa.Column("embedding_signature", sa.String(64)))
    op.create_table(
        "knowledge_copies",
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("actor_id", "request_key", name="uq_copy_request"),
        sa.Column("id", sa.String(36), sa.ForeignKey("processing_jobs.id"), primary_key=True),
        sa.Column("actor_id", sa.String(36), nullable=False, index=True),
        sa.Column("source_id", sa.String(36), sa.ForeignKey("knowledge_bases.id"), nullable=False),
        sa.Column(
            "target_id", sa.String(36), sa.ForeignKey("knowledge_bases.id"), nullable=False, unique=True
        ),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("template_ids", sa.JSON(), nullable=False),
        sa.Column("cancelled", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "knowledge_copy_items",
        sa.Column("source_fingerprint", sa.String(64)),
        sa.Column("job_id", sa.String(36), sa.ForeignKey("knowledge_copies.id"), primary_key=True),
        sa.Column("source_id", sa.String(36), primary_key=True),
        sa.Column("target_id", sa.String(36), unique=True, nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.String(100)),
        sa.Column("remote_started", sa.Boolean(), nullable=False),
    )


def downgrade():
    op.drop_table("knowledge_copy_items")
    op.drop_table("knowledge_copies")
    op.drop_column("documents", "embedding_signature")
