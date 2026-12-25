"""Let an Ingest API sender name a document with its own key.

external_id is optional. A Knowledge Base holds at most one live document per key, so a sender that resends after
a lost response gets 409 EXTERNAL_ID_EXISTS with the document's id instead of a second copy.

Revision ID: 0044_document_external_id
Revises: 0043_buddhist_year_dates
"""
import sqlalchemy as sa
from alembic import op


revision = "0044_document_external_id"
down_revision = "0043_buddhist_year_dates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A fresh install already has both: 0001 creates the tables from the current models. They are checked one by one
    # because an interrupted run on SQLite, or create_all in development, can leave only some of them.
    inspector = sa.inspect(op.get_bind())
    if "external_id" not in {column["name"] for column in inspector.get_columns("documents")}:
        op.add_column("documents", sa.Column("external_id", sa.String(200), nullable=True))
    if "uq_document_external_id_live" not in {index["name"] for index in inspector.get_indexes("documents")}:
        op.create_index("uq_document_external_id_live", "documents", ["knowledge_base_id", "external_id"], unique=True,
                        postgresql_where=sa.text("deleted_at IS NULL AND external_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index("uq_document_external_id_live", table_name="documents")
    op.drop_column("documents", "external_id")
