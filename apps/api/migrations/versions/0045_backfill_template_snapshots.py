"""Give every document without a field snapshot the fields of its document type.

Documents created before snapshots existed (0019) kept no copy of their type's fields: they have no type name, or
the empty field list of the 0019 column default. The web shows the type's fields for them, but metadata-review and
the metadata export read only the snapshot: a value typed in was refused as "Unknown metadata field", and the
export listed the type with no fields. A snapshot that has fields, and a type name already recorded, are kept. A
custom type uses its current version, the only one left to read; a custom type whose row is gone keeps its id and
gets its profile's fields. Values and their search text are left as they are. Downgrade keeps the snapshots, which
older code reads the same way.

Revision ID: 0045_backfill_template_snapshots
Revises: 0044_document_external_id
"""
import sqlalchemy as sa
from alembic import op

from app.document_templates import SYSTEM_TEMPLATES, merge_profile_fields, normalize_field_definitions


revision = "0045_backfill_template_snapshots"
down_revision = "0044_document_external_id"
branch_labels = None
depends_on = None

documents = sa.table(
    "documents", sa.column("id"), sa.column("document_type"), sa.column("metadata_template_id"),
    sa.column("metadata_template_name"), sa.column("metadata_template_version"),
    sa.column("metadata_template_fields", sa.JSON()),
)
templates = sa.table(
    "document_metadata_templates", sa.column("id"), sa.column("name"), sa.column("version"),
    sa.column("base_document_type"), sa.column("fields", sa.JSON()), sa.column("custom_fields", sa.JSON()),
)


def _document_type(bind, template_id: str | None, profile: str) -> dict:
    row = bind.execute(sa.select(templates).where(templates.c.id == template_id)).mappings().first() if template_id else None
    if row:
        custom = normalize_field_definitions(row["custom_fields"] if row["custom_fields"] is not None else row["fields"])
        return {"id": row["id"], "name": row["name"], "version": row["version"],
                "fields": merge_profile_fields(row["base_document_type"], custom)}
    system = (next((item for item in SYSTEM_TEMPLATES if item["id"] == template_id), None)
              or next((item for item in SYSTEM_TEMPLATES if item["base_document_type"] == profile), SYSTEM_TEMPLATES[0]))
    return {**system, "fields": normalize_field_definitions(system["fields"])}


def upgrade() -> None:
    bind = op.get_bind()
    no_fields = sa.cast(documents.c.metadata_template_fields, sa.Text) == "[]"
    rows = bind.execute(sa.select(documents).where(documents.c.metadata_template_name.is_(None) | no_fields)).mappings().all()
    for row in rows:
        document_type = _document_type(bind, row["metadata_template_id"], row["document_type"])
        bind.execute(documents.update().where(documents.c.id == row["id"]).values(
            metadata_template_id=row["metadata_template_id"] or document_type["id"],
            metadata_template_name=row["metadata_template_name"] or document_type["name"],
            metadata_template_version=row["metadata_template_version"] or document_type["version"],
            metadata_template_fields=row["metadata_template_fields"] or document_type["fields"],
        ))


def downgrade() -> None:
    pass
