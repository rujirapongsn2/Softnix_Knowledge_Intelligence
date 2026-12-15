"""Knowledge Base copies. Unpublished targets use the existing deleted_at visibility barrier."""

import hashlib
import hmac
import json
import logging
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Header, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from . import services
from .audit import record_audit
from .config import get_settings
from .copy_graph import copy_graph
from .db import get_db
from .metadata_extraction import update_status
from .job_queue import ClaimLost, lock_knowledge_base_graph
from .models import (
    CopyItem,
    Document,
    DocumentChunk,
    DocumentMetadataTemplate,
    DocumentMetadataValue,
    JobType,
    KbOwner,
    KnowledgeBase,
    KnowledgeCopy,
    ProcessingJob,
    User,
    uuid4,
)
from .provider_holds import held_job_types, provider_of, wait_for_provider
from .remote_index import IN_FLIGHT_STATUSES
from .retrieval import LightRAGRetrievalEngine
from .security import assert_kb_edit, current_admin

BATCH_SIZE = 10
router = APIRouter(prefix="/api/v1")
logger = logging.getLogger(__name__)


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    copy_cover: bool = True
    copy_retrieval_policy: bool = True
    copy_document_templates: bool = True
    include_inactive_templates: bool = False
    copy_reference_files: bool = True
    preserve_manual_metadata: bool = True
    reuse_embeddings: bool = True
    include_failed_documents: bool = False


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["structure_only", "full_copy", "append"] = "structure_only"
    target_id: str | None = Field(default=None, min_length=1, max_length=36)
    options: Options = Field(default_factory=Options)

    @model_validator(mode="after")
    def validate_target(self):
        if (self.mode == "append") != (self.target_id is not None):
            raise ValueError("Only append requires a target_id")
        return self


class RequestCopy(Preview):
    model_config = ConfigDict(str_strip_whitespace=True)
    preview_token: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    name: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_name(self):
        if (self.mode == "append") == (self.name is not None):
            raise ValueError("Provide a name only for a new Knowledge Base")
        return self


def _destination(db, user, source, target, *, lock=False):
    if source == target:
        raise HTTPException(409, "SAME_KNOWLEDGE_BASE")
    kb = db.get(KnowledgeBase, target, populate_existing=True, with_for_update=lock)
    assert_kb_edit(db, user, target)
    if kb.status not in ("active", "draft"):
        raise HTTPException(409, "TARGET_UNAVAILABLE")
    return kb


def _target_id(copy):
    # target_id on the job's copy row always identifies its private staging KB.
    return copy.options["destination_id"] if copy.mode == "append" else copy.target_id


def _selection(db, source, payload, actor):
    """One statement supplies both the displayed totals and the confirmed item set."""
    states = ["completed"]
    if payload.options.include_failed_documents:
        states.append("failed")
    other = aliased(Document)
    query = db.query(
        Document.id,
        Document.checksum_sha256,
        Document.status,
        Document.file_size,
        Document.reference_file_size,
        Document.metadata_template_id,
        Document.reference_file_checksum_sha256,
        Document.metadata_revision,
        Document.embedding_signature,
    ).filter(
        Document.knowledge_base_id == source,
        Document.live(),
        Document.status.in_(states if payload.mode != "structure_only" else []),
    )
    if payload.target_id:
        query = query.outerjoin(
            other,
            (other.knowledge_base_id == payload.target_id)
            & other.live()
            & (other.checksum_sha256 == Document.checksum_sha256),
        ).add_columns(other.id.label("existing"))
    rows = query.order_by(Document.id).all()
    if not payload.target_id:
        return rows, [], None
    snapshot = [actor, source, payload.target_id, payload.options.model_dump(), [tuple(row) for row in rows]]
    token = hmac.new(
        get_settings().app_secret_key.encode(), json.dumps(snapshot, sort_keys=True).encode(), "sha256"
    ).hexdigest()
    return [r for r in rows if not r.existing], [r for r in rows if r.existing], token


def _templates(db, source, payload, selected):
    options = payload.options
    q = db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=source)
    referenced = {r.metadata_template_id for r in selected if r.metadata_template_id}
    if payload.target_id:
        return q.filter(DocumentMetadataTemplate.id.in_(referenced)).all()
    wanted = DocumentMetadataTemplate.is_active.is_(True) if not options.include_inactive_templates else True
    return q.filter(
        or_(DocumentMetadataTemplate.id.in_(referenced), wanted if options.copy_document_templates else False)
    ).all()


@router.post("/knowledge-bases/{kb_id}/duplicate-preview")
def preview(kb_id: str, payload: Preview, db: Session = Depends(get_db), user: User = Depends(current_admin)):
    assert_kb_edit(db, user, kb_id)
    if payload.target_id:
        _destination(db, user, kb_id, payload.target_id)
    selected, duplicates, token = _selection(db, kb_id, payload, user.id)
    count = len(selected)
    size = sum(r.file_size for r in selected)
    refs = sum(r.reference_file_size or 0 for r in selected)
    doc_ids = [r.id for r in selected if r.status == "completed"]
    indexed = len(doc_ids)
    reusable = 0
    enabled = services.EmbeddingClient().enabled
    vector = DocumentChunk.embedding.is_not(None)
    if db.get_bind().dialect.name == "sqlite":
        vector = vector & (func.json_type(DocumentChunk.embedding) == "array")
    vectors = db.query(DocumentChunk.document_id).filter(DocumentChunk.document_id.in_(doc_ids), vector)
    with_vectors = vectors.distinct().count()
    if payload.options.reuse_embeddings:
        reusable = (
            vectors.join(Document, Document.id == DocumentChunk.document_id)
            .filter(
                Document.embedding_signature == services.embedding_signature(),
                ~Document.id.in_(
                    db.query(DocumentChunk.document_id).filter(
                        DocumentChunk.knowledge_base_id == kb_id, ~vector
                    )
                ),
            )
            .distinct()
            .count()
        )
    total = db.query(Document.id).filter(Document.knowledge_base_id == kb_id, Document.live()).count()
    return dict(
        documents=count,
        duplicates=len(duplicates),
        preview_token=token,
        reusable=reusable,
        rebuild=(indexed if enabled else with_vectors) - reusable,
        embedding_enabled=enabled,
        ocr=0,
        skipped=total - count,
        templates=len(_templates(db, kb_id, payload, selected)),
        bytes=(size or 0) + ((refs or 0) if payload.options.copy_reference_files else 0),
        reindex=indexed if LightRAGRetrievalEngine().enabled else 0,
    )


def _file(source, dest, checksum=None):
    root = get_settings().file_root.resolve()
    if not source.resolve().is_relative_to(root) or not dest.resolve().is_relative_to(root):
        raise ValueError("INVALID_FILE_PATH")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(uuid4() + ".part")
    try:
        digest = hashlib.sha256()
        with source.open("rb") as src, temp.open("xb") as out:
            while block := src.read(1024 * 1024):
                digest.update(block)
                out.write(block)
        if checksum and digest.hexdigest() != checksum:
            raise ValueError("CHECKSUM_MISMATCH")
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


def _audit(db, copy, event, actor=None):
    record_audit(
        db,
        "knowledge_base.duplicate." + event,
        actor or copy.actor_id,
        "knowledge_base",
        _target_id(copy),
        dict(source_id=copy.source_id, job_id=copy.id, mode=copy.mode),
    )


def _existing(db, user, key, digest):
    prior = db.query(KnowledgeCopy).filter_by(actor_id=user.id, request_key=key).first()
    if prior and prior.request_hash != digest:
        raise HTTPException(409, "IDEMPOTENCY_KEY_CONFLICT")
    if prior:
        return _view(db, user, prior, db.get(ProcessingJob, prior.id))


@router.post("/knowledge-bases/{kb_id}/duplicate", status_code=202)
def duplicate(
    kb_id: str,
    payload: RequestCopy,
    idempotency_key: str = Header(min_length=1, max_length=128, pattern=r"^[!-~]+$"),
    db: Session = Depends(get_db),
    user: User = Depends(current_admin),
):
    assert_kb_edit(db, user, kb_id)
    digest = hashlib.sha256((kb_id + "|" + payload.model_dump_json(exclude_none=True)).encode()).hexdigest()
    prior = _existing(db, user, idempotency_key, digest)
    if prior:
        return prior
    src, opts = db.get(KnowledgeBase, kb_id), payload.options
    if src.status == "disabled":
        raise HTTPException(409, "Disabled Knowledge Base")
    staged = payload.mode != "structure_only"
    destination = None
    if payload.target_id:
        destination = _destination(db, user, kb_id, payload.target_id)
    selected, duplicates, token = _selection(db, kb_id, payload, user.id)
    if destination:
        if not hmac.compare_digest(token, payload.preview_token or ""):
            raise HTTPException(409, "PREVIEW_CHANGED")
        if not selected:
            raise HTTPException(409, "NO_NEW_DOCUMENTS")
    target = KnowledgeBase(
        id=uuid4(),
        name=destination.name if destination else payload.name,
        code=f"{src.code[:90]}-copy-{uuid4()[:12]}",
        description=src.description,
        icon=src.icon if opts.copy_cover else "auto",
        default_language=src.default_language,
        entity_schema=src.entity_schema,
        relationship_schema=src.relationship_schema,
        status="draft",
        retrieval_config=src.retrieval_config
        if opts.copy_retrieval_policy
        else services.DEFAULT_RETRIEVAL_CONFIG,
        deleted_at=datetime.utcnow() if staged else None,
    )
    db.add(target)
    db.flush()
    if not destination:
        db.add(KbOwner(kb_id=target.id, user_id=user.id))
    ids = {}
    for template in _templates(db, kb_id, payload, selected):
        ids[template.id] = uuid4()
        db.add(
            DocumentMetadataTemplate(
                id=ids[template.id],
                knowledge_base_id=target.id,
                code=template.code,
                name=template.name,
                description=template.description,
                base_document_type=template.base_document_type,
                fields=template.fields,
                custom_fields=template.custom_fields,
                version=template.version,
                is_active=template.is_active and opts.copy_document_templates,
            )
        )
    job = ProcessingJob(
        knowledge_base_id=payload.target_id or target.id,
        job_type=JobType.DUPLICATE_KB,
        status="queued" if staged else "completed",
        current_stage="queued" if staged else "completed",
        progress_percent=0 if staged else 100,
    )
    db.add(job)
    db.flush()
    copy = KnowledgeCopy(
        request_key=idempotency_key,
        request_hash=digest,
        id=job.id,
        source_id=kb_id,
        target_id=target.id,
        mode=payload.mode,
        actor_id=user.id,
        options=opts.model_dump() | ({"destination_id": destination.id} if destination else {}),
        template_ids=ids,
    )
    db.add(copy)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        prior = _existing(db, user, idempotency_key, digest)
        if prior:
            return prior
        raise
    if staged:
        db.add_all(
            CopyItem(
                job_id=job.id,
                source_id=d.id,
                status="skipped_duplicate",
                source_fingerprint=d.checksum_sha256,
            )
            for d in duplicates
        )
        db.add_all(CopyItem(job_id=job.id, source_id=d.id) for d in selected)
    _audit(db, copy, "start")
    if not staged:
        _audit(db, copy, "completed")
    cover = None
    try:
        if not destination and opts.copy_cover and src.cover_image_path:
            root = get_settings().file_root
            path = root / src.cover_image_path
            target.cover_image_path = f"knowledge-base-covers/{target.id}/{uuid4()}{path.suffix}"
            target.cover_image_mime_type = src.cover_image_mime_type
            cover = root / target.cover_image_path
            _file(path, cover)
        db.commit()
    except Exception as exc:
        if cover and cover.resolve().is_relative_to(get_settings().file_root.resolve()):
            cover.unlink(missing_ok=True)
        if isinstance(exc, (ValueError, OSError)):
            raise HTTPException(409, "COVER_COPY_FAILED") from exc
        raise
    return _view(db, user, copy, job)


def _jobs(db, user):
    q = db.query(KnowledgeCopy, ProcessingJob).join(ProcessingJob, ProcessingJob.id == KnowledgeCopy.id)
    return q if user.role == "admin" else q.filter(KnowledgeCopy.actor_id == user.id)


def _view(db, user, copy, job, offset=0, limit=20):
    items = db.query(CopyItem).filter_by(job_id=job.id)
    counts = dict(items.with_entities(CopyItem.status, func.count()).group_by(CopyItem.status).all())
    # Job ownership permits cancellation even after source access is revoked.
    try:
        assert_kb_edit(db, user, copy.source_id)
        if copy.mode == "append":
            _destination(db, user, copy.source_id, _target_id(copy))
        source_access = True
    except HTTPException as exc:
        if exc.status_code not in (403, 404, 409):
            raise
        source_access = False
    errors = (
        items.outerjoin(
            Document, (Document.id == CopyItem.source_id) & (Document.knowledge_base_id == copy.source_id)
        )
        .filter(CopyItem.status == "failed")
        .with_entities(
            CopyItem.source_id,
            CopyItem.error,
            Document.original_filename,
            Document.mime_type,
            Document.title,
            Document.deleted_at,
        )
        .order_by(CopyItem.source_id)
        .offset(offset)
        .limit(limit)
    )
    return dict(
        id=job.id,
        name=db.get(KnowledgeBase, _target_id(copy)).name if source_access else "—",
        target_id=_target_id(copy),
        source_id=copy.source_id,
        mode=copy.mode,
        status=job.status,
        stage=job.current_stage,
        progress_percent=job.progress_percent,
        source_name=db.get(KnowledgeBase, copy.source_id).name if source_access else "—",
        skipped=counts.get("skipped_duplicate", 0),
        total=sum(counts.values()),
        completed=counts.get("done", 0),
        failed=counts.get("failed", 0),
        cancelling=copy.cancelled,
        error=job.error_code,
        source_access=source_access,
        errors=[
            dict(
                document_id=i.source_id,
                error=i.error,
                filename=i.original_filename,
                title=i.title,
                mime_type=i.mime_type,
                available=i.deleted_at is None and bool(i.original_filename),
            )
            for i in (errors if source_access else [])
        ],
    )


@router.get("/duplication-jobs")
def jobs(db: Session = Depends(get_db), user: User = Depends(current_admin)):
    rows = _jobs(db, user).filter(ProcessingJob.status.in_(["running", "queued", "failed"]))
    return [_view(db, user, c, j) for c, j in rows.order_by(ProcessingJob.created_at.desc())]


@router.get("/duplication-jobs/by-request")
def by_request(
    idempotency_key: str = Header(min_length=1, max_length=128, pattern=r"^[!-~]+$"),
    db: Session = Depends(get_db),
    user: User = Depends(current_admin),
):
    # Resolve an ambiguous submission without sending a second create request.
    row = (
        _jobs(db, user)
        .filter(KnowledgeCopy.actor_id == user.id, KnowledgeCopy.request_key == idempotency_key)
        .first()
    )
    return _view(db, user, *row) if row else None


@router.get("/duplication-jobs/{job_id}")
def detail(
    job_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(current_admin),
):
    row = _jobs(db, user).filter(KnowledgeCopy.id == job_id).first()
    if not row:
        raise HTTPException(404)
    return _view(db, user, *row, offset, limit)


@router.post("/duplication-jobs/{job_id}/{action}")
def control(
    job_id: str,
    action: Literal["retry", "cancel"],
    db: Session = Depends(get_db),
    user: User = Depends(current_admin),
):
    db.query(ProcessingJob.id).filter_by(id=job_id).with_for_update().first()
    row = _jobs(db, user).filter(KnowledgeCopy.id == job_id).with_for_update().first()
    if not row:
        raise HTTPException(404)
    copy, job = row
    if job.status in ("completed", "cancelled") or (action == "retry" and job.status != "failed"):
        raise HTTPException(409, "Invalid copy state")
    if action == "cancel":
        copy.cancelled = True
    elif not copy.cancelled:
        assert_kb_edit(db, user, copy.source_id)
        if copy.mode == "append":
            _destination(db, user, copy.source_id, _target_id(copy))
        db.query(CopyItem).filter_by(job_id=job_id, status="failed").update(
            dict(status="pending", error=None)
        )
    if job.status in ("failed", "queued"):
        job.status, job.current_stage, job.next_attempt_at = "queued", "queued", datetime.utcnow()
        job.error_code, job.error_message, job.lost_count, job.deferral_count = None, None, 0, 0
    _audit(db, copy, action, user.id)
    db.commit()
    return _view(db, user, copy, job)


_FIELDS = (
    "original_filename mime_type file_size checksum_sha256 title document_type metadata_template_name "
    "metadata_template_version metadata_template_fields document_metadata metadata_observations "
    "metadata_status metadata_revision metadata_search_text published_at tags legal_metadata"
).split()


def _fingerprint(source, include_reference):
    # Readiness cache writes update updated_at. Hash only the inputs to this copy.
    fields = _FIELDS + [
        "metadata_template_id",
        "extracted_text",
        "status",
        "error_code",
        "storage_path",
        "embedding_signature",
    ]
    if include_reference:
        fields += [
            "reference_file_" + k for k in ("path", "size", "filename", "mime_type", "checksum_sha256")
        ]
    data = {key: getattr(source, key) for key in fields}
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, default=str, ensure_ascii=False).encode()
    ).hexdigest()


def _copy_folder(copy):
    if copy.mode == "append":
        return get_settings().file_root / _target_id(copy) / "copies" / copy.id
    return get_settings().file_root / copy.target_id


def _prepare(db, copy, item, source):
    root = _copy_folder(copy)
    path = root / (item.target_id + Path(source.storage_path).suffix)
    _file(Path(source.storage_path), path, source.checksum_sha256)
    template = source.metadata_template_id
    doc = Document(
        id=item.target_id,
        knowledge_base_id=copy.target_id,
        storage_path=str(path),
        stored_filename=path.name,
        status="indexing",
        extracted_text=source.extracted_text,
        metadata_template_id=template
        if (template or "").startswith("system:")
        else copy.template_ids.get(template),
        **{k: getattr(source, k) for k in _FIELDS},
    )
    if source.reference_file_path and copy.options["copy_reference_files"]:
        ref = Path(source.reference_file_path)
        dest = root / (doc.id + "-reference" + ref.suffix)
        _file(ref, dest, source.reference_file_checksum_sha256)
        doc.reference_file_path = str(dest)
        for suffix in ("filename", "size", "checksum_sha256", "mime_type"):
            key = "reference_file_" + suffix
            setattr(doc, key, getattr(source, key))
    if doc.metadata_status in ("queued", "running"):
        update_status(doc)
    if not copy.options["preserve_manual_metadata"]:
        doc.metadata_observations = {
            key: obs
            for key, obs in (doc.metadata_observations or {}).items()
            if obs.get("origin") == "document_extraction" and not obs.get("locked")
        }
        doc.document_metadata = {
            k: v for k, v in doc.document_metadata.items() if k in doc.metadata_observations
        }
        update_status(doc)
        doc.metadata_search_text = services.metadata_search_text(
            doc.metadata_template_fields, services.usable_values(doc)
        )
    db.add(doc)
    db.flush()
    services.sync_document_metadata_values(db, doc)
    if source.status == "failed":
        # A copied failure must never trigger the automatic unavailable-document recovery.
        doc.status, doc.error_code = "failed", "SOURCE_DOCUMENT_FAILED"
        doc.error_message = source.error_code
        return doc
    if not (doc.extracted_text or "").strip():
        raise ValueError("MISSING_TEXT")
    chunks = db.query(DocumentChunk).filter_by(document_id=source.id).all()
    if chunks:
        reuse = (
            copy.options["reuse_embeddings"]
            and source.embedding_signature == services.embedding_signature()
            and all(
                c.embedding is not None
                and len(c.embedding) == get_settings().embedding_dimension
                and hashlib.sha256(c.content.encode()).hexdigest() == c.content_sha256
                for c in chunks
            )
        )
        for chunk in chunks:
            db.add(
                DocumentChunk(
                    document_id=doc.id,
                    knowledge_base_id=copy.target_id,
                    embedding=chunk.embedding if reuse else None,
                    **{
                        k: getattr(chunk, k)
                        for k in (
                            "chunk_index",
                            "content",
                            "content_sha256",
                            "char_start",
                            "char_end",
                            "token_count",
                            "section_kind",
                            "section_number",
                            "section_label",
                        )
                    },
                )
            )
        if reuse:
            doc.embedding_signature = source.embedding_signature
        db.flush()
    else:
        services.replace_document_chunks(db, doc, doc.extracted_text)
    required = any(c.embedding is not None for c in chunks) or services.EmbeddingClient().enabled
    expected_count = len(chunks) or db.query(DocumentChunk).filter_by(document_id=doc.id).count()
    if not expected_count:
        raise ValueError("MISSING_CHUNKS")
    if not doc.embedding_signature:
        services.embed_document_chunks(db, doc.id)
    if required:
        db.flush()
        vectors = db.query(DocumentChunk.embedding).filter_by(document_id=doc.id).yield_per(100)
        count = 0
        for (vector,) in vectors:
            if vector is None or len(vector) != get_settings().embedding_dimension:
                raise ValueError("EMBEDDING_INCOMPLETE")
            count += 1
        if count != expected_count:
            raise ValueError("EMBEDDING_INCOMPLETE")
    return doc


def _skip_duplicate(db, copy, item, source, engine):
    # Only retire the private ID allocated to this job, never the matching live document.
    if item.remote_started:
        _purge(engine, _target_id(copy), {item.target_id})
        item.remote_started = False
    staged = db.query(Document).filter_by(id=item.target_id, knowledge_base_id=copy.target_id).first()
    if staged:
        for model in (DocumentMetadataValue, DocumentChunk):
            db.query(model).filter_by(document_id=staged.id).delete(synchronize_session=False)
        db.delete(staged)
    folder = _copy_folder(copy)
    if folder.resolve().is_relative_to(get_settings().file_root.resolve()):
        for path in folder.glob(item.target_id + "*"):
            if path.is_file():
                path.unlink()
    item.status, item.error = "skipped_duplicate", None
    item.source_fingerprint = source.checksum_sha256


def _process(db, job, copy, item, engine):
    source = (
        db.query(Document)
        .filter_by(id=item.source_id, knowledge_base_id=copy.source_id)
        .filter(Document.live())
        .first()
    )
    if not source or (
        source.status != "completed"
        and not (source.status == "failed" and copy.options["include_failed_documents"])
    ):
        raise ValueError("SOURCE_CHANGED")
    if (
        copy.mode == "append"
        and db.query(Document.id)
        .filter_by(
            knowledge_base_id=_target_id(copy), checksum_sha256=source.checksum_sha256, deleted_at=None
        )
        .first()
    ):
        return _skip_duplicate(db, copy, item, source, engine)
    doc = db.get(Document, item.target_id)
    fingerprint = _fingerprint(source, copy.options["copy_reference_files"])
    if doc and item.source_fingerprint != fingerprint:
        # Retry a changed document only after retiring its previous remote track.
        if item.remote_started:
            _purge(engine, _target_id(copy), {doc.id})
        for model in (DocumentMetadataValue, DocumentChunk):
            db.query(model).filter_by(document_id=doc.id).delete(synchronize_session=False)
        db.delete(doc)
        db.flush()
        item.remote_started = False
        doc = None
        db.commit()
    if doc is None:
        item.source_fingerprint = fingerprint
        doc = _prepare(db, copy, item, source)
    if doc.status != "failed":
        if engine.enabled:
            item.remote_started = True
            job.current_stage = "indexing"
            db.commit()  # Stable target ID and files survive a restart during remote indexing.
            # Index under the final namespace without publishing the staged row on engine commits.
            indexed = doc
            if copy.mode == "append":
                indexed = Document(
                    id=doc.id,
                    knowledge_base_id=_target_id(copy),
                    title=doc.title,
                    original_filename=doc.original_filename,
                )
            services.index_in_engine(db, engine, indexed, doc.extracted_text, job)
            doc.external_engine_id = indexed.external_engine_id
        elif item.remote_started:
            raise ValueError("RETRIEVAL_ENGINE_UNAVAILABLE")
        doc.status, doc.indexed_at = "completed", datetime.utcnow()
    item.status, item.error = "done", None


def _purge(engine, kb_id, document_ids):
    if not engine.enabled:
        raise ValueError("RETRIEVAL_ENGINE_UNAVAILABLE")
    matches = [
        r
        for r in engine.list_remote_documents()
        if r.get("knowledge_base_id") == kb_id and r.get("document_id") in document_ids
    ]
    if any(str(r.get("status", "")).lower() in IN_FLIGHT_STATUSES for r in matches):
        raise ValueError("RETRIEVAL_ENGINE_BUSY")
    if matches:
        engine.delete_remote_documents([r["id"] for r in matches])


def _yield_batch(db, job, stage):
    job.status, job.current_stage = "queued", stage
    job.next_attempt_at = datetime.utcnow()
    db.commit()


def _cleanup(db, copy, job, engine):
    job.current_stage = "cleaning"
    db.commit()
    target = db.get(KnowledgeBase, copy.target_id)
    if not target.deleted_at or target.id == copy.source_id:
        raise ValueError("TARGET_PUBLISHED")
    remote = db.query(CopyItem).filter_by(job_id=job.id, remote_started=True)
    batch = remote.order_by(CopyItem.target_id).limit(BATCH_SIZE).all()
    if batch:
        _purge(engine, _target_id(copy), {item.target_id for item in batch})
        for item in batch:
            item.remote_started = False
        job.deferral_count = 0
        db.commit()
    if remote.first():
        return _yield_batch(db, job, "cleaning")
    root = get_settings().file_root
    folders = [_copy_folder(copy)]
    if copy.mode != "append":
        folders.append(root / "knowledge-base-covers" / target.id)
    for folder in folders:
        if folder.exists() and folder.resolve().is_relative_to(root.resolve()):
            shutil.rmtree(folder)
    for model in (DocumentMetadataValue, DocumentChunk, Document, DocumentMetadataTemplate):
        db.query(model).filter_by(knowledge_base_id=target.id).delete(synchronize_session=False)
    target.cover_image_path = target.cover_image_mime_type = None
    target.status = "deleted"
    job.error_code = job.error_message = None
    job.status = job.current_stage = "cancelled"
    _audit(db, copy, "cancelled")
    db.commit()


def _check_source(db, copy):
    actor = db.get(User, copy.actor_id, populate_existing=True)
    source = db.get(KnowledgeBase, copy.source_id, populate_existing=True)
    if not actor or not actor.is_active or not source or source.status == "disabled":
        raise ValueError("SOURCE_UNAVAILABLE")
    assert_kb_edit(db, actor, copy.source_id)
    if copy.mode == "append":
        try:
            _destination(db, actor, copy.source_id, _target_id(copy))
        except HTTPException as exc:
            raise ValueError("TARGET_UNAVAILABLE") from exc


def _code(exc):
    if isinstance(exc, FileNotFoundError):
        return "FILE_NOT_FOUND"
    if isinstance(exc, HTTPException):
        return "SOURCE_UNAVAILABLE"
    return str(exc) if re.fullmatch("[A-Z_]{3,90}", str(exc)) else "COPY_FAILED"


def _publish_append(db, copy, documents):
    """Publish only the staged rows. A concurrent upload must never be replaced."""
    dest = _target_id(copy)
    _destination(db, db.get(User, copy.actor_id), copy.source_id, dest, lock=True)
    staged = db.query(Document).filter_by(knowledge_base_id=copy.target_id)
    # Another upload may have finished after remote indexing. Reconcile outside
    # the publication transaction so no external calls hold the graph locks.
    other = aliased(Document)
    conflicts = (
        staged.join(
            other,
            (other.knowledge_base_id == dest)
            & other.live()
            & (Document.checksum_sha256 == other.checksum_sha256),
        )
        .with_entities(Document.id)
        .all()
    )
    if conflicts:
        db.query(CopyItem).filter(
            CopyItem.job_id == copy.id, CopyItem.target_id.in_([d.id for d in conflicts])
        ).update({"status": "pending"}, synchronize_session=False)
        return False
    mapping = dict(copy.template_ids)
    templates = (
        db.query(DocumentMetadataTemplate)
        .filter_by(knowledge_base_id=dest)
        .order_by(DocumentMetadataTemplate.is_active.desc(), DocumentMetadataTemplate.id)
        .all()
    )

    def schema(t):
        return json.dumps(
            [t.name, t.base_document_type, t.fields, t.custom_fields, t.version], sort_keys=True
        )

    catalog = {}
    for existing in templates:
        catalog.setdefault(schema(existing), existing)
    codes = {t.code for t in templates}
    used = {r.metadata_template_id for r in staged.with_entities(Document.metadata_template_id).distinct()}
    for template in db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=copy.target_id).all():
        if template.id not in used:
            db.delete(template)
            continue
        existing = catalog.get(schema(template))
        if existing:
            staged.filter_by(metadata_template_id=template.id).update(
                {"metadata_template_id": existing.id}, synchronize_session=False
            )
            mapping = {k: existing.id if v == template.id else v for k, v in mapping.items()}
            db.delete(template)
        else:
            catalog[schema(template)] = template
            if template.code in codes:
                template.code = f"{template.code[:80]}-copy-{template.id}"
            codes.add(template.code)
            template.knowledge_base_id = dest
            template.is_active = False
    copy.template_ids = mapping
    db.flush()
    if staged.update({"knowledge_base_id": dest}, synchronize_session=False) != len(documents):
        raise ValueError("STAGING_INCOMPLETE")
    for model in (DocumentChunk, DocumentMetadataValue):
        db.query(model).filter_by(knowledge_base_id=copy.target_id).update(
            {"knowledge_base_id": dest}, synchronize_session=False
        )
    db.get(KnowledgeBase, copy.target_id).status = "deleted"
    return True


def run_copy(db, job):
    copy = db.get(KnowledgeCopy, job.id)
    engine = LightRAGRetrievalEngine()
    try:
        job.error_code = job.error_message = None
        job.attempt_count += 1
        job.current_stage = "copying"
        db.commit()
        if copy.cancelled:
            return _cleanup(db, copy, job, engine)
        rows = db.query(CopyItem).filter_by(job_id=job.id)
        items = rows.with_entities(CopyItem.source_id, CopyItem.target_id, CopyItem.status).all()
        done = sum(i.status in ("done", "skipped_duplicate") for i in items)
        pending = rows.filter_by(status="pending")
        for item in pending.order_by(CopyItem.source_id).limit(BATCH_SIZE).all():
            if db.query(KnowledgeCopy.cancelled).filter_by(id=job.id).scalar():
                return _cleanup(db, copy, job, engine)
            # Keep cleanup runnable even when the AI provider is held.
            if JobType.PROCESS_DOCUMENT in held_job_types(db):
                job.status, job.current_stage = "queued", "waiting_for_provider"
                job.next_attempt_at = datetime.utcnow() + timedelta(seconds=60)
                db.commit()
                return
            _check_source(db, copy)
            try:
                _process(db, job, copy, item, engine)
                job.progress_percent = (done + 1) * 95 // len(items)
                job.current_stage = "copying"
                db.commit()
                done += 1
            except ClaimLost:
                raise
            except Exception as exc:
                db.rollback()
                logger.exception("Copy item failed: %s", item.source_id)
                if db.query(KnowledgeCopy.cancelled).filter_by(id=job.id).scalar():
                    return _cleanup(db, copy, job, engine)
                code = _code(exc)
                if provider_of(code) and wait_for_provider(db, job, code):
                    db.commit()
                    return
                item.status, item.error = "failed", code
                db.commit()
                if item.error.startswith(("LLM_", "EMBEDDING_", "RETRIEVAL_ENGINE_UNAVAILABLE")):
                    raise ValueError("COPY_ITEMS_FAILED") from exc
        if pending.first():
            return _yield_batch(db, job, "copying")
        # Serialize the last cancellation check with publication.
        db.query(ProcessingJob.id).filter_by(id=job.id).with_for_update().one()
        if db.query(KnowledgeCopy.cancelled).filter_by(id=job.id).with_for_update().scalar():
            return _cleanup(db, copy, job, engine)
        if done != len(items):
            raise ValueError("COPY_ITEMS_FAILED")
        _check_source(db, copy)
        for kb_id in sorted({copy.source_id, _target_id(copy)}):
            lock_knowledge_base_graph(db, kb_id)
        # Lock the documents through graph publication, streaming the text in small batches.
        documents = dict(
            rows.filter_by(status="done").with_entities(CopyItem.source_id, CopyItem.target_id).all()
        )
        versions = dict(
            rows.filter_by(status="done").with_entities(CopyItem.source_id, CopyItem.source_fingerprint).all()
        )
        for source in (
            db.query(Document)
            .filter(Document.id.in_(documents), Document.live(), Document.knowledge_base_id == copy.source_id)
            .populate_existing()
            .order_by(Document.id)
            .with_for_update()
            .yield_per(20)
        ):
            if versions[source.id] == _fingerprint(source, copy.options["copy_reference_files"]):
                del versions[source.id]
        changed = list(versions)
        if changed:
            rows.filter(CopyItem.source_id.in_(changed)).update(
                dict(status="failed", error="SOURCE_CHANGED"), synchronize_session=False
            )
            job.status = job.current_stage = "failed"
            job.error_code = "SOURCE_CHANGED"
            job.progress_percent = (done - len(changed)) * 95 // len(items)
            _audit(db, copy, "failed")
            db.commit()
            return
        if copy.mode == "append" and not _publish_append(db, copy, documents):
            return _yield_batch(db, job, "copying")
        if documents or copy.mode != "append":
            copy_graph(db, copy, documents, destination=_target_id(copy))
        if not copy.options["preserve_manual_metadata"]:
            db.flush()
            for doc in db.query(Document).filter(Document.id.in_(documents.values())).yield_per(100):
                services.sync_document_metadata_graph(db, doc)
        if copy.mode != "append":
            db.get(KnowledgeBase, copy.target_id).deleted_at = None
        job.status = job.current_stage = "completed"
        job.progress_percent = 100
        _audit(db, copy, "completed")
        db.commit()
    except ClaimLost:
        raise
    except Exception as exc:
        db.rollback()
        logger.exception("KB copy failed: %s", job.id)
        db.query(ProcessingJob.id).filter_by(id=job.id).with_for_update().one()
        if (
            job.current_stage == "cleaning"
            and job.deferral_count < 8
            and _code(exc)
            in {"RETRIEVAL_ENGINE_BUSY", "RETRIEVAL_ENGINE_TIMEOUT", "RETRIEVAL_ENGINE_UNAVAILABLE"}
        ):
            job.status = "queued"
            job.deferral_count += 1
            job.next_attempt_at = datetime.utcnow() + timedelta(seconds=min(300, 2**job.deferral_count))
            job.error_code = _code(exc)
            db.commit()
            return
        # A cancel request may arrive while the worker is rolling back its final transaction.
        if (
            db.query(KnowledgeCopy.cancelled).filter_by(id=job.id).scalar()
            and job.current_stage != "cleaning"
        ):
            job.status, job.current_stage = "queued", "cleaning"
            job.next_attempt_at = datetime.utcnow()
            db.commit()
            return
        job.status = job.current_stage = "failed"
        job.error_code = _code(exc)
        _audit(db, copy, "failed")
        db.commit()
