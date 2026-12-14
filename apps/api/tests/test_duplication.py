import os
import tempfile

_TEST_ROOT = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_ROOT}/skip.db"
os.environ["FILE_STORAGE_PATH"] = f"{_TEST_ROOT}/files"
os.environ["INITIAL_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["LIGHTRAG_BASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["LLM_API_KEY"] = ""
os.environ["EXT_OCR_KEY"] = ""
os.environ["APP_ENV"] = "test"

from fastapi.testclient import TestClient

from app.main import app
from app.models import AuditLog, Document, User

ADMIN = {"username": "admin", "password": "correct-horse-battery-staple"}


def client():
    with TestClient(app) as test_client:
        assert test_client.post("/api/v1/auth/login", json=ADMIN).status_code == 200
        yield test_client


import pytest


@pytest.fixture(autouse=True)
def _fresh_db():
    """Each test gets a clean database (tests share one process-wide SQLite)."""
    from app.db import Base, engine, SessionLocal

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        settings = __import__("app.config", fromlist=["get_settings"]).get_settings()
        db.add(
            User(
                username=settings.initial_admin_username,
                password_hash=__import__("app.security", fromlist=["password_hash"]).password_hash(
                    settings.initial_admin_password
                ),
                role="admin",
            )
        )
        db.commit()
    yield
    Base.metadata.drop_all(engine)


from datetime import datetime
from pathlib import Path
import hashlib

from app.config import get_settings
from app.db import SessionLocal
from app.models import (
    DocumentChunk,
    DocumentMetadataTemplate,
    DocumentMetadataValue,
    Entity,
    EntitySource,
    KnowledgeBase,
    LegalInstrument,
)
from app.services import process_next_job, embedding_signature


@pytest.fixture
def sample():
    for tc in client():
        tc.headers["Idempotency-Key"] = "test-copy"
        source = tc.post("/api/v1/knowledge-bases", json={"name": "Land Law", "icon": "legal"}).json()["id"]
        folder = get_settings().file_root / source
        folder.mkdir(parents=True, exist_ok=True)
        fields = [{"key": "issuer", "field_type": "text", "filterable": True}]
        with SessionLocal() as db:
            template = DocumentMetadataTemplate(
                knowledge_base_id=source, code="land", name="Land", fields=fields, version=3
            )
            db.add(template)
            db.flush()
            kb = db.get(KnowledgeBase, source)
            kb.cover_image_path = f"{source}/cover.png"
            (folder / "cover.png").write_bytes(b"cover")
            for name in ["a", "b", "deleted", "failed"]:
                path = folder / name
                path.write_text(name)
                ref = folder / (name + ".pdf")
                ref.write_bytes(b"reference")
                doc = Document(
                    knowledge_base_id=source,
                    storage_path=str(path),
                    original_filename=name,
                    stored_filename=name,
                    mime_type="text/markdown",
                    file_size=1,
                    reference_file_path=str(ref),
                    reference_file_size=9,
                    reference_file_filename=ref.name,
                    metadata_template_id=template.id,
                    metadata_template_fields=fields,
                    metadata_template_version=3,
                    document_metadata={"issuer": name},
                    extracted_text=name,
                    external_id=name,
                    checksum_sha256=hashlib.sha256(name.encode()).hexdigest(),
                    status="failed" if name == "failed" else "completed",
                    error_code="RETRIEVAL_ENGINE_UNAVAILABLE" if name == "failed" else None,
                    deleted_at=datetime.utcnow() if name == "deleted" else None,
                )
                db.add(doc)
                db.flush()
                node = Entity(
                    knowledge_base_id=source,
                    name=name,
                    canonical_name=name,
                    identity_key="legal:" + doc.id,
                    source_count=1,
                    origin="legal_schema",
                    attributes={"document_id": doc.id},
                )
                db.add(node)
                db.flush()
                db.add(EntitySource(entity_id=node.id, document_id=doc.id, excerpt=name))
                db.add(LegalInstrument(knowledge_base_id=source, document_id=doc.id, status_source="manual"))
            db.commit()
        yield tc, "/api/v1/knowledge-bases/" + source, folder


def work():
    with SessionLocal() as db:
        assert process_next_job(db)


def test_structure(sample):
    tc, url, folder = sample
    result = tc.post(url + "/duplicate", json={"name": "test"}).json()
    assert result["status"] == "completed"
    target = result["target_id"]
    with SessionLocal() as db:
        kb = db.get(KnowledgeBase, target)
        assert kb.status == "draft" and kb.owner_user_ids and kb.icon == "legal"
        assert (get_settings().file_root / kb.cover_image_path).read_bytes() == b"cover"
        assert db.query(DocumentMetadataTemplate).filter_by(knowledge_base_id=target).one().version == 3
        assert not db.query(Document).filter_by(knowledge_base_id=target).count()
    assert tc.post(url + "/duplicate", json={"name": "  "}).status_code == 422


def test_full_retry(sample):
    tc, url, folder = sample
    body = {"name": "Copy", "mode": "full_copy"}
    preview = tc.post(url + "/duplicate-preview", json={"mode": "full_copy"}).json()
    assert preview["documents"] == 2 and preview["bytes"] == 20
    (folder / "a").unlink()
    result = tc.post(url + "/duplicate", json=body).json()
    target = result["target_id"]
    status = "/api/v1/duplication-jobs/" + result["id"]
    work()
    first = tc.get(status).json()
    assert first["failed"] == first["completed"] == 1, first
    assert first["errors"][0]["error"] == "FILE_NOT_FOUND"
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, target).deleted_at
        original = db.query(Document).filter_by(knowledge_base_id=target).one().id
    (folder / "a").write_text("a")
    assert tc.post(status + "/retry").is_success
    work()
    assert tc.get(status).json()["status"] == "completed"
    assert tc.post(status + "/cancel").status_code == 409
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, target).deleted_at is None
        docs = db.query(Document).filter_by(knowledge_base_id=target).all()
        assert len(docs) == 2 and original in {d.id for d in docs}
        for d in docs:
            assert Path(d.reference_file_path).read_bytes() == b"reference"
            assert Path(d.storage_path).parent.name == target and not d.external_id
            assert db.get(DocumentMetadataTemplate, d.metadata_template_id).knowledge_base_id == target
            assert (
                db.query(DocumentMetadataValue).filter_by(document_id=d.id).one().value_text
                == d.original_filename
            )
            assert db.query(DocumentChunk).filter_by(document_id=d.id).one().content == d.extracted_text
            assert db.query(LegalInstrument).filter_by(document_id=d.id).one().status_source == "manual"
            node = db.get(Entity, db.query(EntitySource).filter_by(document_id=d.id).one().entity_id)
            assert node.knowledge_base_id == target and node.attributes["document_id"] == d.id


def test_cancel(sample):
    tc, url, folder = sample
    result = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + result["id"]
    (folder / "a").write_text("bad")
    work()
    assert tc.get(status).json()["failed"] == 1
    assert tc.post(status + "/cancel").is_success
    work()
    assert tc.get(status).json()["status"] == "cancelled"
    assert not (folder.parent / result["target_id"]).exists()
    assert (folder / "b").read_text() == "b"


def test_copy_options_and_access(sample):
    tc, url, folder = sample
    body = {
        "name": "Copy",
        "mode": "full_copy",
        "options": {
            "include_failed_documents": True,
            "copy_cover": False,
            "copy_reference_files": False,
            "preserve_manual_metadata": False,
            "copy_document_templates": False,
        },
    }
    result = tc.post(url + "/duplicate", json=body).json()
    assert result["total"] == 3
    assert tc.post(url + "/duplicate", json={**body, "mode": "reprocess"}).status_code == 422
    assert result["target_id"] not in {kb["id"] for kb in tc.get("/api/v1/knowledge-bases").json()}
    work()
    with SessionLocal() as db:
        target = db.get(KnowledgeBase, result["target_id"])
        assert not target.deleted_at and not target.cover_image_path
        docs = db.query(Document).filter_by(knowledge_base_id=target.id).all()
        failed = next(d for d in docs if d.status == "failed")
        assert failed.error_code == "SOURCE_DOCUMENT_FAILED"
        assert failed.error_message == "RETRIEVAL_ENGINE_UNAVAILABLE"
        assert sorted(d.status for d in docs) == ["completed", "completed", "failed"]
        assert all(
            not d.reference_file_path
            and not d.document_metadata
            and d.metadata_template_id
            and not db.get(DocumentMetadataTemplate, d.metadata_template_id).is_active
            for d in docs
        )
        assert not db.query(DocumentMetadataValue).filter_by(knowledge_base_id=target.id).count()
        assert (
            db.query(AuditLog)
            .filter_by(target_id=target.id, action="knowledge_base.duplicate.completed")
            .count()
            == 1
        )
        db.add(User(username="reader", password_hash=db.query(User).first().password_hash, role="user"))
        db.commit()
    assert tc.post("/api/v1/auth/login", json={**ADMIN, "username": "reader"}).is_success
    assert tc.post(url + "/duplicate-preview", json={}).status_code == 403
    assert tc.post(url + "/duplicate", json=body).status_code == 403
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).status_code == 404


def test_chunk_citations_and_model_compatibility(sample, monkeypatch):
    from app import services

    tc, url, folder = sample
    with SessionLocal() as db:
        for name in ("a", "b"):
            doc = db.query(Document).filter_by(original_filename=name).one()
            services.replace_document_chunks(db, doc, name)
            chunk = db.query(DocumentChunk).filter_by(document_id=doc.id).one()
            chunk.embedding = [0.1] * get_settings().embedding_dimension
            doc.embedding_signature = embedding_signature() if name == "a" else None
            node = db.query(Entity).filter_by(name=name).one()
            node.attributes = {**node.attributes, "chunk_ids": [chunk.id]}
        db.commit()
    calls = []

    def embed(db, key):
        calls.append(db.get(Document, key).original_filename)
        db.query(DocumentChunk).filter_by(document_id=key).one().embedding = [
            0.2
        ] * get_settings().embedding_dimension
        db.get(Document, key).embedding_signature = embedding_signature()

    monkeypatch.setattr(services, "embed_document_chunks", embed)
    target = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()["target_id"]
    work()
    assert calls == ["b"]
    with SessionLocal() as db:
        doc = db.query(Document).filter_by(knowledge_base_id=target, original_filename="a").one()
        chunk = db.query(DocumentChunk).filter_by(document_id=doc.id).one()
        assert chunk.embedding and doc.embedding_signature == embedding_signature()
        node = db.query(Entity).filter_by(knowledge_base_id=target, name="a").one()
        assert node.attributes["chunk_ids"] == [chunk.id]


def test_restart_and_remote_cleanup(sample, monkeypatch):
    from app import duplication, services

    tc, url, folder = sample
    remote = set()

    class Engine:
        enabled = True

        def list_remote_documents(self):
            return [
                {
                    "knowledge_base_id": kb,
                    "document_id": doc,
                    "id": (kb, doc),
                    "status": "processing" if getattr(self, "busy", False) else "processed",
                }
                for kb, doc in remote
            ]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def interrupt(db, engine, doc, text, job):
        remote.add((doc.knowledge_base_id, doc.id))
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", interrupt)
    result = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + result["id"]
    with pytest.raises(SystemExit):
        work()
    assert tc.get(status).json()["status"] == "queued"
    assert len(remote) == 1 and next(iter(remote))[0] == result["target_id"]
    assert tc.post(status + "/cancel").is_success
    work()
    assert not remote
    assert tc.get(status).json()["status"] == "cancelled"


def test_repeat_request_and_changed_payload(sample):
    tc, url, _ = sample
    body = {"name": "Copy", "mode": "full_copy"}
    first = tc.post(url + "/duplicate", json=body).json()
    assert tc.post(url + "/duplicate", json=body).json()["id"] == first["id"]
    assert tc.post(url + "/duplicate", json={**body, "name": "different"}).status_code == 409
    assert len(tc.get("/api/v1/duplication-jobs").json()) == 1
    del tc.headers["Idempotency-Key"]
    assert tc.post(url + "/duplicate", json=body).status_code == 422


def test_batch_mutation_and_recovery(sample, monkeypatch):
    from app import duplication

    tc, url, folder = sample
    monkeypatch.setattr(duplication, "BATCH_SIZE", 1)
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    work()
    assert tc.get(status).json()["status"] == "queued"
    with SessionLocal() as db:
        first = db.query(Document).filter_by(knowledge_base_id=job["target_id"]).one()
        source = (
            db.query(Document)
            .filter_by(knowledge_base_id=folder.name, original_filename=first.original_filename)
            .one()
        )
        source.legal_metadata = {"instrument": {"official_title": "new"}}
        db.query(LegalInstrument).filter_by(document_id=source.id).one().official_title = "new"
        db.commit()
        target = first.id
    work()
    data = tc.get(status).json()
    assert data["error"] == "SOURCE_CHANGED" and data["failed"] == 1
    assert tc.post(status + "/retry").is_success
    work()
    assert tc.get(status).json()["status"] == "completed"
    with SessionLocal() as db:
        assert db.get(Document, target).legal_metadata["instrument"]["official_title"] == "new"
        assert db.query(LegalInstrument).filter_by(document_id=target).one().official_title == "new"


def test_vector_missing_and_pagination(sample, monkeypatch):
    from app import services

    tc, url, folder = sample
    with SessionLocal() as db:
        doc = db.query(Document).filter_by(original_filename="a").one()
        services.replace_document_chunks(db, doc, "a")
        db.query(DocumentChunk).one().embedding = [0.1] * get_settings().embedding_dimension
        db.commit()
    monkeypatch.setattr(services.EmbeddingClient, "enabled", property(lambda self: False))
    estimate = tc.post(url + "/duplicate-preview", json={"mode": "full_copy"}).json()
    assert estimate["rebuild"] == 1 and estimate["reusable"] == 0 and estimate["ocr"] == 0
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    work()
    data = tc.get(status).json()
    assert data["status"] == "failed" and data["errors"][0]["error"] == "EMBEDDING_INCOMPLETE"
    with SessionLocal() as db:
        assert db.get(KnowledgeBase, job["target_id"]).deleted_at
    assert tc.get(status + "?offset=1&limit=1").json()["errors"] == []
    assert tc.get(status + "?limit=1").json()["errors"][0]["filename"] == "a"


def test_busy_cleanup_requeues(sample, monkeypatch):
    from app import duplication, services
    from app.models import ProcessingJob

    tc, url, folder = sample
    remote = set()

    class Engine:
        enabled = True
        busy = True

        def list_remote_documents(self):
            return [
                {
                    "knowledge_base_id": kb,
                    "document_id": doc,
                    "id": (kb, doc),
                    "status": "processing" if getattr(self, "busy", False) else "processed",
                }
                for kb, doc in remote
            ]

        def delete_remote_documents(self, keys):
            remote.difference_update(keys)

    def stop(db, engine, doc, text, job):
        remote.add((doc.knowledge_base_id, doc.id))
        raise SystemExit

    monkeypatch.setattr(duplication, "LightRAGRetrievalEngine", Engine)
    monkeypatch.setattr(services, "index_in_engine", stop)
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    status = "/api/v1/duplication-jobs/" + job["id"]
    with pytest.raises(SystemExit):
        work()
    tc.post(status + "/cancel")
    work()
    data = tc.get(status).json()
    assert data["status"] == "queued" and data["error"] == "RETRIEVAL_ENGINE_BUSY" and remote
    Engine.busy = False
    with SessionLocal() as db:
        db.get(ProcessingJob, job["id"]).next_attempt_at = datetime.utcnow()
        db.commit()
    work()
    assert tc.get(status).json()["status"] == "cancelled" and not remote


def test_revoked_owner_can_cancel_but_cannot_read_failed_file(sample):
    from app.models import KbOwner

    tc, url, folder = sample
    with SessionLocal() as db:
        db.query(User).one().role = "user"
        db.commit()
    (folder / "a").unlink()
    result = tc.post(url + "/duplicate", json={"mode": "full_copy", "name": "Copy"}).json()
    work()
    status = "/api/v1/duplication-jobs/" + result["id"]
    assert tc.get(status).json()["errors"][0]["filename"] == "a"
    with SessionLocal() as db:
        db.query(KbOwner).filter_by(kb_id=folder.name).delete()
        db.get(KnowledgeBase, folder.name).status = "disabled"
        db.query(Document).filter_by(
            knowledge_base_id=folder.name, original_filename="a"
        ).one().title = "private"
        db.commit()
    assert tc.get(url + "/documents").status_code == 404
    for row in (
        tc.get(status).json(),
        tc.get("/api/v1/duplication-jobs").json()[0],
        tc.get("/api/v1/duplication-jobs/by-request").json(),
    ):
        assert row["source_access"] is False and row["errors"] == []
    assert tc.post(status + "/retry").status_code == 404
    assert tc.post(status + "/cancel").is_success
    work()
    assert tc.get(status).json()["status"] == "cancelled"


def test_cache_refresh_between_batches(sample, monkeypatch):
    from app import duplication

    tc, url, folder = sample
    monkeypatch.setattr(duplication, "BATCH_SIZE", 1)
    result = tc.post(url + "/duplicate", json={"mode": "full_copy", "name": "Copy"}).json()
    work()
    assert tc.get(url + "/quality-readiness").status_code == 200
    with SessionLocal() as db:
        assert (
            db.query(Document)
            .filter_by(knowledge_base_id=folder.name, original_filename="a")
            .one()
            .quality_report
        )
    work()
    assert tc.get("/api/v1/duplication-jobs/" + result["id"]).json()["status"] == "completed"


def test_quoted_uuid_is_literal_but_graph_ids_change(sample):
    tc, url, folder = sample
    with SessionLocal() as db:
        original = db.query(Document).filter_by(original_filename="a").one()
        text = "Reference " + original.id
        original.extracted_text = text
        original.legal_metadata = {"provisions": [{"evidence_quote": text}]}
        original.document_metadata = {"issuer": original.id}
        original.title = text
        entity = db.query(Entity).filter_by(name="a").one()
        entity.attributes = {"document_id": original.id, "evidence_quote": text}
        db.commit()
    job = tc.post(url + "/duplicate", json={"name": "Copy", "mode": "full_copy"}).json()
    work()
    with SessionLocal() as db:
        d = db.query(Document).filter_by(knowledge_base_id=job["target_id"], original_filename="a").one()
        assert d.title == d.extracted_text == d.legal_metadata["provisions"][0]["evidence_quote"] == text
        assert d.document_metadata["issuer"] == original.id
        entity = db.query(Entity).filter_by(knowledge_base_id=job["target_id"], name="a").one()
        assert entity.attributes == {"document_id": d.id, "evidence_quote": text}


def test_remote_cleanup_filters_and_batches(monkeypatch):
    from app import duplication
    from app.retrieval import LightRAGRetrievalEngine

    engine = LightRAGRetrievalEngine(base_url="http://test.invalid")
    scans = []
    requests = []

    def registry():
        scans.append(True)
        rows = [dict(id="foreign", knowledge_base_id="other", document_id="a")]
        if not requests:
            rows.extend(dict(id="remote-" + doc, knowledge_base_id="copy", document_id=doc) for doc in "abc")
        return rows

    def request(method, path, json):
        requests.append((method, path, json["doc_ids"]))
        return {}

    monkeypatch.setattr(engine, "list_remote_documents", registry)
    monkeypatch.setattr(engine, "_request", request)
    duplication._purge(engine, "copy", {"a", "b"})
    assert requests == [("DELETE", "/documents/delete_document", ["remote-a", "remote-b"])]
    assert len(scans) == 2
