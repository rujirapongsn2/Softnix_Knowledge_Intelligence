"""Project the selected evidence into a separate graph in the publish transaction."""

from sqlalchemy import func

from sqlalchemy.orm import aliased

from .models import (
    CopyItem,
    Document,
    DocumentChunk,
    Entity,
    EntitySource,
    GraphNodeLayout,
    GraphProjectionEvent,
    LegalFamily,
    LegalInstrument,
    LegalInstrumentRelation,
    Relationship,
    RelationshipSource,
    uuid4,
)

# Only platform links are identifiers. Evidence, labels and custom values are literal data.
_LINKS = {
    "document_id",
    "source_document_id",
    "target_document_id",
    "knowledge_base_id",
    "entity_id",
    "source_entity_id",
    "target_entity_id",
    "relationship_id",
    "instrument_id",
    "source_instrument_id",
    "target_instrument_id",
    "chunk_id",
}


def remap_links(value, ids):
    if isinstance(value, list):
        return [remap_links(v, ids) for v in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in _LINKS and isinstance(item, str):
            result[key] = ids.get(item, item)
        elif key == "chunk_ids" and isinstance(item, list):
            result[key] = [ids[c] for c in item if isinstance(c, str) and c in ids]
        else:
            result[key] = remap_links(item, ids)
    return result


def _identity(key, documents):
    parts = key.split(":")
    if len(parts) >= 3 and (
        parts[:2] == ["metadata", "document"] or (parts[0] == "legal" and parts[1] != "authority")
    ):
        parts[2] = documents.get(parts[2], parts[2])
    elif len(parts) == 2 and parts[0] == "legal":
        parts[1] = documents.get(parts[1], parts[1])
    return ":".join(parts)


def _existing_links(db, copy, destination):
    """Match confirmed duplicate endpoints without importing their evidence again."""
    target = aliased(Document)
    pairs = dict(
        db.query(Document.id, target.id)
        .select_from(Document)
        .join(CopyItem, CopyItem.source_id == Document.id)
        .join(target, target.checksum_sha256 == Document.checksum_sha256)
        .filter(
            CopyItem.job_id == copy.id,
            CopyItem.status == "skipped_duplicate",
            CopyItem.source_fingerprint == Document.checksum_sha256,
            Document.knowledge_base_id == copy.source_id,
            Document.live(),
            target.knowledge_base_id == destination,
            target.live(),
            target.status == "completed",
        )
        .all()
    )
    ids = dict(pairs)
    if not pairs:
        return ids
    instruments = {
        r.document_id: r.id
        for r in db.query(LegalInstrument.id, LegalInstrument.document_id).filter(
            LegalInstrument.knowledge_base_id == destination, LegalInstrument.document_id.in_(pairs.values())
        )
    }
    for inst in db.query(LegalInstrument.id, LegalInstrument.document_id).filter(
        LegalInstrument.knowledge_base_id == copy.source_id, LegalInstrument.document_id.in_(pairs)
    ):
        if pairs[inst.document_id] in instruments:
            ids[inst.id] = instruments[pairs[inst.document_id]]

    def endpoints(kb, doc_ids):
        return (
            db.query(Entity.id, Entity.identity_key, Entity.entity_type, EntitySource.document_id)
            .join(EntitySource, EntitySource.entity_id == Entity.id)
            .filter(
                Entity.knowledge_base_id == kb,
                Entity.deleted_at.is_(None),
                EntitySource.document_id.in_(doc_ids),
            )
        )

    linked = {
        (r.document_id, r.identity_key, r.entity_type): r.id for r in endpoints(destination, pairs.values())
    }
    for row in endpoints(copy.source_id, pairs):
        key = (pairs[row.document_id], _identity(row.identity_key, pairs), row.entity_type)
        if key in linked:
            ids[row.id] = linked[key]
    return ids


def copy_graph(db, copy, documents, *, destination):
    append = copy.mode == "append"
    projected = {Entity: set(), Relationship: set()}
    existing = _existing_links(db, copy, destination) if append else {}
    ids = {**existing, **documents, **copy.template_ids, copy.source_id: destination}

    # Legal provision evidence stores exact chunk IDs. Match by document and index.
    other = aliased(DocumentChunk)
    ids.update(
        db.query(DocumentChunk.id, other.id)
        .select_from(DocumentChunk)
        .join(CopyItem, CopyItem.source_id == DocumentChunk.document_id)
        .join(
            other,
            (other.document_id == CopyItem.target_id)
            & (other.chunk_index == DocumentChunk.chunk_index)
            & (other.content_sha256 == DocumentChunk.content_sha256),
        )
        .filter(CopyItem.job_id == copy.id, CopyItem.status == "done")
        .yield_per(500)
    )

    def rows(model):
        return db.query(model).filter_by(knowledge_base_id=copy.source_id)

    def clone(row, **changes):
        model = type(row)
        if append:
            if model is GraphNodeLayout:
                return  # Keep the destination layout.
            keys = {
                LegalFamily: ("normalized_key",),
                Entity: ("identity_key", "entity_type"),
                Relationship: ("source_entity_id", "target_entity_id", "relationship_type"),
            }.get(model)
            if keys:
                criteria = {key: changes.get(key, getattr(row, key)) for key in keys}
                match = db.query(model).filter_by(knowledge_base_id=destination, **criteria).first()
                if match:
                    if getattr(match, "deleted_at", None):
                        return
                    ids[row.id] = match.id
                    if model in projected:
                        match.source_count += changes["source_count"]
                        projected[model].add(match.id)
                    return
        values = {
            c.name: getattr(row, c.name)
            for c in row.__table__.columns
            if c.name not in ("created_at", "updated_at", "id", "knowledge_base_id")
        }
        ids[row.id] = uuid4()
        if model in projected:
            projected[model].add(ids[row.id])
        db.add(type(row)(id=ids[row.id], knowledge_base_id=destination, **(values | changes)))

    # Only retain ID maps between passes. Flush writes and release ORM objects in bounded batches.
    def batches(query):
        for n, row in enumerate(query.yield_per(250), 1):
            yield row
            if n % 250 == 0:
                db.flush()
        db.flush()

    def evidence(model):
        return (
            db.query(model)
            .join(CopyItem, CopyItem.source_id == model.document_id)
            .filter(CopyItem.job_id == copy.id, CopyItem.status == "done")
        )

    def counts(model, key):
        return dict(evidence(model).with_entities(key, func.count()).group_by(key).yield_per(500))

    nodes = counts(EntitySource, EntitySource.entity_id)
    edges = counts(RelationshipSource, RelationshipSource.relationship_id)
    instruments = rows(LegalInstrument).filter(LegalInstrument.document_id.in_(documents))
    families = instruments.with_entities(LegalInstrument.family_id)
    for family in batches(rows(LegalFamily).filter(LegalFamily.id.in_(families))):
        clone(family)
    new_instruments = set()
    for inst in batches(instruments):
        new_instruments.add(inst.id)
        clone(
            inst,
            document_id=documents[inst.document_id],
            family_id=ids.get(inst.family_id),
        )
    for node in batches(rows(Entity).filter_by(deleted_at=None)):
        if not copy.options["preserve_manual_metadata"] and node.origin == "metadata":
            continue
        if node.id not in nodes and (append or node.origin != "manual" or node.source_count):
            continue
        clone(
            node,
            identity_key=_identity(node.identity_key, documents),
            attributes=remap_links(node.attributes, ids),
            source_count=nodes.get(node.id, 0),
        )
    db.flush()
    for edge in batches(rows(Relationship).filter_by(deleted_at=None)):
        if not copy.options["preserve_manual_metadata"] and edge.origin == "metadata":
            continue
        if edge.source_entity_id not in ids or edge.target_entity_id not in ids:
            continue
        if edge.id not in edges and (append or edge.origin != "manual" or edge.source_count):
            continue
        clone(
            edge,
            source_entity_id=ids[edge.source_entity_id],
            target_entity_id=ids[edge.target_entity_id],
            attributes=remap_links(edge.attributes, ids),
            source_count=edges.get(edge.id, 0),
        )
    db.flush()
    for layout in batches(rows(GraphNodeLayout)):
        if layout.entity_id in ids:
            clone(layout, entity_id=ids[layout.entity_id])
    for rel in batches(rows(LegalInstrumentRelation)):
        if (
            append
            and rel.source_instrument_id not in new_instruments
            and rel.target_instrument_id not in new_instruments
        ):
            continue
        if rel.source_instrument_id in ids and (
            not rel.target_instrument_id or rel.target_instrument_id in ids
        ):
            clone(
                rel,
                source_instrument_id=ids[rel.source_instrument_id],
                target_instrument_id=ids.get(rel.target_instrument_id),
                relationship_id=ids.get(rel.relationship_id),
            )
    for model, kind, parent in [
        (EntitySource, "entity", Entity),
        (RelationshipSource, "relationship", Relationship),
    ]:
        key = kind + "_id"
        for new_id in projected[parent]:
            db.add(GraphProjectionEvent(event_type=kind, **{key: new_id}))
        for source in batches(evidence(model)):
            new_id = ids.get(getattr(source, key))
            if new_id:
                db.add(
                    model(**{key: new_id}, document_id=documents[source.document_id], excerpt=source.excerpt)
                )

    if append and new_instruments:
        from .legal_registry import resolve_instrument_statuses

        db.flush()
        resolve_instrument_statuses(db, destination)
